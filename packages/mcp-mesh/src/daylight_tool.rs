//! MCP parameters, result pagination, and optional DXF or GeoJSON publication.

use crate::cad3d::{DxfUnits, write_dxf_polylines_3d};
use crate::daylight::{Daylight, Direction, Piece, PieceGeometry, Side, Vertex};
use crate::mesh::load_mesh_file;
use cad_envelope::{
    Envelope, ToolError, paginate, publish_output, resolve_input_file, run_blocking_envelope,
    run_envelope,
};
use cad_sandbox::WorkspaceSandbox;
use rmcp::model::{JsonObject, object};
use rmcp::schemars;
use serde::{Deserialize, Serialize};
use serde_json::{Map, json};
use std::path::Path;
use std::sync::Arc;

const TOOL: &str = "cadmesh_daylight_line";

#[derive(Debug, Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct DaylightParams {
    /// Path to a 2.5D terrain mesh (.2dm, .obj, .stl), relative to MCP_CAD_WORKSPACE_ROOT.
    mesh_path: String,
    /// Directed 3D start polyline, at least two XYZ points with nonzero XY segment lengths.
    #[schemars(length(min = 2))]
    start_polyline: Vec<[f64; 3]>,
    /// Positive horizontal run per unit vertical rise for cut, e.g. 2 for 2H:1V.
    cut_ratio: f64,
    /// Positive horizontal run per unit vertical drop for fill, e.g. 3 for 3H:1V.
    fill_ratio: f64,
    /// Search side relative to the direction of each input segment, default both.
    #[serde(default)]
    direction: Direction,
    /// Maximum horizontal search distance in mesh units. Default 100.
    max_distance: Option<f64>,
    /// Optional new plain .dxf or .geojson file name under outputs. Omit for read-only use.
    output_name: Option<String>,
    /// Pieces per page (default 50, maximum 200). An export includes all contacts.
    limit: Option<i64>,
    /// Zero-based piece offset. Omit output_name when fetching subsequent pages.
    offset: Option<i64>,
}

#[derive(Serialize, schemars::JsonSchema)]
struct DaylightData {
    mesh_path: String,
    contact_count: usize,
    no_contact_count: usize,
    pieces: Vec<Piece>,
    output_path: Option<String>,
}

pub(crate) fn output_schema() -> Arc<JsonObject> {
    let mut generator = schemars::SchemaGenerator::default();
    let data = generator.subschema_for::<DaylightData>();
    let definitions = generator.take_definitions(true);
    object(json!({
        "type": "object",
        "required": ["ok", "meta"],
        "oneOf": [
            {"properties": {"ok": {"const": true}}, "required": ["data"]},
            {"properties": {"ok": {"const": false}}, "required": ["error"]},
        ],
        "properties": {
            "ok": {"type": "boolean"},
            "data": data,
            "error": {
                "type": "object",
                "required": ["code", "message", "retryable"],
                "properties": {
                    "code": {"type": "string"}, "message": {"type": "string"},
                    "retryable": {"type": "boolean"},
                    "hints": {"type": "array", "items": {"type": "string"}}
                }
            },
            "meta": {"type": "object", "required": ["tool", "duration_ms"]},
        },
        "$defs": definitions,
    }))
    .into()
}

pub(crate) async fn call(sandbox: WorkspaceSandbox, arguments: JsonObject) -> Envelope {
    // Deserialize here so argument errors also use the MCP result envelope.
    let params: DaylightParams = match serde_json::from_value(serde_json::Value::Object(arguments))
    {
        Ok(params) => params,
        Err(error) => {
            return run_envelope::<DaylightData, _>(TOOL, || {
                Err(ToolError::new(
                    "invalid_input",
                    format!("Check daylight parameters: {error}"),
                ))
            });
        }
    };
    run_blocking_envelope(TOOL, move || {
        let daylight = Daylight::new(
            &params.start_polyline,
            params.cut_ratio,
            params.fill_ratio,
            params.max_distance.unwrap_or(100.0),
            params.direction,
        )?;
        paginate::<Piece>(&[], params.limit, params.offset)?;
        let mesh_path = resolve_input_file(&sandbox, &params.mesh_path)?;
        let format = params
            .output_name
            .as_deref()
            .map(|name| {
                let format = OutputFormat::from_path(Path::new(name))?;
                sandbox
                    .resolve_output(name)
                    .map_err(ToolError::from_sandbox)?;
                Ok::<_, ToolError>(format)
            })
            .transpose()?;
        let pieces = daylight.trace(&load_mesh_file(&mesh_path)?)?;
        let page = paginate(&pieces, params.limit, params.offset)?;
        let no_contact_count = pieces
            .iter()
            .filter(|piece| matches!(piece.geometry, PieceGeometry::NoContact { .. }))
            .count();
        let output_path = if let (Some(name), Some(format)) = (params.output_name, format) {
            publish_output(&sandbox, &name, |path| format.write(&pieces, path))?;
            Some(format!("outputs/{name}"))
        } else {
            None
        };
        let mut meta = Map::new();
        meta.insert("pagination".to_owned(), page.meta_value());
        Ok((
            DaylightData {
                mesh_path: params.mesh_path,
                contact_count: pieces.len() - no_contact_count,
                no_contact_count,
                pieces: page.items,
                output_path,
            },
            Some(meta),
        ))
    })
    .await
}

enum OutputFormat {
    Dxf,
    GeoJson,
}

impl OutputFormat {
    fn from_path(path: &Path) -> Result<Self, ToolError> {
        match path
            .extension()
            .and_then(|ext| ext.to_str())
            .map(str::to_ascii_lowercase)
            .as_deref()
        {
            Some("dxf") => Ok(Self::Dxf),
            Some("geojson") => Ok(Self::GeoJson),
            _ => Err(ToolError::new(
                "invalid_input",
                "Use a .dxf or .geojson output name.",
            )),
        }
    }

    fn write(self, pieces: &[Piece], path: &Path) -> Result<(), ToolError> {
        let lines = assemble_lines(pieces);
        match self {
            Self::Dxf => {
                let points: Vec<Vec<_>> = lines
                    .iter()
                    .map(|line| line.vertices.iter().map(|v| v.point).collect())
                    .collect();
                let refs: Vec<_> = lines
                    .iter()
                    .zip(&points)
                    .map(|(line, points)| {
                        let layer = match line.side {
                            Side::Left => "Daylight_Left",
                            Side::Right => "Daylight_Right",
                        };
                        (layer, points.as_slice(), false)
                    })
                    .collect();
                write_dxf_polylines_3d(&refs, path, DxfUnits::Unspecified)
            }
            Self::GeoJson => write_geojson(&lines, path),
        }
    }
}

struct Line {
    segment_index: usize,
    side: Side,
    vertices: Vec<Vertex>,
    start_inclusive: bool,
    end_inclusive: bool,
}

fn assemble_lines(pieces: &[Piece]) -> Vec<Line> {
    let mut lines: Vec<Line> = Vec::new();
    for piece in pieces {
        let (vertices, start_inclusive, end_inclusive): (&[Vertex], _, _) = match &piece.geometry {
            PieceGeometry::Span {
                vertices,
                start_inclusive,
                end_inclusive,
            } => (vertices, *start_inclusive, *end_inclusive),
            PieceGeometry::Point { vertices } => (vertices, true, true),
            PieceGeometry::NoContact { .. } => continue,
        };
        if let Some(line) = lines.last_mut()
            && line.side == piece.side
            && line.segment_index == piece.segment_index
            && line.end_inclusive
            && start_inclusive
            && line.vertices.len() >= 2
            && vertices.len() == 2
            && line
                .vertices
                .last()
                .is_some_and(|last| last.station == vertices[0].station)
        {
            line.vertices.push(vertices[1]);
            line.end_inclusive = end_inclusive;
        } else {
            lines.push(Line {
                segment_index: piece.segment_index,
                side: piece.side,
                vertices: vertices.to_vec(),
                start_inclusive,
                end_inclusive,
            });
        }
    }
    lines
}

fn write_geojson(lines: &[Line], path: &Path) -> Result<(), ToolError> {
    let features: Vec<_> = lines
        .iter()
        .map(|line| {
            let coordinates: Vec<_> = line.vertices.iter().map(|v| v.point).collect();
            let distances: Vec<_> = line.vertices.iter().map(|v| v.distance).collect();
            let stations: Vec<_> = line.vertices.iter().map(|v| v.station).collect();
            let geometry = if let [point] = coordinates.as_slice() {
                json!({"type": "Point", "coordinates": point})
            } else {
                json!({"type": "LineString", "coordinates": coordinates})
            };
            json!({
                "type": "Feature",
                "geometry": geometry,
                "properties": {
                    "segment_index": line.segment_index, "side": line.side,
                    "distances": distances, "stations": stations,
                    "start_inclusive": line.start_inclusive, "end_inclusive": line.end_inclusive,
                },
            })
        })
        .collect();
    let document = json!({"type": "FeatureCollection", "features": features});
    let file = std::fs::File::create(path).map_err(|error| {
        ToolError::new(
            "internal_error",
            format!("Cannot create GeoJSON output: {error}"),
        )
    })?;
    serde_json::to_writer(file, &document).map_err(|error| {
        ToolError::new(
            "internal_error",
            format!("Cannot write GeoJSON output: {error}"),
        )
    })
}
