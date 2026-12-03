//! Sandboxed staging and publication for the optional QGIS layout worker.

use std::{
    collections::BTreeMap,
    env, fs,
    process::Stdio,
    time::{Duration, Instant},
};

use cad_envelope::{Envelope, ToolError, err_json, ok_json, resolve_input_file};
use cad_sandbox::WorkspaceSandbox;
use rmcp::schemars;
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::{io::AsyncReadExt, process::Command, sync::Semaphore, time::timeout};

const TOOL: &str = "gis_convert_template";
const SCHEMA: &str = include_str!("../../../schemas/layout-template.v1.schema.json");
static WORKERS: Semaphore = Semaphore::const_new(2);

#[derive(Debug, Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct ConvertTemplateParams {
    /// Complete layout-template/1 JSON file, relative to MCP_CAD_WORKSPACE_ROOT.
    layout_path: String,
    /// New plain directory name under outputs. The bundle contains layout.qpt and manifest.json.
    output_name: String,
    /// Exact PDF font name to installed QGIS family. Defaults to an empty table.
    #[serde(default)]
    font_substitutions: BTreeMap<String, String>,
}

pub async fn convert_template(
    sandbox: &WorkspaceSandbox,
    params: ConvertTemplateParams,
) -> Envelope {
    let started = Instant::now();
    match convert(sandbox, params).await {
        Ok(data) => Envelope::new(ok_json(TOOL, &data, None, started)),
        Err(error) => Envelope::new(err_json(TOOL, &error, started)),
    }
}

async fn convert(
    sandbox: &WorkspaceSandbox,
    params: ConvertTemplateParams,
) -> Result<Value, ToolError> {
    let source = resolve_input_file(sandbox, &params.layout_path)?;
    let output = sandbox
        .resolve_output(&params.output_name)
        .map_err(ToolError::from_sandbox)?;
    if params.font_substitutions.len() > 256
        || params.font_substitutions.iter().any(|(key, value)| {
            key.is_empty() || value.is_empty() || key.len() > 300 || value.len() > 300
        })
    {
        return Err(ToolError::new(
            "invalid_input",
            "Use up to 256 nonempty font substitutions of at most 300 bytes per name.",
        ));
    }
    let _slot = WORKERS.try_acquire().map_err(|_| {
        let mut error = ToolError::new(
            "qgis_worker_busy",
            "Retry after a QGIS conversion finishes.",
        );
        error.retryable = true;
        error
    })?;
    let parent = output.parent().ok_or_else(stage_error)?;
    let stage = tempfile::tempdir_in(parent).map_err(|_| stage_error())?;
    let request = stage.path().join("request.json");
    fs::write(
        &request,
        json!({
            "root": sandbox.root(),
            "layout": source,
            "font_substitutions": params.font_substitutions,
            "schema": serde_json::from_str::<Value>(SCHEMA).map_err(|_| stage_error())?,
        })
        .to_string(),
    )
    .map_err(|_| stage_error())?;

    let executable = env::var_os("MCP_CAD_PDF_PYTHON").unwrap_or_else(|| "python3".into());
    let child = Command::new(executable)
        .args(["-I", "-B", "-m", "mcp_gis_pdf.convert"])
        .arg(&request)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true)
        .spawn()
        .map_err(|_| worker_error("qgis_worker_unavailable"))?;
    let report = timeout(Duration::from_secs(25), read_report(child))
        .await
        .map_err(|_| worker_error("layout_limit_exceeded"))??;

    let bundle = stage.path().join("bundle");
    rustix::fs::renameat_with(
        rustix::fs::CWD,
        &bundle,
        rustix::fs::CWD,
        &output,
        rustix::fs::RenameFlags::NOREPLACE,
    )
    .map_err(|error| {
        if error == rustix::io::Errno::EXIST {
            ToolError::new("output_exists", "Choose a new, unique output name.")
        } else {
            stage_error()
        }
    })?;
    Ok(json!({
        "qpt_path": format!("outputs/{}/layout.qpt", params.output_name),
        "manifest_path": format!("outputs/{}/manifest.json", params.output_name),
        "page_count": report["page_count"],
        "item_count": report["item_count"],
        "asset_count": report["asset_count"],
        "diagnostic_count": report["diagnostic_count"],
    }))
}

async fn read_report(mut child: tokio::process::Child) -> Result<Value, ToolError> {
    let unavailable = || worker_error("qgis_worker_unavailable");
    let mut output = Vec::new();
    let mut diagnostics = Vec::new();
    let mut stdout = child.stdout.take().ok_or_else(unavailable)?.take(4097);
    let mut stderr = child.stderr.take().ok_or_else(unavailable)?.take(4097);
    tokio::try_join!(
        stdout.read_to_end(&mut output),
        stderr.read_to_end(&mut diagnostics)
    )
    .map_err(|_| unavailable())?;
    if output.len() > 4096 || diagnostics.len() > 4096 {
        return Err(unavailable());
    }
    let status = child.wait().await.map_err(|_| unavailable())?;
    if !status.success() {
        return Err(unavailable().with_hint(format!(
            "PDF worker {status}. Captured {} bytes of stderr with contents redacted.",
            diagnostics.len()
        )));
    }
    let report: Value = serde_json::from_slice(&output).map_err(|_| unavailable())?;
    if let Some(error) = report["error"].as_str() {
        let error = worker_error(error);
        if let Some(status) = report["qgis_exit_status"].as_i64() {
            return Err(error.with_hint(format!(
                "PyQGIS worker exited with status {status}. Stderr contents were redacted."
            )));
        }
        return Err(error);
    }
    Ok(report)
}

fn stage_error() -> ToolError {
    ToolError::new(
        "internal_error",
        "Could not stage or publish the layout bundle.",
    )
}

fn worker_error(code: &str) -> ToolError {
    let (code, message) = match code {
        "invalid_layout_template" => (
            "invalid_layout_template",
            "Supply a complete, valid layout-template/1 JSON file.",
        ),
        "layout_limit_exceeded" => (
            "layout_limit_exceeded",
            "Reduce the number or size of pages, items or assets.",
        ),
        "path_traversal" => (
            "path_traversal",
            "Use workspace-relative source and asset paths without parent segments.",
        ),
        "path_outside_workspace" => (
            "path_outside_workspace",
            "Keep referenced sources and assets inside the workspace.",
        ),
        "qgis_conversion_failed" => (
            "qgis_conversion_failed",
            "QGIS could not write the template. Check the layout and QGIS installation.",
        ),
        _ => (
            "qgis_worker_unavailable",
            "Install the PDF worker and system PyQGIS, then configure MCP_CAD_PDF_PYTHON and MCP_CAD_QGIS_PYTHON.",
        ),
    };
    ToolError::new(code, message)
}
