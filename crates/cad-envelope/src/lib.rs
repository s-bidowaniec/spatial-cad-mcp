#![forbid(unsafe_code)]
//! Shared AI-to-AI response envelopes, deterministic pagination, and value
//! truncation for the Rust servers in `spatial-cad-mcp`.
//!
//! Mirrors `shared/mcp_cad_core/{responses,pagination}.py` so Python and Rust
//! MCP servers speak the exact same contract.

use cad_sandbox::{SandboxError, WorkspaceSandbox};
use rmcp::handler::server::tool::IntoCallToolResult;
use rmcp::model::{CallToolResponse, CallToolResult};
use serde::Serialize;
use serde_json::{Map, Value, json};
use std::path::{Path, PathBuf};
use std::time::Instant;

/// Default page size when the caller omits `limit`.
pub const DEFAULT_LIMIT: usize = 50;

/// Hard page cap across all tools (never silently return more).
pub const MAX_LIMIT: usize = 200;

/// Default string truncation budget for noisy values.
pub const MAX_VALUE_CHARS: usize = 300;

/// Machine-readable tool failure mapped onto the standard error envelope.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ToolError {
    pub code: &'static str,
    pub message: String,
    pub retryable: bool,
    pub hints: Vec<String>,
}

impl ToolError {
    pub fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
            retryable: false,
            hints: Vec::new(),
        }
    }

    pub fn with_hint(mut self, hint: impl Into<String>) -> Self {
        self.hints.push(hint.into());
        self
    }

    pub fn from_sandbox(err: SandboxError) -> Self {
        Self::new(err.code, err.message)
    }
}

/// Resolve an existing file inside the workspace sandbox, returning
/// `file_not_found` or `invalid_input` when appropriate.
pub fn resolve_input_file(
    sandbox: &WorkspaceSandbox,
    raw_path: &str,
) -> Result<PathBuf, ToolError> {
    if raw_path.trim().is_empty() {
        return Err(ToolError::new(
            "invalid_input",
            "File path must be a non-empty path relative to MCP_CAD_WORKSPACE_ROOT.",
        ));
    }
    let resolved = sandbox.resolve(raw_path).map_err(ToolError::from_sandbox)?;
    if !resolved.exists() {
        return Err(ToolError::new(
            "file_not_found",
            format!("File does not exist inside the workspace: {raw_path}"),
        ));
    }
    if !resolved.is_file() {
        return Err(ToolError::new(
            "invalid_input",
            format!("Expected a regular file, got a directory or special path: {raw_path}"),
        ));
    }
    Ok(resolved)
}

/// Stage a new output inside the workspace and publish it only after the writer succeeds.
/// The hard link publishes atomically and refuses an existing name even on concurrent calls.
pub fn publish_output<T>(
    sandbox: &WorkspaceSandbox,
    output_name: &str,
    write: impl FnOnce(&Path) -> Result<T, ToolError>,
) -> Result<T, ToolError> {
    publish_outputs(sandbox, &[output_name], |paths| write(&paths[0]))
}

/// Stage related outputs before publishing any of them. Refuse existing outputs and
/// roll back this call's links if a concurrent publisher claims one of the names.
pub fn publish_outputs<T>(
    sandbox: &WorkspaceSandbox,
    output_names: &[&str],
    write: impl FnOnce(&[PathBuf]) -> Result<T, ToolError>,
) -> Result<T, ToolError> {
    let outputs = output_names
        .iter()
        .map(|name| {
            sandbox
                .resolve_output(name)
                .map_err(ToolError::from_sandbox)
        })
        .collect::<Result<Vec<_>, _>>()?;
    if outputs.is_empty() {
        return write(&[]);
    }
    let unique = outputs.iter().collect::<std::collections::HashSet<_>>();
    if unique.len() != outputs.len() {
        return Err(ToolError::new(
            "invalid_input",
            "Output names must be distinct.",
        ));
    }
    let parent = outputs[0]
        .parent()
        .ok_or_else(|| ToolError::new("internal_error", "No parent directory for the output."))?;
    let staging = tempfile::tempdir_in(parent).map_err(|error| {
        ToolError::new("internal_error", format!("Cannot stage output: {error}"))
    })?;
    let staged = output_names
        .iter()
        .map(|name| staging.path().join(name))
        .collect::<Vec<_>>();
    let result = write(&staged)?;
    for (index, (staged_file, output)) in staged.iter().zip(&outputs).enumerate() {
        if let Err(error) = std::fs::hard_link(staged_file, output) {
            for published in &outputs[..index] {
                if let Err(rollback) = std::fs::remove_file(published) {
                    return Err(ToolError::new(
                        "internal_error",
                        format!(
                            "Cannot publish outputs ({error}) or remove a partially published file ({rollback})."
                        ),
                    ));
                }
            }
            return Err(if error.kind() == std::io::ErrorKind::AlreadyExists {
                ToolError::new("output_exists", "Choose a new, unique output name.")
            } else {
                ToolError::new("internal_error", format!("Cannot publish output: {error}"))
            });
        }
    }
    Ok(result)
}

/// One deterministic page of results plus metadata.
#[derive(Debug, Clone)]
pub struct Page<T> {
    pub items: Vec<T>,
    pub total: usize,
    pub limit: usize,
    pub offset: usize,
    pub limit_clamped_to: Option<usize>,
}

impl<T> Page<T> {
    pub fn has_more(&self) -> bool {
        self.offset + self.items.len() < self.total
    }

    pub fn next_offset(&self) -> Option<usize> {
        if self.has_more() {
            Some(self.offset + self.limit)
        } else {
            None
        }
    }

    pub fn meta_value(&self) -> Value {
        let mut p = Map::new();
        p.insert("total".to_string(), json!(self.total));
        p.insert("limit".to_string(), json!(self.limit));
        p.insert("offset".to_string(), json!(self.offset));
        p.insert("returned".to_string(), json!(self.items.len()));
        p.insert("has_more".to_string(), json!(self.has_more()));
        p.insert("next_offset".to_string(), json!(self.next_offset()));
        if let Some(clamped) = self.limit_clamped_to {
            p.insert("limit_clamped_to".to_string(), json!(clamped));
        }
        Value::Object(p)
    }
}

/// Deterministically slice `items` with `limit`/`offset` validation and hard
/// cap enforcement (`MAX_LIMIT = 200`).
pub fn paginate<T: Clone>(
    items: &[T],
    limit: Option<i64>,
    offset: Option<i64>,
) -> Result<Page<T>, ToolError> {
    paginate_with(items.len(), limit, offset, |range| items[range].to_vec())
}

/// Materialize only the requested window of a paginated calculation.
pub fn paginate_with<T>(
    total: usize,
    limit: Option<i64>,
    offset: Option<i64>,
    window: impl FnOnce(std::ops::Range<usize>) -> Vec<T>,
) -> Result<Page<T>, ToolError> {
    let raw_limit = limit.unwrap_or(DEFAULT_LIMIT as i64);
    let raw_offset = offset.unwrap_or(0);
    if raw_limit < 1 {
        return Err(ToolError::new("invalid_input", "limit must be >= 1"));
    }
    if raw_offset < 0 {
        return Err(ToolError::new("invalid_input", "offset must be >= 0"));
    }
    let req_limit = raw_limit as usize;
    let effective_limit = req_limit.min(MAX_LIMIT);
    let clamped_to = (effective_limit < req_limit).then_some(MAX_LIMIT);
    let off = raw_offset as usize;
    let start = off.min(total);
    let end = start.saturating_add(effective_limit).min(total);
    Ok(Page {
        items: window(start..end),
        total,
        limit: effective_limit,
        offset: off,
        limit_clamped_to: clamped_to,
    })
}

/// Truncate a string to at most `max_chars` Unicode scalar values, appending
/// an explicit marker when clipped.
pub fn truncate_value(text: &str, max_chars: usize) -> (String, bool) {
    let count = text.chars().count();
    if count <= max_chars {
        return (text.to_string(), false);
    }
    let prefix: String = text.chars().take(max_chars).collect();
    (format!("{prefix}... (+{} chars)", count - max_chars), true)
}

/// A serialized response envelope returned by an MCP tool.
///
/// Dereferences to the JSON text. When converted into an MCP tool result it
/// is sent as `structuredContent` (plus the same JSON as text content) and
/// failure envelopes (`"ok": false`) set `isError = true`, so agents never
/// mistake a failed call for a success.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Envelope(String);

impl Envelope {
    /// Wrap already serialized envelope JSON.
    pub fn new(json: String) -> Self {
        Self(json)
    }

    /// Whether the envelope reports success (`"ok": true`).
    pub fn is_ok(&self) -> bool {
        serde_json::from_str::<Value>(&self.0)
            .ok()
            .and_then(|v| v.get("ok").and_then(Value::as_bool))
            .unwrap_or(false)
    }

    /// Replace `meta.tool` with the name the caller actually requested
    /// (used by deprecated aliases so hosts see the name they invoked).
    #[must_use]
    pub fn with_tool(self, tool: &str) -> Self {
        match serde_json::from_str::<Value>(&self.0) {
            Ok(mut value) => {
                if let Some(meta) = value.get_mut("meta").and_then(Value::as_object_mut) {
                    meta.insert("tool".to_string(), json!(tool));
                }
                Self(value.to_string())
            }
            Err(_) => self,
        }
    }

    /// Convert into an MCP tool result (`structuredContent`, `isError` on failure).
    pub fn into_result(self) -> CallToolResult {
        match serde_json::from_str::<Value>(&self.0) {
            Ok(value) if value.get("ok").and_then(Value::as_bool) == Some(true) => {
                CallToolResult::structured(value)
            }
            Ok(value) => CallToolResult::structured_error(value),
            Err(_) => CallToolResult::structured_error(json!({
                "ok": false,
                "error": {
                    "code": "internal_error",
                    "message": "Tool produced a response that is not valid JSON.",
                    "retryable": false,
                },
            })),
        }
    }
}

impl std::ops::Deref for Envelope {
    type Target = str;

    fn deref(&self) -> &str {
        &self.0
    }
}

impl IntoCallToolResult for Envelope {
    fn into_call_tool_result(self) -> Result<CallToolResponse, rmcp::ErrorData> {
        Ok(self.into_result().into())
    }
}

/// Build a standard success JSON envelope.
pub fn ok_json<T: Serialize>(
    tool: &str,
    data: &T,
    extra_meta: Option<Map<String, Value>>,
    started: Instant,
) -> String {
    let mut meta = extra_meta.unwrap_or_default();
    meta.insert("tool".to_string(), json!(tool));
    meta.insert(
        "duration_ms".to_string(),
        json!((started.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0),
    );
    json!({
        "ok": true,
        "data": data,
        "meta": meta,
    })
    .to_string()
}

/// Build a standard failure JSON envelope.
pub fn err_json(tool: &str, err: &ToolError, started: Instant) -> String {
    let mut err_obj = Map::new();
    err_obj.insert("code".to_string(), json!(err.code));
    err_obj.insert("message".to_string(), json!(err.message));
    err_obj.insert("retryable".to_string(), json!(err.retryable));
    if !err.hints.is_empty() {
        err_obj.insert("hints".to_string(), json!(err.hints));
    }
    let duration_ms = (started.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0;
    json!({
        "ok": false,
        "error": err_obj,
        "meta": {
            "tool": tool,
            "duration_ms": duration_ms,
        }
    })
    .to_string()
}

/// Run a tool body and always serialize its outcome into the standard envelope.
pub fn run_envelope<T: Serialize, F>(tool: &str, f: F) -> Envelope
where
    F: FnOnce() -> Result<(T, Option<Map<String, Value>>), ToolError>,
{
    let started = Instant::now();
    match f() {
        Ok((data, meta)) => Envelope(ok_json(tool, &data, meta, started)),
        Err(err) => Envelope(err_json(tool, &err, started)),
    }
}

/// Run a blocking file conversion while leaving the stdio runtime free to serve other calls.
pub async fn run_blocking_envelope<T, F>(tool: &'static str, f: F) -> Envelope
where
    T: Serialize,
    F: FnOnce() -> Result<(T, Option<Map<String, Value>>), ToolError> + Send + 'static,
{
    let started = Instant::now();
    tokio::task::spawn_blocking(move || run_envelope(tool, f))
        .await
        .unwrap_or_else(|_| {
            let error = ToolError::new("internal_error", "The file conversion task did not finish.");
            Envelope(err_json(tool, &error, started))
        })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn failure_envelope_sets_is_error_and_structured_content() {
        let env = run_envelope::<Value, _>("t", || Err(ToolError::new("invalid_input", "bad")));
        assert!(!env.is_ok());
        let result = env.into_result();
        assert_eq!(result.is_error, Some(true));
        let structured = result.structured_content.expect("structuredContent");
        assert_eq!(structured["ok"], false);
        assert_eq!(structured["error"]["code"], "invalid_input");
    }

    #[test]
    fn success_envelope_carries_structured_content_without_is_error() {
        let env = run_envelope("t", || Ok((json!({"n": 1}), None)));
        assert!(env.is_ok());
        let result = env.into_result();
        assert_ne!(result.is_error, Some(true));
        assert_eq!(
            result.structured_content.expect("structuredContent")["data"]["n"],
            1
        );
    }

    #[test]
    fn paginate_clamps_above_max_limit() {
        let items: Vec<usize> = (0..250).collect();
        let page = paginate(&items, Some(500), Some(0)).unwrap();
        assert_eq!(page.items.len(), MAX_LIMIT);
        assert_eq!(page.limit_clamped_to, Some(MAX_LIMIT));
        assert!(page.has_more());
        assert_eq!(page.next_offset(), Some(MAX_LIMIT));
    }

    #[test]
    fn paginate_rejects_negative_offset_and_zero_limit() {
        assert_eq!(
            paginate::<i32>(&[], Some(0), Some(0)).unwrap_err().code,
            "invalid_input"
        );
        assert_eq!(
            paginate::<i32>(&[], Some(10), Some(-1)).unwrap_err().code,
            "invalid_input"
        );
    }

    #[test]
    fn truncate_value_is_utf8_safe() {
        let (out, truncated) = truncate_value("zażółć gęślą jaźń", 6);
        assert!(truncated);
        assert!(out.starts_with("zażółć... (+11 chars)"));
    }

    #[test]
    fn rolls_back_batch_if_a_destination_is_claimed_during_staging() {
        let directory = tempfile::tempdir().unwrap();
        let sandbox = WorkspaceSandbox::from_root(directory.path()).unwrap();
        let first = directory.path().join("outputs/first.dxf");
        let second = directory.path().join("outputs/second.csv");

        let result = publish_outputs(&sandbox, &["first.dxf", "second.csv"], |staged| {
            std::fs::write(&staged[0], b"dxf").unwrap();
            std::fs::write(&staged[1], b"csv").unwrap();
            std::fs::write(&second, b"other publisher").unwrap();
            Ok(())
        });

        assert_eq!(result.unwrap_err().code, "output_exists");
        assert!(!first.exists());
        assert_eq!(std::fs::read(second).unwrap(), b"other publisher");
    }
}
