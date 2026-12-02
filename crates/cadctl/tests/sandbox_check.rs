//! `cadctl sandbox-check` must exit non-zero exactly when it prints `"ok": false`.

use std::process::Command;

fn run(root: &std::path::Path, path: &str) -> (Option<i32>, String) {
    let out = Command::new(env!("CARGO_BIN_EXE_cadctl"))
        .args(["sandbox-check", "--root"])
        .arg(root)
        .arg(path)
        .output()
        .expect("run cadctl");
    (
        out.status.code(),
        String::from_utf8_lossy(&out.stdout).into_owned(),
    )
}

#[test]
fn accepted_path_exits_zero() {
    let dir = std::env::temp_dir().join(format!("cadctl-ok-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let (code, stdout) = run(&dir, "model.ifc");
    assert_eq!(code, Some(0), "{stdout}");
    assert!(stdout.contains("\"ok\":true"));
    let _ = std::fs::remove_dir_all(dir);
}

#[test]
fn refused_path_exits_four() {
    let dir = std::env::temp_dir().join(format!("cadctl-refused-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let (code, stdout) = run(&dir, "../outside.ifc");
    assert_eq!(code, Some(4), "{stdout}");
    assert!(stdout.contains("\"ok\":false"));
    let _ = std::fs::remove_dir_all(dir);
}

#[test]
fn missing_workspace_root_exits_two() {
    let root = std::env::temp_dir().join(format!("cadctl-missing-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&root);
    let (code, stdout) = run(&root, "model.ifc");
    assert_eq!(code, Some(2), "{stdout}");
    assert!(stdout.contains("workspace_root_missing"));
}

#[test]
fn unconfigured_workspace_exits_two() {
    let out = Command::new(env!("CARGO_BIN_EXE_cadctl"))
        .args(["sandbox-check", "model.ifc"])
        .env_remove("MCP_CAD_WORKSPACE_ROOT")
        .output()
        .expect("run cadctl");
    assert_eq!(out.status.code(), Some(2));
    let stdout = String::from_utf8_lossy(&out.stdout);
    assert!(stdout.contains("workspace_not_configured"), "{stdout}");
}
