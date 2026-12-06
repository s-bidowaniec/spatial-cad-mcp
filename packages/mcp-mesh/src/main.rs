#![forbid(unsafe_code)]
//! Entry point for the `mcp-mesh` server: serve over stdio.
//!
//! Refuses to start without `MCP_CAD_WORKSPACE_ROOT` set to an existing directory.

mod cad3d;
mod constrained_tin;
mod daylight;
mod daylight_tool;
mod mesh;
mod profile;
mod profiles_surface;
mod profiles_surface_tool;
mod server;
mod solid;
mod solid_exchange;
mod surface_clip;
mod terrain;

use anyhow::Result;
use cad_sandbox::WorkspaceSandbox;
use rmcp::ServiceExt;
use rmcp::transport::stdio;

#[tokio::main]
async fn main() -> Result<()> {
    let sandbox = WorkspaceSandbox::from_env().unwrap_or_else(|error| {
        eprintln!("mcp-mesh: refusing to start: {error}");
        std::process::exit(2);
    });
    let service = server::MeshServer::new(sandbox).serve(stdio()).await?;
    service.waiting().await?;
    Ok(())
}
