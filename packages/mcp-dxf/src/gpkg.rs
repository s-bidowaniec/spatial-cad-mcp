//! Write linear DXF geometry to GeoPackage feature tables with XYZ WKB.

use crate::cad3d::extract_exchange_geometry;
use cad_envelope::ToolError;
use rusqlite::{Connection, params};
use serde::Serialize;
use std::collections::BTreeMap;
use std::path::Path;

type Xyz = [f64; 3];

const SCHEMA: &str = "
PRAGMA application_id = 0x47504b47;
PRAGMA user_version = 10300;
PRAGMA foreign_keys = ON;
CREATE TABLE gpkg_spatial_ref_sys (
    srs_name TEXT NOT NULL, srs_id INTEGER PRIMARY KEY,
    organization TEXT NOT NULL, organization_coordsys_id INTEGER NOT NULL,
    definition TEXT NOT NULL, description TEXT
);
CREATE TABLE gpkg_contents (
    table_name TEXT PRIMARY KEY NOT NULL, data_type TEXT NOT NULL,
    identifier TEXT UNIQUE, description TEXT DEFAULT '',
    last_change DATETIME NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    min_x DOUBLE, min_y DOUBLE, max_x DOUBLE, max_y DOUBLE,
    srs_id INTEGER REFERENCES gpkg_spatial_ref_sys(srs_id)
);
CREATE TABLE gpkg_geometry_columns (
    table_name TEXT NOT NULL REFERENCES gpkg_contents(table_name), column_name TEXT NOT NULL,
    geometry_type_name TEXT NOT NULL, srs_id INTEGER NOT NULL REFERENCES gpkg_spatial_ref_sys(srs_id),
    z TINYINT NOT NULL, m TINYINT NOT NULL,
    PRIMARY KEY (table_name, column_name), UNIQUE (table_name)
);
INSERT INTO gpkg_spatial_ref_sys VALUES
    ('Undefined Cartesian', -1, 'NONE', -1, 'undefined', NULL),
    ('Undefined Geographic', 0, 'NONE', 0, 'undefined', NULL);
";

#[derive(Serialize)]
pub struct ConversionReport {
    pub feature_count: usize,
    pub point_count: usize,
    pub line_count: usize,
    pub polygon_count: usize,
    pub skipped_entities: usize,
    pub srs_id: i32,
}

type Features = Vec<(String, Vec<Vec<Xyz>>)>;
type PolygonRings = BTreeMap<u32, (String, BTreeMap<u32, Vec<Xyz>>)>;

/// Convert selected DXF entities to one feature table per geometry type.
pub fn write_gpkg(
    input: &Path,
    output: &Path,
    layers: &[String],
    epsg: Option<i32>,
    crs_wkt: Option<&str>,
) -> Result<ConversionReport, ToolError> {
    let (srs_id, definition) = spatial_reference(epsg, crs_wkt)?;
    let drawing = extract_exchange_geometry(input, layers)?;
    let points: Features = drawing
        .points
        .into_iter()
        .map(|p| (p.layer, vec![vec![p.xyz]]))
        .collect();
    let mut polygons: Features = drawing
        .faces
        .into_iter()
        .map(|f| (f.layer, vec![closed(f.verts)]))
        .collect();
    let mut lines = Features::new();
    let mut grouped = PolygonRings::new();
    for line in drawing.lines {
        if let Some((id, ring)) = line.polygon_ring {
            let (layer, rings) = grouped
                .entry(id)
                .or_insert_with(|| (line.layer.clone(), BTreeMap::new()));
            if !line.closed
                || line.pts.len() < 3
                || *layer != line.layer
                || rings.insert(ring, closed(line.pts)).is_some()
            {
                return Err(invalid_rings());
            }
        } else if line.closed
            && line.pts.len() >= 3
            && (line.pts.len() >= 4 || line.pts.first() != line.pts.last())
        {
            polygons.push((line.layer, vec![closed(line.pts)]));
        } else {
            lines.push((
                line.layer,
                vec![if line.closed {
                    closed(line.pts)
                } else {
                    line.pts
                }],
            ));
        }
    }
    for (_, (layer, rings)) in grouped {
        if rings.keys().copied().ne(0..rings.len() as u32) {
            return Err(invalid_rings());
        }
        polygons.push((layer, rings.into_values().collect()));
    }

    let report = ConversionReport {
        feature_count: points.len() + lines.len() + polygons.len(),
        point_count: points.len(),
        line_count: lines.len(),
        polygon_count: polygons.len(),
        skipped_entities: drawing.skipped_entities,
        srs_id,
    };
    if report.feature_count == 0 {
        return Err(ToolError::new(
            "invalid_input",
            "No supported geometry found. Check the DXF layers and entity types.",
        ));
    }
    let mut db = Connection::open(output).map_err(write_error)?;
    let transaction = db.transaction().map_err(write_error)?;
    transaction.execute_batch(SCHEMA).map_err(write_error)?;
    insert_srs(&transaction, 4326, "WGS 84", crs_definitions::EPSG_4326.wkt)?;
    if let Some(wkt) = definition {
        insert_srs(&transaction, srs_id, &format!("EPSG:{srs_id}"), wkt)?;
    }
    write_table(&transaction, "points", "POINT", 1, &points, srs_id)?;
    write_table(&transaction, "lines", "LINESTRING", 2, &lines, srs_id)?;
    write_table(&transaction, "polygons", "POLYGON", 3, &polygons, srs_id)?;
    transaction.commit().map_err(write_error)?;
    let check: String = db
        .query_row("PRAGMA quick_check", [], |row| row.get(0))
        .map_err(write_error)?;
    if check != "ok" {
        return Err(ToolError::new(
            "internal_error",
            "The staged GeoPackage failed its integrity check.",
        ));
    }
    db.close().map_err(|(_, error)| write_error(error))?;
    Ok(report)
}

fn closed(mut points: Vec<Xyz>) -> Vec<Xyz> {
    if points.first() != points.last() {
        points.push(points[0]);
    }
    points
}

fn invalid_rings() -> ToolError {
    ToolError::new(
        "cannot_open_dxf",
        "Invalid polygon ring grouping. Check the DXF boundary polylines.",
    )
}

fn write_error(error: rusqlite::Error) -> ToolError {
    ToolError::new(
        "internal_error",
        format!("Cannot write GeoPackage: {error}"),
    )
}

fn spatial_reference(
    epsg: Option<i32>,
    wkt: Option<&str>,
) -> Result<(i32, Option<&str>), ToolError> {
    match (epsg, wkt.map(str::trim)) {
        (None, None) => Ok((-1, None)),
        (Some(4326), None) => Ok((4326, None)),
        (Some(code), Some(text))
            if code > 0
                && code != 4326
                && ["PROJCS[", "GEOGCS[", "GEOCCS[", "COMPD_CS[", "VERT_CS["]
                    .iter()
                    .any(|prefix| text.starts_with(prefix))
                && text.ends_with(']') =>
        {
            Ok((code, Some(text)))
        }
        (Some(code), None) => u16::try_from(code)
            .ok()
            .and_then(crs_definitions::from_code)
            .filter(|definition| !definition.wkt.is_empty())
            .map(|definition| (code, Some(definition.wkt)))
            .ok_or_else(invalid_crs),
        _ => Err(invalid_crs()),
    }
}

fn invalid_crs() -> ToolError {
    ToolError::new(
        "invalid_input",
        "Use a known EPSG code, supply its WKT1 definition, or omit the CRS for local coordinates.",
    )
}

fn insert_srs(db: &Connection, id: i32, name: &str, wkt: &str) -> Result<(), ToolError> {
    db.execute(
        "INSERT INTO gpkg_spatial_ref_sys VALUES (?1, ?2, 'EPSG', ?2, ?3, NULL)",
        params![name, id, wkt],
    )
    .map_err(write_error)?;
    Ok(())
}

fn write_table(
    db: &Connection,
    table: &str,
    geometry_type: &str,
    kind: u32,
    rows: &Features,
    srs_id: i32,
) -> Result<(), ToolError> {
    if rows.is_empty() {
        return Ok(());
    }
    db.execute_batch(&format!(
        "CREATE TABLE {table} (fid INTEGER PRIMARY KEY, layer TEXT NOT NULL, geom {geometry_type} NOT NULL)"
    )).map_err(write_error)?;
    let mut insert = db
        .prepare(&format!("INSERT INTO {table}(layer, geom) VALUES (?1, ?2)"))
        .map_err(write_error)?;
    let (mut min_x, mut min_y, mut max_x, mut max_y) = (
        f64::INFINITY,
        f64::INFINITY,
        f64::NEG_INFINITY,
        f64::NEG_INFINITY,
    );
    for (layer, parts) in rows {
        for [x, y, _] in parts.iter().flatten() {
            min_x = min_x.min(*x);
            min_y = min_y.min(*y);
            max_x = max_x.max(*x);
            max_y = max_y.max(*y);
        }
        insert
            .execute(params![layer, encode_geometry(kind, parts, srs_id)])
            .map_err(write_error)?;
    }
    // A fixed last_change value keeps identical conversions reproducible.
    db.execute(
        "INSERT INTO gpkg_contents (table_name, data_type, identifier, last_change, min_x, min_y, max_x, max_y, srs_id)
         VALUES (?1, 'features', ?1, '1970-01-01T00:00:00.000Z', ?2, ?3, ?4, ?5, ?6)",
        params![table, min_x, min_y, max_x, max_y, srs_id],
    ).map_err(write_error)?;
    db.execute(
        "INSERT INTO gpkg_geometry_columns VALUES (?1, 'geom', ?2, ?3, 1, 0)",
        params![table, geometry_type, srs_id],
    )
    .map_err(write_error)?;
    Ok(())
}

fn encode_geometry(kind: u32, parts: &[Vec<Xyz>], srs_id: i32) -> Vec<u8> {
    let mut blob = b"GP\0\x01".to_vec(); // Version zero, little endian, no envelope.
    blob.extend(srs_id.to_le_bytes());
    blob.push(1); // WKB byte order.
    blob.extend((1000 + kind).to_le_bytes()); // ISO WKB XYZ.
    if kind == 3 {
        blob.extend((parts.len() as u32).to_le_bytes());
    }
    for part in parts {
        if kind != 1 {
            blob.extend((part.len() as u32).to_le_bytes());
        }
        for point in part {
            for coordinate in point {
                blob.extend(coordinate.to_le_bytes());
            }
        }
    }
    blob
}
