//! Workspace inputs and optional atomic publication for visual layout comparison.

use std::{collections::HashSet, fs, time::Instant};

use cad_envelope::{Envelope, ToolError, err_json, ok_json, resolve_input_file};
use cad_sandbox::WorkspaceSandbox;
use rmcp::schemars;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

use crate::qpt::{WORKERS, publish_bundle, run_worker, stage_error};

const TOOL: &str = "gis_diff_template";

#[derive(Debug, Deserialize, Serialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
struct Region {
    id: String,
    /// Top-left x/y, width and height in millimetres.
    box_mm: [f64; 4],
}

#[derive(Debug, Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct DiffTemplateParams {
    reference_pdf_path: String,
    /// A standalone, self-contained QGIS print template. Exclusive with candidate_pdf_path.
    qpt_path: Option<String>,
    /// An already-rendered candidate PDF. Exclusive with qpt_path.
    candidate_pdf_path: Option<String>,
    /// One-based reference PDF page. Defaults to 1.
    reference_page: Option<u32>,
    /// One-based candidate PDF or QPT page. Defaults to 1.
    candidate_page: Option<u32>,
    /// Physical grid resolution, 36 through 300. Defaults to 150.
    dpi: Option<u32>,
    /// Maximum absolute RGB channel change counted as equal, 0 through 254. Defaults to 32.
    pixel_threshold: Option<u8>,
    #[serde(default)]
    regions: Vec<Region>,
    /// Interior rectangles to omit from comparison, e.g. map content with different bindings.
    #[serde(default)]
    exclude_mm: Vec<[f64; 4]>,
    /// Optional new directory under outputs for diff.json, overlay.png and heatmap.png.
    output_name: Option<String>,
}

pub async fn diff_template(sandbox: &WorkspaceSandbox, params: DiffTemplateParams) -> Envelope {
    let started = Instant::now();
    match compare(sandbox, params).await {
        Ok(data) => Envelope::new(ok_json(TOOL, &data, None, started)),
        Err(error) => Envelope::new(err_json(TOOL, &error, started)),
    }
}

async fn compare(
    sandbox: &WorkspaceSandbox,
    params: DiffTemplateParams,
) -> Result<Value, ToolError> {
    let invalid = |message| ToolError::new("invalid_input", message);
    let resolve = |path| resolve_input_file(sandbox, path);
    let (candidate, is_qpt) = match (&params.qpt_path, &params.candidate_pdf_path) {
        (Some(path), None) => (resolve(path)?, true),
        (None, Some(path)) => (resolve(path)?, false),
        _ => {
            return Err(invalid(
                "Supply exactly one of qpt_path or candidate_pdf_path.",
            ));
        }
    };
    let reference = resolve(&params.reference_pdf_path)?;
    let dpi = params.dpi.unwrap_or(150);
    let threshold = params.pixel_threshold.unwrap_or(32);
    let reference_page = params.reference_page.unwrap_or(1);
    let candidate_page = params.candidate_page.unwrap_or(1);
    let valid_box = |b: &[f64; 4]| {
        b.iter()
            .all(|v| v.is_finite() && (0.0..=5000.0).contains(v))
            && b[2] > 0.0
            && b[3] > 0.0
    };
    let mut ids = HashSet::new();
    if !(36..=300).contains(&dpi)
        || threshold == 255
        || reference_page == 0
        || candidate_page == 0
        || params.regions.len() > 16
        || params.exclude_mm.len() > 32
        || params.regions.iter().any(|r| {
            r.id.is_empty() || r.id.len() > 64 || !ids.insert(&r.id) || !valid_box(&r.box_mm)
        })
        || !params.exclude_mm.iter().all(valid_box)
    {
        return Err(invalid(
            "Use valid pages, DPI, threshold, unique region IDs and bounded boxes.",
        ));
    }
    let output = params
        .output_name
        .as_deref()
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
    fs::write(
        &request,
        json!({
            "reference": reference, "candidate": candidate, "is_qpt": is_qpt,
            "reference_page": reference_page, "candidate_page": candidate_page,
            "dpi": dpi, "threshold": threshold, "regions": params.regions,
            "exclude_mm": params.exclude_mm, "artifacts": output.is_some(),
        })
        .to_string(),
    )
    .map_err(|_| stage_error())?;
    let mut data = run_worker(&request, "mcp_gis_pdf.diff").await?;
    if let (Some(output), Some(name)) = (output, params.output_name) {
        publish_bundle(&stage.path().join("bundle"), &output)?;
        data["report_path"] = json!(format!("outputs/{name}/diff.json"));
        data["overlay_path"] = json!(format!("outputs/{name}/overlay.png"));
        data["heatmap_path"] = json!(format!("outputs/{name}/heatmap.png"));
    }
    Ok(data)
}
