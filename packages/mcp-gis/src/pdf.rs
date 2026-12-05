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
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};
use tokio::{io::AsyncReadExt, process::Command, sync::Semaphore, time::timeout};

const TOOL: &str = "gis_inspect_template";
pub const EXTRACT_TOOL: &str = "gis_pdf_extract";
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

#[derive(Debug, Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct ExtractParams {
    /// PDF path relative to MCP_CAD_WORKSPACE_ROOT.
    pub pdf_path: String,
    /// One-based PDF page number. Defaults to 1.
    pub page: Option<u32>,
    /// Maximum records in this response. Defaults to 50 and is capped at 200.
    pub limit: Option<i64>,
    /// Zero-based record offset within the selected PDF page. Defaults to 0.
    pub offset: Option<i64>,
    /// Optional isotropic scale from two distinct page points and their known separation.
    pub scale: Option<ScaleReference>,
}

#[derive(Debug, Deserialize, Serialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct ScaleReference {
    /// Two [x, y] points in page millimetres, measured from the displayed top-left corner.
    pub page_points_mm: [[f64; 2]; 2],
    /// Positive real-world distance between the points, in metres.
    pub real_distance_m: f64,
}

impl ScaleReference {
    fn calibrated(&self) -> Result<Value, ToolError> {
        let [[x1, y1], [x2, y2]] = self.page_points_mm;
        let page_distance = (x2 - x1).hypot(y2 - y1);
        let meters_per_mm = self.real_distance_m / page_distance;
        let denominator = 1000. * meters_per_mm;
        if !page_distance.is_finite()
            || !self.real_distance_m.is_finite()
            || !denominator.is_finite()
            || denominator <= 0.
        {
            return Err(ToolError::new(
                "invalid_input",
                "Supply two distinct finite page points and a positive real-world distance.",
            ));
        }
        Ok(json!({
            "reference": self,
            "page_distance_mm": page_distance,
            "meters_per_mm": meters_per_mm,
            "denominator": denominator,
        }))
    }
}

#[derive(Deserialize)]
struct DrawingReport {
    drawing: serde_json::Map<String, Value>,
    item_count: usize,
}

pub async fn extract_pdf(sandbox: &WorkspaceSandbox, params: ExtractParams) -> Envelope {
    let started = Instant::now();
    match extract(sandbox, params).await {
        Ok((data, pagination)) => Envelope::new(ok_json(
            EXTRACT_TOOL,
            &data,
            Some(serde_json::Map::from_iter([(
                "pagination".into(),
                pagination,
            )])),
            started,
        )),
        Err(error) => Envelope::new(err_json(EXTRACT_TOOL, &error, started)),
    }
}

async fn extract(
    sandbox: &WorkspaceSandbox,
    params: ExtractParams,
) -> Result<(Value, Value), ToolError> {
    let scale = params
        .scale
        .as_ref()
        .map(ScaleReference::calibrated)
        .transpose()?;
    let (report, pagination) = pdf_page(
        sandbox,
        InspectTemplateParams {
            pdf_path: params.pdf_path,
            page: params.page,
            limit: params.limit,
            offset: params.offset,
        },
        WorkerMode::Drawing,
        |report: &DrawingReport| report.item_count,
    )
    .await?;
    let mut drawing = report.drawing;
    drawing.insert("scale".into(), scale.unwrap_or(Value::Null));
    Ok((Value::Object(drawing), pagination.meta_value()))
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
    let (report, pagination) = pdf_page(sandbox, params, WorkerMode::Layout, |report: &Report| {
        report.item_count
    })
    .await?;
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

#[derive(Clone, Copy)]
enum WorkerMode {
    Layout,
    Drawing,
}

async fn pdf_page<T: DeserializeOwned>(
    sandbox: &WorkspaceSandbox,
    params: InspectTemplateParams,
    mode: WorkerMode,
    item_count: impl FnOnce(&T) -> usize,
) -> Result<(T, cad_envelope::Page<()>), ToolError> {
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
    let mut command = Command::new(executable);
    command
        .args(["-I", "-B", "-m", "mcp_gis_pdf", relative_path])
        .arg(page.to_string())
        .arg(request.limit.to_string())
        .arg(request.offset.to_string());
    if matches!(mode, WorkerMode::Drawing) {
        command.arg("--extract-drawing");
    }
    let child = command
        .stdin(Stdio::from(input))
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .map_err(|_| worker_error())?;
    let report = timeout(Duration::from_secs(20), read_report(child))
        .await
        .map_err(|_| limit_error())??;
    let pagination = paginate_with(item_count(&report), params.limit, params.offset, |range| {
        vec![(); range.len()]
    })?;
    Ok((report, pagination))
}

async fn read_report<T: DeserializeOwned>(
    mut child: tokio::process::Child,
) -> Result<T, ToolError> {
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
        return Err(ToolError::new(
            "pdf_limit_exceeded",
            "Retry with a smaller limit to reduce the PDF response size.",
        ));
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
