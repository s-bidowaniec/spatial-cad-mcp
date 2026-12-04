//! Sandboxed listing and revision publication for standalone QGIS layouts.

use std::{fs, time::Instant};

use cad_envelope::{Envelope, ToolError, err_json, ok_json, resolve_input_file};
use cad_sandbox::WorkspaceSandbox;
use rmcp::schemars;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

use crate::qpt::{WORKERS, publish_bundle, run_worker, stage_error};

#[derive(Debug, Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct ListElementsParams {
    /// Standalone QPT path relative to the workspace root.
    qpt_path: String,
    /// Number of elements, 1 through 25. Defaults to 25.
    limit: Option<u32>,
    /// Zero-based offset. Defaults to 0.
    offset: Option<u32>,
}

#[derive(Debug, Deserialize, Serialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
struct Style {
    /// Label color as #RRGGBB or #AARRGGBB.
    text_color: Option<String>,
    /// Label font size in points.
    font_size_pt: Option<f64>,
    /// Shape, polygon or map frame background color as #RRGGBB or #AARRGGBB.
    fill_color: Option<String>,
    /// Shape, polygon, polyline or map frame stroke color as #RRGGBB or #AARRGGBB.
    stroke_color: Option<String>,
    /// Stroke width in millimetres.
    stroke_width_mm: Option<f64>,
}

#[derive(Debug, Deserialize, Serialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
struct ElementEdit {
    /// Stable, case-sensitive ID from gis_list_elements.
    element_id: String,
    /// Page-relative top-left x/y and local width/height in millimetres.
    box_mm: Option<[f64; 4]>,
    /// Replacement plain text for a label.
    text: Option<String>,
    /// Typed replacement values for supported style properties.
    style: Option<Style>,
}

#[derive(Debug, Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct AdjustElementParams {
    /// Standalone QPT path relative to the workspace root.
    qpt_path: String,
    /// SHA-256 of the current QPT from gis_list_elements.
    expected_sha256: String,
    /// Stable ID for a single edit. Omit when using edits.
    element_id: Option<String>,
    /// Page-relative top-left x/y and local width/height in millimetres for a single edit.
    box_mm: Option<[f64; 4]>,
    /// Replacement plain text for a single edit.
    text: Option<String>,
    /// Typed replacement style for a single edit.
    style: Option<Style>,
    /// Batch of 1 through 1,000 edits with distinct IDs. Omit all single-edit fields.
    edits: Option<Vec<ElementEdit>>,
    /// New plain directory name under outputs for the revised QPT and patch.
    output_name: String,
}

pub async fn list_elements(sandbox: &WorkspaceSandbox, params: ListElementsParams) -> Envelope {
    let started = Instant::now();
    let limit = params.limit.unwrap_or(25);
    let result = if (1..=25).contains(&limit) {
        elements(
            sandbox,
            &params.qpt_path,
            None,
            json!({"limit": limit, "offset": params.offset.unwrap_or(0)}),
        )
        .await
    } else {
        Err(ToolError::new(
            "invalid_input",
            "Use a limit from 1 through 25.",
        ))
    };
    element_envelope("gis_list_elements", result, started)
}

pub async fn adjust_element(sandbox: &WorkspaceSandbox, params: AdjustElementParams) -> Envelope {
    let started = Instant::now();
    let result = match (params.element_id, params.edits) {
        (Some(element_id), None) => {
            let edit = ElementEdit {
                element_id,
                box_mm: params.box_mm,
                text: params.text,
                style: params.style,
            };
            elements(
                sandbox,
                &params.qpt_path,
                Some(&params.output_name),
                json!({"expected_sha256": params.expected_sha256, "edits": [edit], "batch": false}),
            )
            .await
        }
        (None, Some(edits))
            if (1..=1000).contains(&edits.len())
                && params.box_mm.is_none()
                && params.text.is_none()
                && params.style.is_none() =>
        {
            elements(
                sandbox,
                &params.qpt_path,
                Some(&params.output_name),
                json!({"expected_sha256": params.expected_sha256, "edits": edits, "batch": true}),
            )
            .await
        }
        _ => Err(ToolError::new(
            "invalid_input",
            "Use a single element_id or a batch of 1 through 1,000 edits.",
        )),
    };
    element_envelope("gis_adjust_element", result, started)
}

fn element_envelope(tool: &str, result: Result<Value, ToolError>, started: Instant) -> Envelope {
    match result {
        Ok(data) => Envelope::new(ok_json(tool, &data, None, started)),
        Err(error) => Envelope::new(err_json(tool, &error, started)),
    }
}

async fn elements(
    sandbox: &WorkspaceSandbox,
    source: &str,
    name: Option<&str>,
    mut job: Value,
) -> Result<Value, ToolError> {
    let input = resolve_input_file(sandbox, source)?;
    let output = name
        .map(|name| sandbox.resolve_output(name))
        .transpose()
        .map_err(ToolError::from_sandbox)?;
    let _slot = WORKERS.try_acquire().map_err(|_| {
        let mut error = ToolError::new("qgis_worker_busy", "Retry after a layout worker finishes.");
        error.retryable = true;
        error
    })?;
    let stage = match output.as_deref().and_then(std::path::Path::parent) {
        Some(parent) => tempfile::tempdir_in(parent),
        None => tempfile::tempdir(),
    }
    .map_err(|_| stage_error())?;
    let request = stage.path().join("request.json");
    job["qpt"] = json!(input);
    let bytes = job.to_string();
    if bytes.len() > 8 * 1024 * 1024 {
        return Err(ToolError::new(
            "layout_limit_exceeded",
            "Reduce the adjustment request size.",
        ));
    }
    fs::write(&request, bytes).map_err(|_| stage_error())?;
    let mut report = run_worker(&request, "mcp_gis_pdf.adjust").await?;
    if let (Some(output), Some(name)) = (output, name) {
        publish_bundle(&stage.path().join("bundle"), &output)?;
        report["qpt_path"] = json!(format!("outputs/{name}/layout.qpt"));
        report["patch_path"] = json!(format!("outputs/{name}/patch.json"));
    }
    Ok(report)
}
