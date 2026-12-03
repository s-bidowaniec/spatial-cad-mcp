use gdal::{spatial_ref::AxisMappingStrategy, vector::Geometry};
use roxmltree::{Document, Node, ParsingOptions};

use super::{
    LookupResult, Provider, external,
    geometry::{Dimension, Input, bounds},
    resource_limit,
    transport::{Fetch, Response},
};

const COUNT: usize = 500;
const WFS: &str = "http://www.opengis.net/wfs/2.0";
const GML: &str = "http://www.opengis.net/gml/3.2";

pub(super) struct Query<'a> {
    pub provider: &'a Provider,
    pub key: &'a str,
    geometry: Geometry,
    srs: String,
    bbox: String,
    cql: Option<String>,
    projected_fields: Option<String>,
    input: &'a Input,
}

impl<'a> Query<'a> {
    pub fn new(key: &'a str, provider: &'a Provider, input: &'a Input) -> LookupResult<Self> {
        // Both the WFS 2.0 BBOX URN and GML coordinates use EPSG authority axis order.
        let geometry = input.project(provider.epsg, AxisMappingStrategy::AuthorityCompliant)?;
        let [min_x, min_y, max_x, max_y] = bounds(&geometry);
        let srs = format!("urn:ogc:def:crs:EPSG::{}", provider.epsg);
        // Expand by a millimetre so the server receives a non-degenerate BBOX for a point.
        let (x1, y1, x2, y2) = (min_x - 0.001, min_y - 0.001, max_x + 0.001, max_y + 0.001);
        let bbox = format!("{x1:.6},{y1:.6},{x2:.6},{y2:.6},{srs}");
        let mut projected_fields = None;
        // VG250's BBOX produces envelope candidates. An exact GeoServer filter avoids
        // fetching remotely adjacent Land geometries. A point needs only native fields.
        let cql = provider.geoserver_geometry.as_ref().map(|field| {
            let shape = if input.dimension == Dimension::Point {
                let fields = &provider.fields;
                projected_fields = Some(
                    [
                        &fields.id,
                        &fields.name,
                        &fields.kind,
                        &fields.ags,
                        &fields.state,
                        &fields.date,
                    ]
                    .into_iter()
                    .filter_map(Option::as_deref)
                    .collect::<Vec<_>>()
                    .join(","),
                );
                format!("POINT({min_x} {min_y})")
            } else {
                format!("POLYGON(({x1} {y1},{x2} {y1},{x2} {y2},{x1} {y2},{x1} {y1}))")
            };
            format!("INTERSECTS({field},{shape})")
        });
        Ok(Self {
            provider,
            key,
            geometry,
            srs,
            bbox,
            cql,
            projected_fields,
            input,
        })
    }

    pub fn read<T>(
        &self,
        fetch: &dyn Fetch,
        layer: &str,
        mut convert: impl FnMut(Feature<'_, '_>, f64) -> LookupResult<T>,
    ) -> LookupResult<(Vec<T>, Response)> {
        let count = COUNT.to_string();
        let mut params = vec![
            ("service", "WFS"),
            ("version", "2.0.0"),
            ("request", "GetFeature"),
            ("typeNames", layer),
            ("srsName", &self.srs),
            ("count", &count),
        ];
        let filter = self
            .cql
            .as_deref()
            .map_or(("bbox", self.bbox.as_str()), |cql| ("CQL_FILTER", cql));
        params.push(filter);
        if let Some(fields) = self.projected_fields.as_deref() {
            params.push(("propertyName", fields));
        }
        let response = fetch.get(&self.provider.endpoint, &params)?;
        let doc = Document::parse_with_options(
            &response.body,
            ParsingOptions {
                allow_dtd: false,
                nodes_limit: 300_000,
            },
        )
        .map_err(|_| external(self.key, "malformed or oversized WFS XML"))?;
        let root = doc.root_element();
        if !root.has_tag_name((WFS, "FeatureCollection")) {
            return Err(external(self.key, "expected a WFS feature collection"));
        }
        let returned = root
            .attribute("numberReturned")
            .and_then(|value| value.parse::<usize>().ok())
            .ok_or_else(|| external(self.key, "missing WFS feature count"))?;
        let matched = root
            .attribute("numberMatched")
            .and_then(|value| value.parse::<usize>().ok());
        if returned >= COUNT
            || matched.is_some_and(|count| count > returned)
            || root.attribute("next").is_some()
        {
            return Err(resource_limit(
                "The provider has more candidates than a single bounded request can return.",
            ));
        }
        if matched.is_some_and(|count| count < returned) {
            return Err(external(self.key, "inconsistent WFS feature counts"));
        }

        let mut matches = Vec::new();
        let mut members = 0;
        for member in root
            .children()
            .filter(|node| node.has_tag_name((WFS, "member")))
        {
            members += 1;
            if members >= COUNT {
                return Err(resource_limit(
                    "The provider exceeded the WFS feature limit.",
                ));
            }
            let feature = member
                .first_element_child()
                .filter(|node| layer.rsplit(':').next() == Some(node.tag_name().name()))
                .ok_or_else(|| external(self.key, "unexpected WFS feature type"))?;
            let share = if self.projected_fields.is_some() {
                Some(1.0)
            } else {
                let geometry = self.geometry_for(&response.body, feature)?;
                self.input
                    .dimension
                    .share(&self.geometry, &geometry, self.key)?
            };
            if let Some(share) = share {
                matches.push(convert(Feature(feature), share)?);
            }
        }
        if members != returned {
            return Err(external(self.key, "incomplete WFS response"));
        }
        Ok((matches, response))
    }

    fn geometry_for(&self, xml: &str, feature: Node<'_, '_>) -> LookupResult<Geometry> {
        let node = feature
            .children()
            .filter(Node::is_element)
            .filter_map(|field| field.first_element_child())
            .find(|node| {
                node.tag_name().namespace() == Some(GML)
                    && matches!(
                        node.tag_name().name(),
                        "MultiSurface" | "MultiPolygon" | "Surface" | "Polygon"
                    )
            })
            .ok_or_else(|| external(self.key, "missing polygon geometry"))?;
        if node
            .attribute("srsName")
            .is_some_and(|value| value != self.srs)
            || node.descendants().any(|part| {
                part.attribute("srsName")
                    .is_some_and(|value| value != self.srs)
            })
        {
            return Err(external(
                self.key,
                "provider returned an unexpected coordinate system",
            ));
        }
        let mut geometry = Geometry::from_gml(&xml[node.range()])
            .map_err(|_| external(self.key, "invalid GML geometry"))?;
        geometry.flatten_to_2d();
        if geometry.is_empty() || !geometry.is_valid() {
            return Err(external(
                self.key,
                "provider returned invalid polygon topology",
            ));
        }
        Ok(geometry)
    }
}

pub(super) struct Feature<'a, 'input>(Node<'a, 'input>);

impl<'a> Feature<'a, '_> {
    pub fn field(&self, field: Option<&str>) -> Option<&'a str> {
        let name = field?;
        self.0
            .children()
            .find(|child| child.is_element() && child.tag_name().name() == name)
            .and_then(|node| node.text())
            .map(str::trim)
            .filter(|value| !value.is_empty())
    }
}
