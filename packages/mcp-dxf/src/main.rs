#![forbid(unsafe_code)]
//! Entry point for the `mcp-dxf` server: serve over stdio.
//!
//! Refuses to start without `MCP_CAD_WORKSPACE_ROOT` set to an existing directory.

mod gpkg;
mod server;

use anyhow::Result;
use cad_sandbox::WorkspaceSandbox;
use mcp_dxf::{cad3d, parser};
use rmcp::ServiceExt;
use rmcp::transport::stdio;

#[tokio::main]
async fn main() -> Result<()> {
    let sandbox = WorkspaceSandbox::from_env().unwrap_or_else(|error| {
        eprintln!("mcp-dxf: refusing to start: {error}");
        std::process::exit(2);
    });
    let service = server::DxfServer::new(sandbox).serve(stdio()).await?;
    service.waiting().await?;
    Ok(())
}
