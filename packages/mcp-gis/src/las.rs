//! Transport to the sandboxed LAS/LAZ Python worker.

use std::{env, process::Stdio, time::Instant};

use cad_envelope::{Envelope, ToolError, err_json};
use cad_sandbox::WorkspaceSandbox;
use rmcp::schemars;
use serde::Deserialize;
use serde_json::Value;
use tokio::{io::AsyncReadExt, process::Command, sync::Semaphore};

const MAX_RESPONSE_BYTES: u64 = 2 * 1024 * 1024;
static LAS_WORKERS: Semaphore = Semaphore::const_new(2);

#[derive(Debug, Deserialize, schemars::JsonSchema, clap::Args)]
#[serde(deny_unknown_fields)]
pub struct LasInspectParams {
    /// LAS or LAZ path relative to MCP_CAD_WORKSPACE_ROOT.
    pub las_path: String,
}

#[derive(Debug, Deserialize, schemars::JsonSchema, clap::Args)]
#[serde(deny_unknown_fields)]
pub struct LasSummaryParams {
    /// LAS or LAZ path relative to MCP_CAD_WORKSPACE_ROOT.
    pub las_path: String,
    /// Maximum points per chunk (default 100,000, capped at 16 MiB of records).
    #[arg(long)]
    pub chunk_size: Option<u64>,
}

#[derive(Debug, Deserialize, schemars::JsonSchema, clap::Args)]
#[serde(deny_unknown_fields)]
pub struct LasRepairParams {
    /// Uncompressed legacy LAS path relative to MCP_CAD_WORKSPACE_ROOT.
    pub las_path: String,
    /// New plain .las filename under the workspace outputs directory.
    pub output_name: String,
    /// Maximum points per chunk (default 100,000, capped at 16 MiB of records).
    #[arg(long)]
    pub chunk_size: Option<u64>,
}

#[derive(clap::Subcommand)]
pub enum LasOperation {
    /// Inspect LAS or LAZ header and CRS metadata.
    #[command(name = "las-inspect")]
    Inspect(LasInspectParams),
    /// Summarize LAS or LAZ points in bounded chunks.
    #[command(name = "las-summary")]
    Summary(LasSummaryParams),
    /// Repair a saturated legacy LAS count into a new verified copy.
    #[command(name = "las-repair-header")]
    Repair(LasRepairParams),
}

impl LasOperation {
    pub fn tool(&self) -> &'static str {
        match self {
            Self::Inspect(_) => "gis_las_inspect",
            Self::Summary(_) => "gis_las_summary",
            Self::Repair(_) => "gis_las_repair_header",
        }
    }

    fn worker_args(&self) -> (&'static str, &str, Option<u64>, Option<&str>) {
        match self {
            Self::Inspect(p) => ("inspect", &p.las_path, None, None),
            Self::Summary(p) => ("summary", &p.las_path, p.chunk_size, None),
            Self::Repair(p) => (
                "repair_header",
                &p.las_path,
                p.chunk_size,
                Some(&p.output_name),
            ),
        }
    }
}

pub async fn run_las(sandbox: &WorkspaceSandbox, operation: LasOperation) -> Envelope {
    let started = Instant::now();
    let tool = operation.tool();
    let result = if matches!(operation, LasOperation::Repair(_)) {
        // Keep the worker slot until staging is cleaned up, even if the request is cancelled.
        let sandbox = sandbox.clone();
        tokio::spawn(async move { worker(&sandbox, &operation).await })
            .await
            .unwrap_or_else(|_| Err(worker_error()))
    } else {
        worker(sandbox, &operation).await
    };
    match result {
        Ok(response) => Envelope::new(response),
        Err(error) => Envelope::new(err_json(tool, &error, started)),
    }
}

async fn worker(sandbox: &WorkspaceSandbox, operation: &LasOperation) -> Result<String, ToolError> {
    let (subcommand, las_path, chunk_size, output_name) = operation.worker_args();
    cad_envelope::resolve_input_file(sandbox, las_path)?;
    if las_path.contains('\0') || output_name.is_some_and(|name| name.contains('\0')) {
        return Err(ToolError::new(
            "invalid_input",
            "File names cannot contain NUL.",
        ));
    }
    let _slot = LAS_WORKERS.try_acquire().map_err(|_| {
        let mut error = ToolError::new("las_worker_busy", "Retry after a LAS operation finishes.");
        error.retryable = true;
        error
    })?;
    let executable = env::var_os("MCP_CAD_LAS_PYTHON").unwrap_or_else(|| "python3".into());
    let mut command = Command::new(executable);
    command
        .args(["-I", "-B", "-m", "mcp_gis_las", subcommand])
        .arg(format!("--las-path={las_path}"))
        .env("MCP_CAD_WORKSPACE_ROOT", sandbox.root())
        .env("PROJ_NETWORK", "OFF")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .kill_on_drop(true);
    if let Some(size) = chunk_size {
        command.arg(format!("--chunk-size={size}"));
    }
    if let Some(name) = output_name {
        command.arg(format!("--output-name={name}"));
    }
    let mut child = command.spawn().map_err(|_| worker_error())?;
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
            "las_limit_exceeded",
            "The LAS metadata exceeds the maximum response size.",
        ));
    }
    let status = child.wait().await.map_err(|_| worker_error())?;
    let body = String::from_utf8(output).map_err(|_| worker_error())?;
    let parsed: Value = serde_json::from_str(&body).map_err(|_| worker_error())?;
    if parsed["ok"].as_bool() != Some(status.success())
        || parsed["meta"]["tool"] != operation.tool()
    {
        return Err(worker_error());
    }
    Ok(body.trim_end().to_owned())
}

fn worker_error() -> ToolError {
    ToolError::new(
        "las_worker_unavailable",
        "Install mcp-gis-las and set MCP_CAD_LAS_PYTHON to its Python executable; check stderr if already installed.",
    )
}
