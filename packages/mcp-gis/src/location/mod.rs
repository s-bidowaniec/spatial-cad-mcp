mod geometry;
mod transport;
mod wfs;

use std::collections::BTreeMap;
use std::sync::OnceLock;

use cad_envelope::{ToolError, paginate};
use gdal::spatial_ref::AxisMappingStrategy;
use rmcp::schemars;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

use geometry::{Dimension, Input, bounds, boxes_overlap};
use transport::{Fetch, Http, Response};
use wfs::{Feature, Query};

pub(super) type LookupResult<T> = Result<T, ToolError>;
pub(super) type ToolData = (Lookup, Option<Map<String, Value>>);

#[derive(Debug, Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct LocationParams {
    /// GeoJSON Point, LineString, Polygon, MultiLineString or MultiPolygon geometry.
    /// Use x/y order (longitude/latitude for geographic CRS). Geocentric input requires XYZ.
    pub geometry: Value,
    /// Input EPSG code, for example 25832, 2180 or 4326.
    pub crs: u32,
    /// ISO 3166-1 alpha-2 country override (DE or PL). By default, intersecting country coverage is detected.
    pub country: Option<String>,
    /// Page size for the requested items (default 50, maximum 200).
    pub limit: Option<i64>,
    /// Zero-based offset into the sorted result.
    pub offset: Option<i64>,
}

#[derive(Deserialize)]
struct Registry {
    countries: BTreeMap<String, Country>,
    providers: BTreeMap<String, Provider>,
}

#[derive(Deserialize)]
struct Country {
    bounds: [f64; 4],
    admin: String,
    #[serde(default)]
    states: BTreeMap<String, State>,
    point_cadastre: Option<String>,
    area_cadastre: Option<String>,
}

#[derive(Deserialize)]
struct State {
    provider: String,
}

#[derive(Deserialize)]
struct Provider {
    endpoint: String,
    #[serde(default)]
    epsg: u32,
    #[serde(default)]
    layers: Vec<String>,
    #[serde(default)]
    fields: Fields,
    geoserver_geometry: Option<String>,
    attribution: String,
    license: String,
    terms: String,
    credits: Option<String>,
    source_date: Option<String>,
    metadata: Option<String>,
}

#[derive(Default, Deserialize)]
struct Fields {
    name: Option<String>,
    id: Option<String>,
    ags: Option<String>,
    kind: Option<String>,
    date: Option<String>,
    state: Option<String>,
    district: Option<String>,
    district_id: Option<String>,
    flur: Option<String>,
    flur_id: Option<String>,
    parcel: Option<String>,
    denominator: Option<String>,
}

#[derive(Clone, Serialize)]
struct NamedId {
    name: String,
    id: String,
}

#[derive(Clone, Serialize)]
struct Unit {
    country: String,
    level: &'static str,
    native: NamedId,
    native_kind: Option<String>,
    ags: Option<String>,
    ars: Option<String>,
    state_code: Option<String>,
    intersection_share: f64,
    source: String,
    source_feature_date: Option<String>,
}

#[derive(Clone, Serialize)]
struct Parcel {
    country: String,
    cadastral_district: NamedId,
    flur: Option<NamedId>,
    parcel: NamedId,
    intersection_share: f64,
    source: String,
    source_feature_date: Option<String>,
    supplying_register: Option<String>,
}

#[derive(Serialize)]
struct Source {
    provider: String,
    endpoint: String,
    attribution: String,
    license: String,
    terms: String,
    credits: Option<String>,
    source_date: Option<String>,
    metadata: Option<String>,
    retrieved_on: String,
}

#[derive(Default, Serialize)]
pub(super) struct Lookup {
    countries: Vec<String>,
    level1: Vec<Unit>,
    level2: Vec<Unit>,
    level3: Vec<Unit>,
    #[serde(skip_serializing_if = "Option::is_none")]
    parcels: Option<Vec<Parcel>>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    unavailable_states: Vec<NamedId>,
    sources: BTreeMap<String, Source>,
}

const LEVELS: [&str; 3] = ["level1", "level2", "level3"];
static REGISTRY: OnceLock<Result<Registry, toml::de::Error>> = OnceLock::new();

pub(super) fn lookup(params: LocationParams, cadastre: bool) -> LookupResult<ToolData> {
    lookup_with(params, cadastre, &Http)
}

fn lookup_with(
    params: LocationParams,
    cadastre: bool,
    fetch: &dyn Fetch,
) -> LookupResult<ToolData> {
    // Validate pagination before querying a provider.
    paginate::<()>(&[], params.limit, params.offset)?;
    let registry = REGISTRY
        .get_or_init(|| toml::from_str(include_str!("../../location-providers.toml")))
        .as_ref()
        .map_err(|_| config_error())?;
    let country_override = params.country.map(|value| value.to_ascii_uppercase());
    if country_override
        .as_ref()
        .is_some_and(|country| !registry.countries.contains_key(country))
    {
        return Err(invalid("Choose a supported country code: DE or PL."));
    }
    let input = Input::parse(&params.geometry, params.crs)?;
    input.check_span(
        if cadastre { 5_000.0 } else { 100_000.0 },
        if cadastre {
            "cadastral"
        } else {
            "administrative"
        },
    )?;
    let geographic = bounds(&input.project(4326, AxisMappingStrategy::TraditionalGisOrder)?);
    let mut result = Lookup::default();
    let mut parcels = Vec::new();

    for (code, country) in &registry.countries {
        if country_override
            .as_ref()
            .is_some_and(|explicit| explicit != code)
            || !boxes_overlap(geographic, country.bounds)
        {
            continue;
        }
        let admin = registry.provider(&country.admin)?;
        let query = Query::new(&country.admin, admin, &input)?;
        let [land, county, municipality] = admin.layers.as_slice() else {
            return Err(config_error());
        };
        let states = read_units(&query, fetch, land, code, LEVELS[0], &mut result)?;
        if states.is_empty() {
            continue;
        }
        result.countries.push(code.clone());
        let counties = read_units(&query, fetch, county, code, LEVELS[1], &mut result)?;
        let municipalities = read_units(&query, fetch, municipality, code, LEVELS[2], &mut result)?;

        if cadastre {
            if let Some(key) = &country.point_cadastre {
                if input.dimension == Dimension::Point {
                    let provider = registry.provider(key)?;
                    let (parcel, response) = read_uldk(fetch, key, provider, &input)?;
                    parcels.extend(parcel);
                    result.record_source(key, provider, &response);
                } else {
                    let key = country.area_cadastre.as_deref().ok_or_else(config_error)?;
                    parcels.extend(read_parcels(
                        registry,
                        fetch,
                        key,
                        code,
                        None,
                        &input,
                        &mut result,
                    )?);
                }
            } else {
                for state in &states {
                    let state_code = state.state_code.as_deref().ok_or_else(config_error)?;
                    if let Some(entry) = country.states.get(state_code) {
                        parcels.extend(read_parcels(
                            registry,
                            fetch,
                            &entry.provider,
                            code,
                            Some(state_code),
                            &input,
                            &mut result,
                        )?);
                    } else {
                        result.unavailable_states.push(NamedId {
                            name: state.native.name.clone(),
                            id: state_code.to_owned(),
                        });
                    }
                }
            }
        }

        result.level1.extend(states);
        result.level2.extend(counties);
        result.level3.extend(municipalities);
    }

    if cadastre {
        parcels.sort_by(|a, b| (&a.country, &a.parcel.id).cmp(&(&b.country, &b.parcel.id)));
        parcels.dedup_by(|a, b| a.country == b.country && a.parcel.id == b.parcel.id);
        let page = paginate(&parcels, params.limit, params.offset)?;
        let meta = Map::from_iter([("pagination".to_owned(), page.meta_value())]);
        result.parcels = Some(page.items);
        return Ok((result, Some(meta)));
    }

    let mut units = std::mem::take(&mut result.level1);
    units.append(&mut result.level2);
    units.append(&mut result.level3);
    let page = paginate(&units, params.limit, params.offset)?;
    let meta = Map::from_iter([("pagination".to_owned(), page.meta_value())]);
    for unit in page.items {
        match unit.level {
            "level1" => result.level1.push(unit),
            "level2" => result.level2.push(unit),
            _ => result.level3.push(unit),
        }
    }
    Ok((result, Some(meta)))
}

impl Registry {
    fn provider(&self, key: &str) -> LookupResult<&Provider> {
        self.providers.get(key).ok_or_else(config_error)
    }
}

impl Lookup {
    fn record_source(&mut self, key: &str, provider: &Provider, response: &Response) {
        let date = chrono::DateTime::<chrono::Utc>::from(response.retrieved_at);
        self.sources.insert(
            key.to_owned(),
            Source {
                provider: key.to_owned(),
                endpoint: provider.endpoint.clone(),
                attribution: provider
                    .attribution
                    .replace("{year}", &date.format("%Y").to_string()),
                license: provider.license.clone(),
                terms: provider.terms.clone(),
                credits: provider.credits.clone(),
                source_date: provider.source_date.clone(),
                metadata: provider.metadata.clone(),
                retrieved_on: date.format("%Y-%m-%d").to_string(),
            },
        );
    }
}

fn read_units(
    query: &Query<'_>,
    fetch: &dyn Fetch,
    layer: &str,
    country: &str,
    level: &'static str,
    result: &mut Lookup,
) -> LookupResult<Vec<Unit>> {
    let fields = &query.provider.fields;
    let (mut units, response) = query.read(fetch, layer, |feature, share| {
        let id = required(&feature, &fields.id, query.key, "administrative ID")?;
        Ok(Unit {
            country: country.to_owned(),
            level,
            native: NamedId {
                id: id.clone(),
                name: required(&feature, &fields.name, query.key, "administrative name")?,
            },
            native_kind: mapped(&feature, &fields.kind),
            ags: mapped(&feature, &fields.ags),
            ars: fields.ags.as_ref().map(|_| id),
            state_code: mapped(&feature, &fields.state),
            intersection_share: share,
            source: query.key.to_owned(),
            source_feature_date: mapped(&feature, &fields.date),
        })
    })?;
    units.sort_by(|a, b| a.native.id.cmp(&b.native.id));
    result.record_source(query.key, query.provider, &response);
    Ok(units)
}

fn read_parcels(
    registry: &Registry,
    fetch: &dyn Fetch,
    key: &str,
    country: &str,
    state: Option<&str>,
    input: &Input,
    result: &mut Lookup,
) -> LookupResult<Vec<Parcel>> {
    let provider = registry.provider(key)?;
    let [layer] = provider.layers.as_slice() else {
        return Err(config_error());
    };
    let fields = &provider.fields;
    let query = Query::new(key, provider, input)?;
    let (parcels, response) = query.read(fetch, layer, |feature, share| {
        let id = required(&feature, &fields.id, key, "parcel ID")?;
        let district_id = if state.is_some() {
            required(&feature, &fields.district_id, key, "cadastral district ID")?
        } else {
            polish_district_id(&id, key)?.to_owned()
        };
        let mut number = required(&feature, &fields.parcel, key, "parcel number")?;
        if let Some(denominator) = feature
            .field(fields.denominator.as_deref())
            .filter(|value| *value != "0")
        {
            number.push('/');
            number.push_str(denominator);
        }
        let district_name =
            mapped(&feature, &fields.district).unwrap_or_else(|| district_id.clone());
        Ok(Parcel {
            country: country.to_owned(),
            cadastral_district: NamedId {
                name: district_name,
                id: district_id,
            },
            flur: mapped(&feature, &fields.flur).map(|name| NamedId {
                id: mapped(&feature, &fields.flur_id).unwrap_or_else(|| name.clone()),
                name,
            }),
            parcel: NamedId { name: number, id },
            intersection_share: share,
            source: key.to_owned(),
            source_feature_date: mapped(&feature, &fields.date),
            supplying_register: None,
        })
    })?;
    result.record_source(key, provider, &response);
    Ok(parcels)
}

fn read_uldk(
    fetch: &dyn Fetch,
    key: &str,
    provider: &Provider,
    input: &Input,
) -> LookupResult<(Option<Parcel>, Response)> {
    let geometry = input.project(4326, AxisMappingStrategy::TraditionalGisOrder)?;
    let (x, y, _) = geometry.get_point(0);
    let xy = format!("{x:.9},{y:.9},4326");
    let response = fetch.get(
        &provider.endpoint,
        &[
            ("request", "GetParcelByXY"),
            ("xy", &xy),
            ("result", "id,region,parcel,datasource"),
        ],
    )?;
    let mut lines = response.body.trim().lines();
    let status = lines.next().unwrap_or_default().trim();
    if status == "-1 brak wyników" && lines.clone().next().is_none() {
        return Ok((None, response));
    }
    let fields = lines
        .next()
        .unwrap_or_default()
        .split('|')
        .map(str::trim)
        .collect::<Vec<_>>();
    let [id, district, number, register] = fields.as_slice() else {
        return Err(external(key, "unexpected ULDK parcel response"));
    };
    if status != "0" || lines.next().is_some() || id.is_empty() || number.is_empty() {
        return Err(external(key, "ULDK could not resolve the parcel"));
    }
    let district_id = polish_district_id(id, key)?;
    let parcel = Parcel {
        country: "PL".to_owned(),
        cadastral_district: NamedId {
            name: bounded(if district.is_empty() {
                district_id
            } else {
                district
            }),
            id: bounded(district_id),
        },
        flur: None,
        parcel: NamedId {
            name: bounded(number),
            id: bounded(id),
        },
        intersection_share: 1.0,
        source: key.to_owned(),
        source_feature_date: None,
        supplying_register: (!register.is_empty()).then(|| bounded(register)),
    };
    Ok((Some(parcel), response))
}

fn polish_district_id<'a>(id: &'a str, key: &str) -> LookupResult<&'a str> {
    let end = id
        .match_indices('.')
        .nth(1)
        .map(|(index, _)| index)
        .ok_or_else(|| external(key, "invalid Polish parcel identifier"))?;
    Ok(&id[..end])
}

fn bounded(value: &str) -> String {
    cad_envelope::truncate_value(value, cad_envelope::MAX_VALUE_CHARS).0
}

fn mapped(feature: &Feature<'_, '_>, field: &Option<String>) -> Option<String> {
    feature.field(field.as_deref()).map(bounded)
}

fn required(
    feature: &Feature<'_, '_>,
    field: &Option<String>,
    key: &str,
    label: &str,
) -> LookupResult<String> {
    mapped(feature, field).ok_or_else(|| external(key, &format!("missing {label}")))
}

fn config_error() -> ToolError {
    ToolError::new("E_CONFIG", "Check the location provider registry.")
}

fn invalid(message: &str) -> ToolError {
    ToolError::new("invalid_input", message)
}

fn resource_limit(message: &str) -> ToolError {
    ToolError::new(
        "E_RESOURCE_LIMIT",
        format!("{message} Retry with a smaller geometry."),
    )
}

fn external(provider: &str, detail: &str) -> ToolError {
    let mut error = ToolError::new(
        "E_EXTERNAL",
        format!("{provider}: {detail}. Check connectivity or provider availability and retry."),
    );
    error.retryable = true;
    error
}

#[cfg(test)]
mod tests;
