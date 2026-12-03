use std::cell::RefCell;
use std::time::UNIX_EPOCH;

use super::*;
use serde_json::json;

struct Fixtures {
    requests: RefCell<Vec<String>>,
    replies: BTreeMap<&'static str, String>,
}

impl Fetch for Fixtures {
    fn get(&self, _endpoint: &str, query: &[(&str, &str)]) -> LookupResult<Response> {
        let parameter = |key| {
            query
                .iter()
                .find(|(name, _)| *name == key)
                .map(|(_, value)| *value)
        };
        let mut key = parameter("typeNames")
            .or_else(|| parameter("request"))
            .unwrap();
        self.requests.borrow_mut().push(key.to_owned());
        if key == "GetParcelByXY" {
            assert_eq!(parameter("xy"), Some("21.012200000,52.229700000,4326"));
        } else if key.starts_with("vg250:") {
            assert!(
                parameter("CQL_FILTER")
                    .unwrap()
                    .starts_with("INTERSECTS(geom,")
            );
            assert_eq!(parameter("count"), Some("500"));
            if parameter("CQL_FILTER").unwrap().contains("POINT") {
                assert!(parameter("propertyName").unwrap().contains("ags"));
                if key == "vg250:vg250_gem" {
                    key = "vg250:vg250_gem:point";
                }
            }
        } else {
            assert!(
                parameter("bbox")
                    .unwrap()
                    .contains(",urn:ogc:def:crs:EPSG::")
            );
            assert_eq!(parameter("count"), Some("500"));
        }
        let body = self
            .replies
            .get(key)
            .ok_or_else(|| external(key, "fixture network failure"))?;
        Ok(Response {
            body: body.as_str().into(),
            retrieved_at: UNIX_EPOCH,
        })
    }
}

fn member(layer: &str, epsg: u32, bounds: [i32; 4], fields: &[(&str, &str)]) -> String {
    let [x1, y1, x2, y2] = bounds;
    let ring = format!("{x1} {y1} {x2} {y1} {x2} {y2} {x1} {y2} {x1} {y1}");
    let attributes = fields
        .iter()
        .map(|(key, value)| format!("<test:{key}>{value}</test:{key}>"))
        .collect::<String>();
    include_str!("fixtures/member.xml")
        .replace("{layer}", layer.rsplit(':').next().unwrap())
        .replace("{epsg}", &epsg.to_string())
        .replace("{ring}", &ring)
        .replace("{fields}", &attributes)
}

fn collection(members: &[String]) -> String {
    include_str!("fixtures/wfs.xml")
        .replace("{count}", &members.len().to_string())
        .replace("{members}", &members.join(""))
}

fn german() -> Fixtures {
    let land = "vg250:vg250_lan";
    let county = "vg250:vg250_krs";
    let town = "vg250:vg250_gem";
    let parcel = "ave:Flurstueck";
    let extent = [705300, 5676800, 705600, 5677100];
    let one = [705300, 5676800, 705400, 5677100];
    let two = [705400, 5676800, 705600, 5677100];
    Fixtures {
        requests: RefCell::default(),
        replies: BTreeMap::from([
            (
                land,
                collection(&[member(
                    land,
                    25832,
                    extent,
                    &[
                        ("gen", "Sachsen-Anhalt"),
                        ("ars", "15"),
                        ("ags", "15"),
                        ("sn_l", "15"),
                    ],
                )]),
            ),
            (
                county,
                collection(&[member(
                    county,
                    25832,
                    extent,
                    &[
                        ("gen", "Burgenlandkreis"),
                        ("ars", "15084"),
                        ("ags", "15084"),
                    ],
                )]),
            ),
            (
                town,
                collection(&[
                    member(
                        town,
                        25832,
                        two,
                        &[
                            ("gen", "Example East"),
                            ("ars", "150840550551"),
                            ("ags", "15084551"),
                        ],
                    ),
                    member(
                        town,
                        25832,
                        one,
                        &[
                            ("gen", "Weißenfels"),
                            ("ars", "150840550550"),
                            ("ags", "15084550"),
                            ("bez", "Stadt"),
                        ],
                    ),
                    member(
                        town,
                        25832,
                        [705340, 5676910, 705360, 5676920],
                        &[("gen", "Outside"), ("ars", "99"), ("ags", "99")],
                    ),
                ]),
            ),
            (
                "vg250:vg250_gem:point",
                collection(&[concat!(
                    "<wfs:member><test:vg250_gem>",
                    "<test:gen>Weißenfels</test:gen><test:ars>150840550550</test:ars>",
                    "<test:ags>15084550</test:ags><test:bez>Stadt</test:bez>",
                    "</test:vg250_gem></wfs:member>"
                )
                .to_owned()]),
            ),
            (
                parcel,
                collection(&[member(
                    parcel,
                    25832,
                    one,
                    &[
                        ("flstkennz", "1524640170005800002_"),
                        ("gemarkung", "Weißenfels"),
                        ("gemaschl", "152464"),
                        ("flur", "17"),
                        ("flurschl", "152464017"),
                        ("flstnrzae", "58"),
                        ("flstnrnen", "2"),
                        ("aktualit", "2025-11-28Z"),
                    ],
                )]),
            ),
        ]),
    }
}

fn polish() -> Fixtures {
    let land = "ms:A01_Granice_wojewodztw";
    let county = "ms:A02_Granice_powiatow";
    let town = "ms:A03_Granice_gmin";
    let parcel = "ms:dzialki";
    // EPSG:2180 WFS authority order is northing, easting.
    let extent = [486700, 637300, 486800, 637400];
    let one = [486700, 637300, 486800, 637380];
    let two = [486700, 637380, 486800, 637400];
    let regions = [
        (land, "mazowieckie", "14"),
        (county, "Warszawa", "1465"),
        (town, "Warszawa", "1465011"),
    ];
    let mut replies = BTreeMap::new();
    for (layer, name, id) in regions {
        replies.insert(
            layer,
            collection(&[member(
                layer,
                2180,
                extent,
                &[("JPT_NAZWA_", name), ("JPT_KOD_JE", id)],
            )]),
        );
    }
    replies.insert(
        "GetParcelByXY",
        include_str!("fixtures/uldk.txt").to_owned(),
    );
    replies.insert(
        parcel,
        collection(&[
            member(
                parcel,
                2180,
                one,
                &[
                    ("ID_DZIALKI", "146510_8.0502.AR_1.10"),
                    ("NUMER_DZIALKI", "10"),
                    ("NAZWA_OBREBU", "5-05-02"),
                ],
            ),
            member(
                parcel,
                2180,
                two,
                &[
                    ("ID_DZIALKI", "146510_8.0502.1/3"),
                    ("NUMER_DZIALKI", "1/3"),
                    ("NAZWA_OBREBU", "5-05-02"),
                    ("DATA", "2026-12-02"),
                ],
            ),
        ]),
    );
    Fixtures {
        requests: RefCell::default(),
        replies,
    }
}

fn params(geometry: Value, crs: u32, country: Option<&str>) -> LocationParams {
    LocationParams {
        geometry,
        crs,
        country: country.map(str::to_owned),
        limit: None,
        offset: None,
    }
}

#[test]
fn germany_point_detects_country_and_returns_native_keys() {
    let input = params(
        json!({"type":"Point","coordinates":[705390,5676900]}),
        25832,
        None,
    );
    let (result, _) = lookup_with(input, false, &german()).unwrap();
    assert_eq!(result.countries, ["DE"]);
    assert_eq!(result.level1[0].native.name, "Sachsen-Anhalt");
    assert_eq!(result.level2[0].native.name, "Burgenlandkreis");
    assert_eq!(result.level3[0].native.name, "Weißenfels");
    assert_eq!(result.level3[0].native_kind.as_deref(), Some("Stadt"));
    assert_eq!(result.level3[0].ags.as_deref(), Some("15084550"));
    assert_eq!(result.level3[0].ars.as_deref(), Some("150840550550"));
    assert_eq!(
        result.sources["vg250"].source_date.as_deref(),
        Some("2025-01-01")
    );
}

#[test]
fn line_returns_all_intersections_with_shares_and_polygon_paginates() {
    let geometry = json!({"type":"LineString","coordinates":[[705350,5676900],[705550,5676900]]});
    let (result, _) = lookup_with(params(geometry, 25832, Some("de")), false, &german()).unwrap();
    assert_eq!(result.level3.len(), 2);
    assert!((result.level3[0].intersection_share - 0.25).abs() < 1e-8);
    assert!((result.level3[1].intersection_share - 0.75).abs() < 1e-8);

    let geometry = json!({"type":"Polygon","coordinates":[[
        [705350,5676850],[705550,5676850],[705550,5676900],[705350,5676900],[705350,5676850]
    ]]});
    let mut input = params(geometry, 25832, None);
    input.limit = Some(1);
    input.offset = Some(2);
    let (result, meta) = lookup_with(input, false, &german()).unwrap();
    assert_eq!(result.level3.len(), 1);
    assert!((result.level3[0].intersection_share - 0.25).abs() < 1e-8);
    assert_eq!(meta.unwrap()["pagination"]["next_offset"], 3);
}

#[test]
fn alkis_maps_flur_and_fractional_parcel_number() {
    let input = params(
        json!({"type":"Point","coordinates":[705390,5676900]}),
        25832,
        None,
    );
    let (result, _) = lookup_with(input, true, &german()).unwrap();
    let parcels = result.parcels.unwrap();
    assert_eq!(parcels[0].cadastral_district.id, "152464");
    assert_eq!(parcels[0].flur.as_ref().unwrap().name, "17");
    assert_eq!(parcels[0].parcel.name, "58/2");
    assert_eq!(result.sources["alkis_st"].license, "dl-de/by-2-0");
}

#[test]
fn unconfigured_land_is_reported() {
    let mut fixture = german();
    let state = fixture.replies.get_mut("vg250:vg250_lan").unwrap();
    *state = state
        .replace(">15<", ">11<")
        .replace("Sachsen-Anhalt", "Berlin");
    let input = params(
        json!({"type":"Point","coordinates":[705390,5676900]}),
        25832,
        None,
    );
    let (result, _) = lookup_with(input, true, &fixture).unwrap();
    assert_eq!(result.unavailable_states[0].name, "Berlin");
    assert!(result.parcels.unwrap().is_empty());
}

#[test]
fn polish_point_reprojects_for_prg_and_uses_uldk_for_parcel() {
    let input = params(
        json!({"type":"Point","coordinates":[21.0122,52.2297]}),
        4326,
        None,
    );
    let (result, _) = lookup_with(input, true, &polish()).unwrap();
    assert_eq!(result.countries, ["PL"]);
    assert_eq!(result.level3[0].native.id, "1465011");
    let parcels = result.parcels.unwrap();
    assert_eq!(parcels[0].parcel.id, "146510_8.0502.1/3");
    assert_eq!(parcels[0].cadastral_district.name, "5-05-02");
    assert_eq!(parcels[0].cadastral_district.id, "146510_8.0502");
    assert!(parcels[0].flur.is_none());
}

#[test]
fn geocentric_input_reprojects_to_a_horizontal_location() {
    let input = params(
        json!({"type":"Point","coordinates":[3_654_471.123_832_66,1_403_712.912_888_15,5_018_498.384_107_77]}),
        4978,
        None,
    );
    let (result, _) = lookup_with(input, true, &polish()).unwrap();
    assert_eq!(result.parcels.unwrap()[0].parcel.id, "146510_8.0502.1/3");
}

#[test]
fn polish_polygon_uses_egib_and_does_not_sample_uldk() {
    let geometry = json!({"type":"Polygon","coordinates":[[
        [637360,486750],[637400,486750],[637400,486770],[637360,486770],[637360,486750]
    ]]});
    let fixture = polish();
    let (result, _) = lookup_with(params(geometry, 2180, Some("PL")), true, &fixture).unwrap();
    let parcels = result.parcels.unwrap();
    assert_eq!(parcels.len(), 2);
    assert!((parcels[0].intersection_share - 0.5).abs() < 1e-8);
    assert_eq!(parcels[1].cadastral_district.id, "146510_8.0502");
    assert!(
        !fixture
            .requests
            .borrow()
            .iter()
            .any(|key| key == "GetParcelByXY")
    );
}

#[test]
fn provider_failure_is_retryable_and_truncation_is_explicit() {
    let input = || {
        params(
            json!({"type":"Point","coordinates":[705390,5676900]}),
            25832,
            None,
        )
    };
    let mut fixture = german();
    fixture.replies.remove("vg250:vg250_gem:point");
    let error = lookup_with(input(), false, &fixture).err().unwrap();
    assert_eq!(error.code, "E_EXTERNAL");
    assert!(error.retryable);
    let mut fixture = german();
    let response = fixture.replies.get_mut("vg250:vg250_gem:point").unwrap();
    *response = response.replace("numberMatched=\"1\"", "numberMatched=\"501\"");
    let error = lookup_with(input(), false, &fixture).err().unwrap();
    assert_eq!(error.code, "E_RESOURCE_LIMIT");
    assert!(!error.retryable);
}

#[test]
fn invalid_or_oversized_input_is_rejected_before_fetching() {
    let fixture = german();
    let input = params(
        json!({"type":"FeatureCollection","features":[]}),
        4326,
        None,
    );
    assert_eq!(
        lookup_with(input, false, &fixture).err().unwrap().code,
        "invalid_input"
    );
    let input = params(
        json!({"type":"LineString","coordinates":[[705000,5676900],[720000,5676900]]}),
        25832,
        None,
    );
    assert_eq!(
        lookup_with(input, true, &fixture).err().unwrap().code,
        "E_RESOURCE_LIMIT"
    );
    assert!(fixture.requests.borrow().is_empty());
}
