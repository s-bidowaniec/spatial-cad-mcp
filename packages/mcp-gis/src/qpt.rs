//! Sandboxed staging and publication for the optional QGIS layout worker.

use std::{
    collections::BTreeMap,
    env, fs,
    path::Path,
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
pub(crate) static WORKERS: Semaphore = Semaphore::const_new(2);

#[derive(Debug, Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct ConvertTemplateParams {
    /// Complete layout-template/1 JSON file, relative to MCP_CAD_WORKSPACE_ROOT.
    layout_path: Option<String>,
    /// PDF source, as an alternative to layout_path.
    pdf_path: Option<String>,
    /// One-based PDF page, defaults to 1. Only used with pdf_path.
    page: Option<u32>,
    /// New plain directory name under outputs for layout.qpt, manifest.json and any QML styles.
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
    let source = match (&params.layout_path, &params.pdf_path, params.page) {
        (Some(path), None, None) | (None, Some(path), None | Some(1..)) => {
            resolve_input_file(sandbox, path)?
        }
        _ => {
            return Err(ToolError::new(
                "invalid_input",
                "Use exactly one of layout_path or pdf_path, and a positive page only with pdf_path.",
            ));
        }
    };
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
        let mut error = ToolError::new("qgis_worker_busy", "Retry after a layout worker finishes.");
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
            "source": source,
            "pdf_page": params.pdf_path.as_ref().map(|_| params.page.unwrap_or(1)),
            "font_substitutions": params.font_substitutions,
            "schema": serde_json::from_str::<Value>(SCHEMA).map_err(|_| stage_error())?,
        })
        .to_string(),
    )
    .map_err(|_| stage_error())?;

    let report = run_worker(&request, "mcp_gis_pdf.convert").await?;
    publish_bundle(&stage.path().join("bundle"), &output)?;
    Ok(json!({
        "qpt_path": format!("outputs/{}/layout.qpt", params.output_name),
        "manifest_path": format!("outputs/{}/manifest.json", params.output_name),
        "page_count": report["page_count"],
        "item_count": report["item_count"],
        "asset_count": report["asset_count"],
        "style_count": report["style_count"],
        "unsupported_style_count": report["unsupported_style_count"],
        "diagnostic_count": report["diagnostic_count"],
    }))
}

pub(crate) async fn run_worker(request: &Path, module: &str) -> Result<Value, ToolError> {
    let executable = env::var_os("MCP_CAD_PDF_PYTHON").unwrap_or_else(|| "python3".into());
    let child = Command::new(executable)
        .args(["-I", "-B", "-m", module])
        .arg(request)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true)
        .spawn()
        .map_err(|_| worker_error("qgis_worker_unavailable"))?;
    timeout(Duration::from_secs(25), read_report(child))
        .await
        .map_err(|_| worker_error("layout_limit_exceeded"))?
}

#[cfg(target_os = "linux")]
pub(crate) fn publish_bundle(bundle: &Path, output: &Path) -> Result<(), ToolError> {
    rustix::fs::renameat_with(
        rustix::fs::CWD,
        bundle,
        rustix::fs::CWD,
        output,
        rustix::fs::RenameFlags::NOREPLACE,
    )
    .map_err(|error| match error {
        rustix::io::Errno::EXIST | rustix::io::Errno::NOTEMPTY => {
            ToolError::new("output_exists", "Choose a new, unique output name.")
        }
        rustix::io::Errno::NOSYS | rustix::io::Errno::INVAL | rustix::io::Errno::OPNOTSUPP => {
            publication_unavailable()
        }
        _ => stage_error(),
    })
}

#[cfg(not(target_os = "linux"))]
pub(crate) fn publish_bundle(_: &Path, _: &Path) -> Result<(), ToolError> {
    Err(publication_unavailable())
}

fn publication_unavailable() -> ToolError {
    ToolError::new(
        "layout_publication_unavailable",
        "Bundle publication requires a filesystem with atomic no-replace directory rename.",
    )
}

async fn read_report(mut child: tokio::process::Child) -> Result<Value, ToolError> {
    let unavailable = || worker_error("qgis_worker_unavailable");
    let mut output = Vec::new();
    let mut diagnostics = Vec::new();
    const REPORT_LIMIT: usize = 32 * 1024;
    let mut stdout = child
        .stdout
        .take()
        .ok_or_else(unavailable)?
        .take((REPORT_LIMIT + 1) as u64);
    let mut stderr = child.stderr.take().ok_or_else(unavailable)?.take(4097);
    tokio::try_join!(
        stdout.read_to_end(&mut output),
        stderr.read_to_end(&mut diagnostics)
    )
    .map_err(|_| unavailable())?;
    if output.len() > REPORT_LIMIT || diagnostics.len() > 4096 {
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
        if let Some(detail) = report["detail"].as_str() {
            return Err(error.with_hint(detail.to_owned()));
        }
        if let Some(status) = report["qgis_exit_status"].as_i64() {
            return Err(error.with_hint(format!(
                "PyQGIS worker exited with status {status}. Stderr contents were redacted."
            )));
        }
        return Err(error);
    }
    Ok(report)
}

pub(crate) fn stage_error() -> ToolError {
    ToolError::new(
        "internal_error",
        "Could not stage or publish the layout bundle.",
    )
}

fn worker_error(code: &str) -> ToolError {
    let (code, message) = match code {
        "invalid_input" => (
            "invalid_input",
            "Select existing pages and valid comparison options.",
        ),
        "invalid_adjustment" => (
            "invalid_input",
            "Supply a valid box, plain label text or style supported by the target element.",
        ),
        "stale_layout_revision" => (
            "stale_layout_revision",
            "List the elements again and use the SHA-256 of the current template.",
        ),
        "ambiguous_layout_elements" => (
            "ambiguous_layout_elements",
            "Use unique element IDs and UUIDs. IDs must fit within 128 bytes.",
        ),
        "layout_element_not_found" => (
            "layout_element_not_found",
            "Select an element ID returned by gis_list_elements.",
        ),
        "layout_element_not_editable" => (
            "layout_element_not_editable",
            "Select an unlocked element that supports the requested geometry.",
        ),
        "layout_element_out_of_bounds" => (
            "layout_element_out_of_bounds",
            "Keep the rotated element rectangle within its current page.",
        ),
        "qgis_adjustment_failed" => (
            "qgis_adjustment_failed",
            "QGIS could not load or edit the standalone layout.",
        ),
        "cannot_open_pdf" => (
            "cannot_open_pdf",
            "Use valid, unencrypted PDFs with readable page contents.",
        ),
        "qpt_xml_syntax" => ("qpt_xml_syntax", "The QPT is not well-formed XML."),
        "unsupported_qpt" => (
            "unsupported_qpt",
            "Provide a standalone QPT using native template items and embedded PNG pictures.",
        ),
        "qgis_render_failed" => (
            "qgis_render_failed",
            "QGIS could not reload or render the layout.",
        ),

        "invalid_layout_template" => (
            "invalid_layout_template",
            "Supply a complete, valid layout-template/1 JSON file.",
        ),
        "layout_limit_exceeded" => (
            "layout_limit_exceeded",
            "Reduce the number or size of pages, items, assets or styles.",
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
