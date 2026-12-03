//! Sandboxed transport to the optional PDF layout worker.

use std::{
    env,
    fs::File,
    process::Stdio,
    time::{Duration, Instant},
};

use cad_envelope::{Envelope, ToolError, err_json, ok_json, paginate_with, resolve_input_file};
use cad_sandbox::WorkspaceSandbox;
use rmcp::schemars;
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::{io::AsyncReadExt, process::Command, sync::Semaphore, time::timeout};

const TOOL: &str = "gis_inspect_template";
const MAX_PDF_BYTES: u64 = 32 * 1024 * 1024;
const MAX_RESPONSE_BYTES: u64 = 2 * 1024 * 1024;
static PDF_WORKERS: Semaphore = Semaphore::const_new(2);

#[derive(Debug, Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct InspectTemplateParams {
    /// PDF path relative to MCP_CAD_WORKSPACE_ROOT.
    pdf_path: String,
    /// One-based PDF page number. Defaults to 1.
    page: Option<u32>,
    /// Maximum items in this response. Defaults to 50 and is capped at 200.
    limit: Option<i64>,
    /// Zero-based item offset within the selected PDF page. Defaults to 0.
    offset: Option<i64>,
}

#[derive(Deserialize)]
struct Report {
    layout: Value,
    page_count: usize,
    item_count: usize,
}

pub async fn inspect_template(
    sandbox: &WorkspaceSandbox,
    params: InspectTemplateParams,
) -> Envelope {
    let started = Instant::now();
    match inspect(sandbox, params).await {
        Ok((data, pagination)) => Envelope::new(ok_json(
            TOOL,
            &data,
            Some(serde_json::Map::from_iter([(
                "pagination".into(),
                pagination,
            )])),
            started,
        )),
        Err(error) => Envelope::new(err_json(TOOL, &error, started)),
    }
}

async fn inspect(
    sandbox: &WorkspaceSandbox,
    params: InspectTemplateParams,
) -> Result<(Value, Value), ToolError> {
    let page = params.page.unwrap_or(1);
    if page == 0 {
        return Err(ToolError::new("invalid_input", "page must be >= 1."));
    }
    let request = paginate_with::<()>(0, params.limit, params.offset, |_| Vec::new())?;
    let path = resolve_input_file(sandbox, &params.pdf_path)?;
    let relative_path = path
        .strip_prefix(sandbox.root())
        .ok()
        .and_then(std::path::Path::to_str)
        .filter(|path| {
            let bytes = path.as_bytes();
            !path.contains('\\')
                && !matches!(bytes, [drive, b':', ..] if drive.is_ascii_alphabetic())
        })
        .ok_or_else(|| {
            ToolError::new("invalid_input", "Use a workspace-relative UTF-8 PDF path.")
        })?;
    let file_error = || {
        ToolError::new(
            "cannot_open_pdf",
            "Provide a readable PDF in the workspace.",
        )
    };
    let input = File::open(&path).map_err(|_| file_error())?;
    if input.metadata().map_err(|_| file_error())?.len() > MAX_PDF_BYTES {
        return Err(limit_error());
    }
    let _slot = PDF_WORKERS.try_acquire().map_err(|_| {
        let mut error = ToolError::new("pdf_worker_busy", "Retry after a PDF inspection finishes.");
        error.retryable = true;
        error
    })?;
    let executable = env::var_os("MCP_CAD_PDF_PYTHON").unwrap_or_else(|| "python3".into());
    let command = Command::new(executable)
        .args(["-I", "-B", "-m", "mcp_gis_pdf", relative_path])
        .arg(page.to_string())
        .arg(request.limit.to_string())
        .arg(request.offset.to_string())
        .stdin(Stdio::from(input))
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .map_err(|_| worker_error())?;
    let report = timeout(Duration::from_secs(20), read_report(command))
        .await
        .map_err(|_| limit_error())??;
    let pagination = paginate_with(report.item_count, params.limit, params.offset, |range| {
        vec![(); range.len()]
    })?;
    Ok((
        json!({
            "layout": report.layout,
            "page_count": report.page_count,
            "item_count": report.item_count,
            "next_offset": pagination.next_offset(),
        }),
        pagination.meta_value(),
    ))
}

async fn read_report(mut child: tokio::process::Child) -> Result<Report, ToolError> {
    let mut output = Vec::new();
    child
        .stdout
        .take()
        .ok_or_else(worker_error)?
        .take(MAX_RESPONSE_BYTES + 1)
        .read_to_end(&mut output)
        .await
        .map_err(|_| worker_error())?;
    if output.len() as u64 > MAX_RESPONSE_BYTES {
        return Err(limit_error());
    }
    match child.wait().await.map_err(|_| worker_error())?.code() {
        Some(0) => serde_json::from_slice(&output).map_err(|_| worker_error()),
        Some(2) => Err(ToolError::new(
            "cannot_open_pdf",
            "Use a valid, unencrypted PDF with readable page contents.",
        )),
        Some(3) => Err(limit_error()),
        Some(4) => Err(ToolError::new(
            "invalid_input",
            "Select an existing PDF page.",
        )),
        _ => Err(worker_error()),
    }
}

fn worker_error() -> ToolError {
    ToolError::new(
        "pdf_worker_unavailable",
        "Install mcp-gis-pdf and point MCP_CAD_PDF_PYTHON to its Python executable.",
    )
}

fn limit_error() -> ToolError {
    ToolError::new(
        "pdf_limit_exceeded",
        "Use a smaller PDF or split the source into smaller documents.",
    )
}
