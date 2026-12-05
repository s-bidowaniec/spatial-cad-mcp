#![forbid(unsafe_code)]
//! Serve GIS tools over stdio or run PDF and LAS operations from the CLI.
//!
//! Refuses to start without `MCP_CAD_WORKSPACE_ROOT` set to an existing directory.

mod dataset;
mod dxf;
mod las;
mod layout_adjust;
mod layout_diff;
mod location;
mod pdf;
mod qpt;
mod server;

use std::{process::ExitCode, time::Instant};

use anyhow::Result;
use cad_envelope::{Envelope, ToolError, err_json};
use cad_sandbox::WorkspaceSandbox;
use clap::{Parser, Subcommand};
use las::{LasOperation, run_las};
use pdf::{EXTRACT_TOOL, ExtractParams, ScaleReference, extract_pdf};
use rmcp::ServiceExt;
use rmcp::transport::stdio;

#[derive(Parser)]
#[command(version, about)]
struct Cli {
    #[command(subcommand)]
    command: Option<Command>,
}

#[derive(Subcommand)]
enum Command {
    #[command(flatten)]
    Las(LasOperation),
    /// Extract drawing geometry and text from one PDF page as JSON.
    PdfExtract {
        /// PDF path relative to MCP_CAD_WORKSPACE_ROOT.
        pdf_path: String,
        /// One-based PDF page number.
        #[arg(long)]
        page: Option<u32>,
        /// Maximum records to return (default 50, cap 200).
        #[arg(long, allow_negative_numbers = true)]
        limit: Option<i64>,
        /// Zero-based record offset for pagination.
        #[arg(long, allow_negative_numbers = true)]
        offset: Option<i64>,
        /// Two page points in millimetres and their real-world separation in metres.
        #[arg(long, num_args = 5, value_names = ["X1", "Y1", "X2", "Y2", "DISTANCE_M"], allow_negative_numbers = true)]
        scale: Option<Vec<f64>>,
    },
}

#[tokio::main]
async fn main() -> Result<ExitCode> {
    if let Some(command) = Cli::parse().command {
        return Ok(run_cli(command).await);
    }
    let sandbox = WorkspaceSandbox::from_env().unwrap_or_else(|error| {
        eprintln!("mcp-gis: refusing to start: {error}");
        std::process::exit(2);
    });
    let service = server::GisServer::new(sandbox).serve(stdio()).await?;
    service.waiting().await?;
    Ok(ExitCode::SUCCESS)
}

async fn run_cli(command: Command) -> ExitCode {
    let started = Instant::now();
    let sandbox = WorkspaceSandbox::from_env();
    let failure = if sandbox.is_ok() { 1 } else { 2 };
    let result = match command {
        Command::PdfExtract {
            pdf_path,
            page,
            limit,
            offset,
            scale,
        } => match sandbox {
            Ok(sandbox) => {
                let scale = scale.map(|values| {
                    let [x1, y1, x2, y2, real_distance_m] = values
                        .try_into()
                        .expect("clap enforces exactly five values");
                    ScaleReference {
                        page_points_mm: [[x1, y1], [x2, y2]],
                        real_distance_m,
                    }
                });
                extract_pdf(
                    &sandbox,
                    ExtractParams {
                        pdf_path,
                        page,
                        limit,
                        offset,
                        scale,
                    },
                )
                .await
            }
            Err(error) => Envelope::new(err_json(
                EXTRACT_TOOL,
                &ToolError::from_sandbox(error),
                started,
            )),
        },
        Command::Las(operation) => match sandbox {
            Ok(sandbox) => run_las(&sandbox, operation).await,
            Err(error) => Envelope::new(err_json(
                operation.tool(),
                &ToolError::from_sandbox(error),
                started,
            )),
        },
    };
    println!("{}", &*result);
    if result.is_ok() {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(failure)
    }
}
