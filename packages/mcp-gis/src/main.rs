#![forbid(unsafe_code)]
//! Entry point for the `mcp-gis` server: serve over stdio.
//!
//! Refuses to start without `MCP_CAD_WORKSPACE_ROOT` set to an existing directory.

mod dataset;
mod dxf;
mod layout_adjust;
mod layout_diff;
mod location;
mod pdf;
mod qpt;
mod server;

use anyhow::Result;
use cad_sandbox::WorkspaceSandbox;
use rmcp::ServiceExt;
use rmcp::transport::stdio;

#[tokio::main]
async fn main() -> Result<()> {
    let sandbox = WorkspaceSandbox::from_env().unwrap_or_else(|error| {
        eprintln!("mcp-gis: refusing to start: {error}");
        std::process::exit(2);
    });
    let service = server::GisServer::new(sandbox).serve(stdio()).await?;
    service.waiting().await?;
    Ok(())
}
