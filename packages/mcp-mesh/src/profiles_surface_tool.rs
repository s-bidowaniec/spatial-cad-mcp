//! MCP arguments and atomic publication for station-profile reconstruction.

use std::path::Path;

use cad_envelope::{Envelope, ToolError, publish_output, run_blocking_envelope, run_envelope};
use cad_sandbox::WorkspaceSandbox;
use rmcp::model::JsonObject;
use rmcp::schemars;
use serde::{Deserialize, Serialize};

use crate::mesh::{load_mesh_file, write_mesh_file_with_sections};
use crate::profile::StationDirection;
use crate::profiles_surface::{Section, build};

pub(crate) const TOOL: &str = "cadmesh_profiles_surface";

#[derive(Debug, Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Params {
    /// Ordered XY alignment vertices, with positive length on every segment.
    #[schemars(length(min = 2))]
    axis: Vec<[f64; 2]>,
    /// Station at the first axis vertex, in XY units.
    station_start: f64,
    /// Whether stations increase or decrease along the axis vertex order.
    station_direction: StationDirection,
    /// Inclusive [minimum, maximum] station range. Both bounds need explicit profiles.
    station_range: [f64; 2],
    /// Cross-sections in any order, with exactly one per station and none outside the range.
    #[schemars(length(min = 2))]
    profiles: Vec<Section>,
    /// New plain .2dm filename for the TIN and profile node strings under workspace outputs.
    output_name: String,
}

#[derive(Serialize, schemars::JsonSchema)]
pub(crate) struct Data {
    output_path: String,
    station_range: [f64; 2],
    profile_count: usize,
    vertex_count: usize,
    triangle_count: usize,
}

pub(crate) async fn call(sandbox: WorkspaceSandbox, arguments: JsonObject) -> Envelope {
    let params: Params = match serde_json::from_value(serde_json::Value::Object(arguments)) {
        Ok(params) => params,
        Err(error) => {
            return run_envelope::<Data, _>(TOOL, || {
                Err(ToolError::new(
                    "invalid_input",
                    format!("Check profile arguments: {error}"),
                ))
            });
        }
    };
    run_blocking_envelope(TOOL, move || {
        let data = publish_output(&sandbox, &params.output_name, |output| {
            let extension = Path::new(&params.output_name)
                .extension()
                .and_then(|ext| ext.to_str());
            if !extension.is_some_and(|ext| ext.eq_ignore_ascii_case("2dm")) {
                return Err(ToolError::new(
                    "unsupported_format",
                    "Choose a .2dm output filename.",
                ));
            }
            let surface = build(
                &params.axis,
                params.station_start,
                params.station_direction,
                params.station_range,
                params.profiles,
            )?;
            write_mesh_file_with_sections(&surface.mesh, &surface.sections, output)?;
            let verified = load_mesh_file(output)?;
            if verified.vertices != surface.mesh.vertices
                || verified.faces.len() != surface.mesh.faces.len()
                || verified
                    .faces
                    .iter()
                    .zip(&surface.mesh.faces)
                    .any(|(a, b)| a.verts != b.verts)
            {
                return Err(ToolError::new(
                    "internal_error",
                    "The staged TIN failed its read-back check.",
                ));
            }
            Ok(Data {
                output_path: format!("outputs/{}", params.output_name),
                station_range: params.station_range,
                profile_count: surface.sections.len(),
                vertex_count: surface.mesh.vertices.len(),
                triangle_count: surface.mesh.faces.len(),
            })
        })?;
        Ok((data, None))
    })
    .await
}
