//! Convert GeoPackage simple-feature geometry to DXF points and 3D polylines.

use crate::dataset::{
    GisFormat, decode_gpkg_geometry, detect_format, load_gpkg_layers, quote_ident,
};
use cad_envelope::ToolError;
use rusqlite::{Connection, OpenFlags, PrepFlags};
use serde::Serialize;
use serde_json::Value;
use std::collections::BTreeSet;
use std::fmt::Write as _;
use std::path::Path;

type Xyz = [f64; 3];

enum Geometry {
    Point(Xyz),
    Line(Vec<Xyz>),
    Polygon(Vec<Vec<Xyz>>),
}

#[derive(Default, Serialize)]
pub struct ConversionReport {
    pub feature_count: usize,
    pub entity_count: usize,
    pub layer_count: usize,
    pub skipped_empty_features: usize,
    pub coordinates_without_z: usize,
}

/// Write a standalone DXF, using the given attribute or the feature-table name as the layer.
pub fn write_dxf(
    input: &Path,
    output: &Path,
    layer_field: &str,
) -> Result<ConversionReport, ToolError> {
    if !output
        .extension()
        .is_some_and(|ext| ext.eq_ignore_ascii_case("dxf"))
    {
        return Err(ToolError::new(
            "unsupported_format",
            "Use a .dxf output name.",
        ));
    }
    if !matches!(detect_format(input)?, GisFormat::Geopackage) {
        return Err(ToolError::new(
            "unsupported_format",
            "Supply a .gpkg dataset.",
        ));
    }
    let db = open_snapshot(input)?;
    let mut report = ConversionReport::default();
    let mut entities = Vec::new();
    for layer in load_gpkg_layers(&db)? {
        let table = quote_ident(&layer.table_name);
        let geom = quote_ident(&layer.geom_col);
        let has_layer_field = db
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info(?1) WHERE name = ?2 COLLATE NOCASE)",
                rusqlite::params![layer.table_name, layer_field],
                |row| row.get::<_, bool>(0),
            )
            .map_err(read_error)?;
        let attribute = if has_layer_field {
            format!("CAST({} AS TEXT)", quote_ident(layer_field))
        } else {
            "NULL".to_owned()
        };
        let mut statement = db
            .prepare_with_flags(
                &format!("SELECT {geom}, {attribute} FROM {table} ORDER BY _rowid_"),
                PrepFlags::SQLITE_PREPARE_NO_VTAB,
            )
            .map_err(read_error)?;
        let mut rows = statement.query([]).map_err(read_error)?;
        while let Some(row) = rows.next().map_err(read_error)? {
            let Some(blob) = row.get::<_, Option<Vec<u8>>>(0).map_err(read_error)? else {
                report.skipped_empty_features += 1;
                continue;
            };
            let geometry = decode_gpkg_geometry(&blob)?;
            let mut parts = Vec::new();
            collect_parts(
                &geometry.geojson,
                &mut parts,
                &mut report.coordinates_without_z,
            )?;
            if parts.is_empty() {
                report.skipped_empty_features += 1;
                continue;
            }
            let name = row
                .get::<_, Option<String>>(1)
                .map_err(read_error)?
                .filter(|value| !value.is_empty())
                .unwrap_or_else(|| layer.table_name.clone());
            validate_layer_name(&name)?;
            report.feature_count += 1;
            entities.extend(parts.into_iter().map(|geometry| (name.clone(), geometry)));
        }
    }
    if entities.is_empty() {
        return Err(ToolError::new(
            "invalid_input",
            "No non-empty vector geometry found in the GeoPackage.",
        ));
    }

    let layers: BTreeSet<&str> = entities.iter().map(|(layer, _)| layer.as_str()).collect();
    report.layer_count = layers.len();
    let mut writer = DxfWriter::new(&layers);
    for (layer, entity) in &entities {
        report.entity_count += writer.geometry(layer, entity);
    }
    let drawing = writer.finish();
    std::fs::write(output, &drawing).map_err(write_error)?;
    let saved = std::fs::read(output).map_err(write_error)?;
    if saved != drawing.as_bytes() {
        return Err(ToolError::new(
            "internal_error",
            "The staged DXF failed its read-back check.",
        ));
    }
    Ok(report)
}

fn open_snapshot(path: &Path) -> Result<Connection, ToolError> {
    // SQLite must not read or create sidecars next to the caller's file. Reject active
    // sidecars instead of silently ignoring any uncheckpointed changes.
    for suffix in ["-wal", "-journal"] {
        let mut sidecar = path.as_os_str().to_os_string();
        sidecar.push(suffix);
        match std::fs::symlink_metadata(&sidecar) {
            Ok(_) => {
                return Err(ToolError::new(
                    "invalid_input",
                    "Close writers and checkpoint the GeoPackage before converting it.",
                ));
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => {
                return Err(ToolError::new(
                    "cannot_open_gis",
                    format!("Cannot inspect GeoPackage: {error}"),
                ));
            }
        }
    }
    let mut uri = "file:".to_owned();
    for &byte in path.as_os_str().as_encoded_bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'/' | b':' | b'.' | b'-' | b'_') {
            uri.push(char::from(byte));
        } else {
            let _ = write!(uri, "%{byte:02X}");
        }
    }
    uri.push_str("?immutable=1");
    let db = Connection::open_with_flags(
        uri,
        OpenFlags::SQLITE_OPEN_READ_ONLY
            | OpenFlags::SQLITE_OPEN_URI
            | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .map_err(read_error)?;
    db.execute_batch("PRAGMA trusted_schema = OFF; PRAGMA temp_store = MEMORY;")
        .map_err(read_error)?;
    Ok(db)
}

fn read_error(error: rusqlite::Error) -> ToolError {
    ToolError::new(
        "cannot_open_gis",
        format!("Cannot read GeoPackage vector data: {error}"),
    )
}

fn write_error(error: std::io::Error) -> ToolError {
    ToolError::new(
        "internal_error",
        format!("Cannot write or verify DXF output: {error}"),
    )
}

fn invalid_geometry() -> ToolError {
    ToolError::new(
        "cannot_open_gis",
        "Invalid point, line or polygon coordinates. Check the GeoPackage geometry.",
    )
}

fn collect_parts(
    geometry: &Value,
    parts: &mut Vec<Geometry>,
    missing_z: &mut usize,
) -> Result<(), ToolError> {
    if geometry.is_null() {
        return Ok(());
    }
    let kind = geometry["type"].as_str().ok_or_else(invalid_geometry)?;
    let coordinates = &geometry["coordinates"];
    match kind {
        "Point" | "LineString" | "Polygon" => {
            collect_primitive(kind, coordinates, parts, missing_z)
        }
        "MultiPoint" | "MultiLineString" | "MultiPolygon" => {
            for part in coordinates.as_array().ok_or_else(invalid_geometry)? {
                collect_primitive(&kind[5..], part, parts, missing_z)?;
            }
            Ok(())
        }
        "GeometryCollection" => {
            for part in geometry["geometries"]
                .as_array()
                .ok_or_else(invalid_geometry)?
            {
                collect_parts(part, parts, missing_z)?;
            }
            Ok(())
        }
        _ => Err(invalid_geometry()),
    }
}

fn collect_primitive(
    kind: &str,
    coordinates: &Value,
    parts: &mut Vec<Geometry>,
    missing_z: &mut usize,
) -> Result<(), ToolError> {
    let values = coordinates.as_array().ok_or_else(invalid_geometry)?;
    if values.is_empty() {
        return Ok(());
    }
    let geometry = match kind {
        "Point" => Geometry::Point(xyz(coordinates, missing_z)?),
        "LineString" if values.len() >= 2 => Geometry::Line(vertices(values, missing_z)?),
        "Polygon" => {
            let mut rings = Vec::with_capacity(values.len());
            for value in values {
                let ring = vertices(value.as_array().ok_or_else(invalid_geometry)?, missing_z)?;
                if ring.len() < 4 || ring.first() != ring.last() {
                    return Err(invalid_geometry());
                }
                rings.push(ring);
            }
            Geometry::Polygon(rings)
        }
        _ => return Err(invalid_geometry()),
    };
    parts.push(geometry);
    Ok(())
}

fn vertices(values: &[Value], missing_z: &mut usize) -> Result<Vec<Xyz>, ToolError> {
    values.iter().map(|value| xyz(value, missing_z)).collect()
}

fn xyz(value: &Value, missing_z: &mut usize) -> Result<Xyz, ToolError> {
    let values = value.as_array().ok_or_else(invalid_geometry)?;
    let x = value[0].as_f64().ok_or_else(invalid_geometry)?;
    let y = value[1].as_f64().ok_or_else(invalid_geometry)?;
    let z = if values.len() == 2 {
        *missing_z += 1;
        0.0
    } else {
        value[2].as_f64().ok_or_else(invalid_geometry)?
    };
    Ok([x, y, z])
}

fn validate_layer_name(name: &str) -> Result<(), ToolError> {
    if name.trim() != name
        || name.chars().count() > 255
        || name
            .chars()
            .any(|character| character.is_control() || "<>/\\\":;?*|=`".contains(character))
    {
        return Err(ToolError::new(
            "invalid_input",
            "A layer name cannot be represented in DXF. Choose a layer_field with valid DXF layer names.",
        ));
    }
    Ok(())
}

struct DxfWriter {
    drawing: String,
    polygon_id: usize,
}

impl DxfWriter {
    fn new(layers: &BTreeSet<&str>) -> Self {
        let mut drawing = String::new();
        drawing.push_str("0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1021\n0\nENDSEC\n");
        drawing.push_str("0\nSECTION\n2\nTABLES\n0\nTABLE\n2\nAPPID\n70\n1\n");
        drawing.push_str(concat!(
            "0\nAPPID\n100\nAcDbSymbolTableRecord\n100\nAcDbRegAppTableRecord\n",
            "2\nSPATIAL_CAD\n70\n0\n0\nENDTAB\n0\nTABLE\n2\nLAYER\n"
        ));
        let _ = write!(drawing, "70\n{}\n", layers.len());
        for layer in layers {
            let _ = write!(
                drawing,
                concat!(
                    "0\nLAYER\n100\nAcDbSymbolTableRecord\n100\nAcDbLayerTableRecord\n",
                    "2\n{}\n70\n0\n62\n7\n6\nCONTINUOUS\n"
                ),
                layer
            );
        }
        drawing.push_str("0\nENDTAB\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n");
        Self {
            drawing,
            polygon_id: 0,
        }
    }

    fn geometry(&mut self, layer: &str, geometry: &Geometry) -> usize {
        match geometry {
            Geometry::Point([x, y, z]) => {
                let _ = write!(
                    self.drawing,
                    "0\nPOINT\n100\nAcDbEntity\n8\n{layer}\n100\nAcDbPoint\n10\n{x}\n20\n{y}\n30\n{z}\n"
                );
                1
            }
            Geometry::Line(points) => {
                self.polyline(layer, points, None);
                1
            }
            Geometry::Polygon(rings) => {
                for (index, ring) in rings.iter().enumerate() {
                    self.polyline(layer, &ring[..ring.len() - 1], Some(index));
                }
                self.polygon_id += 1;
                rings.len()
            }
        }
    }

    fn polyline(&mut self, layer: &str, points: &[Xyz], ring_index: Option<usize>) {
        let flags = if ring_index.is_some() { 9 } else { 8 };
        let _ = write!(
            self.drawing,
            concat!(
                "0\nPOLYLINE\n100\nAcDbEntity\n8\n{}\n100\nAcDb3dPolyline\n",
                "66\n1\n10\n0\n20\n0\n30\n0\n70\n{}\n"
            ),
            layer, flags
        );
        if let Some(index) = ring_index {
            let _ = write!(
                self.drawing,
                "1001\nSPATIAL_CAD\n1000\n{}\n1071\n{index}\n",
                self.polygon_id
            );
        }
        for [x, y, z] in points {
            let _ = write!(
                self.drawing,
                concat!(
                    "0\nVERTEX\n100\nAcDbEntity\n8\n{}\n100\nAcDbVertex\n100\nAcDb3dPolylineVertex\n",
                    "10\n{}\n20\n{}\n30\n{}\n70\n32\n"
                ),
                layer, x, y, z
            );
        }
        let _ = write!(self.drawing, "0\nSEQEND\n100\nAcDbEntity\n8\n{layer}\n");
    }

    fn finish(mut self) -> String {
        self.drawing.push_str("0\nENDSEC\n0\nEOF\n");
        self.drawing
    }
}
