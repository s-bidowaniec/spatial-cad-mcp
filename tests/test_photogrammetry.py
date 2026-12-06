"""Synthetic qualification for the photogrammetry CLI."""

import json
import os
import struct
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from cad_photogrammetry.cli import main


def invoke(root, *args, stdout=subprocess.PIPE):
    return subprocess.run(  # noqa: S603 - fixed CLI with synthetic arguments
        [sys.executable, "-m", "cad_photogrammetry", *args],
        env={**os.environ, "MCP_CAD_WORKSPACE_ROOT": str(root)},
        stdout=stdout,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def job(root, output="scan", **options):
    (root / "job.json").write_text(
        json.dumps({"schema_version": "photogrammetry-job/1", "output": output, **options}),
        encoding="utf-8",
    )


def test_probe_and_path_escape(tmp_path):
    job(tmp_path, images="image folder")
    args = ("run", "--config", "job.json", "--probe")
    result = invoke(tmp_path, *args)
    assert result.returncode == 0, result.stderr
    stages = json.loads(result.stdout)["data"]["commands"]
    assert [stage["stage"] for stage in stages] == ["features", "matching", "mapping"]
    assert stages[0]["argv"][-6:] == [
        "--SiftExtraction.use_gpu",
        "0",
        "--SiftExtraction.num_threads",
        "6",
        "--SiftExtraction.max_image_size",
        "3200",
    ]
    assert str(tmp_path / "image folder") in stages[0]["argv"]
    assert not (tmp_path / "outputs").exists()
    job(tmp_path, images="../outside")
    assert json.loads(invoke(tmp_path, *args).stdout)["error"]["code"] == "E_PATH_TRAVERSAL"


def test_group_pagination_and_exact_threshold(tmp_path):
    entries = [
        {"name": "d", "time": "2020-01-01T00:02:01"},
        {"name": "a", "time": "2020-01-01T00:00:00", "latitude": 0, "longitude": 179.99999},
        {"name": "b", "time": "2020-01-01T00:01:00", "latitude": 0, "longitude": -179.99999},
        {"name": "c", "time": "2020-01-01T00:01:01", "latitude": 0, "longitude": 0},
    ]
    (tmp_path / "meta.json").write_text(json.dumps(entries), encoding="utf-8")
    args = ("group", "--metadata", "meta.json", "--time-gap", "60")
    first = json.loads(invoke(tmp_path, *args, "--limit", "3").stdout)
    assert first["data"] == {
        "groups": [["a", "b"], ["c"]],
        "group_offset": 0,
        "group_count": 2,
        "photo_count": 4,
        "next_cursor": 3,
    }
    second = json.loads(invoke(tmp_path, *args, "--offset", "3").stdout)
    assert second["data"]["group_offset"] == 1
    assert second["data"]["groups"] == [["d"]]


@pytest.mark.parametrize(
    ("rows", "args", "error"),
    [
        (
            [
                {"name": "a", "time": "2020-01-01T00:00:00"},
                {"name": "b", "time": "2020-01-01T00:00:00Z"},
            ],
            (),
            "E_SCHEMA",
        ),
        ([{"name": "a", "time": "2020-01-01T00:00:00Z", "latitude": 91}], (), "E_SCHEMA"),
        ([], ("--time-gap", "0"), "E_PARAM"),
        ([], ("--gps-gap", "-1"), "E_PARAM"),
    ],
)
def test_group_rejects_invalid_metadata_and_thresholds(tmp_path, rows, args, error):
    (tmp_path / "meta.json").write_text(json.dumps(rows), encoding="utf-8")
    result = invoke(tmp_path, "group", "--metadata", "meta.json", *args)
    assert result.returncode == 2
    assert json.loads(result.stdout)["error"]["code"] == error


def make_model(path, name="photo.jpg"):
    path.mkdir(parents=True, exist_ok=True)
    (path / "cameras.bin").write_bytes(b"synthetic cameras")
    (path / "points3D.bin").write_bytes(b"synthetic points")
    (path / "images.bin").write_bytes(
        struct.pack("<QI7dI", 1, 1, *([0.0] * 7), 1) + name.encode() + b"\0" + struct.pack("<Q", 0)
    )


@pytest.fixture
def binaries(tmp_path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()
    shim = folder / "colmap"
    shim.write_text(
        "#!"
        + sys.executable
        + "\n"
        + """
import os
import pathlib
import struct
import sys
argv = sys.argv[1:]
stage = argv[0] if pathlib.Path(sys.argv[0]).name == "colmap" else pathlib.Path(sys.argv[0]).name
def arg(key):
    return pathlib.Path(argv[argv.index(key) + 1])
def model(path):
    path.mkdir(parents=True, exist_ok=True)
    for name in ("cameras.bin", "points3D.bin"):
        (path / name).write_bytes(b"synthetic")
    (path / "images.bin").write_bytes(
        struct.pack("<QI7dI", 1, 1, *([0.0] * 7), 1) + b"photo.jpg\\0" + bytes(8)
    )
if stage == os.getenv("PHOTOGRAMMETRY_TEST_FAIL"):
    print("synthetic failure")
    sys.exit(7)
if stage == "feature_extractor":
    if "PHOTOGRAMMETRY_TEST_CHECK_LOCALE" in os.environ:
        assert "LC_ALL" not in os.environ and os.environ["LC_NUMERIC"] == "C"
        assert arg("--image_path").joinpath("fóto.jpg").is_file()
    arg("--database_path").write_text("synthetic")
elif stage == "mapper":
    model(arg("--output_path") / "0")
elif stage == "model_aligner":
    assert arg("--ref_images_path").is_file()
    model(arg("--output_path"))
    arg("--transform_path").write_text("synthetic")
elif stage == "image_undistorter":
    model(arg("--output_path") / "sparse")
    arg("--output_path").joinpath("images").mkdir()
elif stage == "InterfaceCOLMAP":
    assert arg("--image-folder").is_dir()
    arg("-o").write_text("synthetic scene")
elif stage == "DensifyPointCloud":
    assert arg("-i").is_file()
    arg("-o").write_text("synthetic scene")
    arg("-o").with_suffix(".ply").write_text("synthetic points")
elif stage == "ReconstructMesh":
    assert arg("-i").is_file() and arg("-p").is_file()
    arg("-o").with_suffix(".ply").write_text("synthetic mesh")
elif stage == "TextureMesh":
    assert arg("-i").is_file() and arg("-m").is_file()
    arg("-o").write_text("synthetic OBJ")
    arg("-o").with_suffix(".mtl").write_text("synthetic material")
if defect := os.getenv("PHOTOGRAMMETRY_TEST_ARTIFACT"):
    kind, relative = defect.split(":", 1)
    artifact = pathlib.Path(relative)
    if artifact.exists():
        if kind == "empty":
            artifact.write_bytes(b"")
        elif kind == "symlink":
            target = artifact.with_name(artifact.name + ".target")
            artifact.rename(target)
            artifact.symlink_to(target.name)
        else:
            artifact.unlink()
print(stage)
""",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    for name in ("InterfaceCOLMAP", "DensifyPointCloud", "ReconstructMesh", "TextureMesh"):
        (folder / name).symlink_to(shim)
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ["PATH"])
    return folder


def test_three_phases_and_receipts(tmp_path, binaries):
    images = tmp_path / "photos with spaces;literal"
    images.mkdir()
    (images / "photo.jpg").write_bytes(b"synthetic photo")
    (tmp_path / "reference.txt").write_text("photo.jpg 0 0 0\n", encoding="utf-8")
    job(tmp_path, "sparse", images=images.name, threads=1)
    args = ("run", "--config", "job.json")
    assert invoke(tmp_path, *args).returncode == 0
    sparse = tmp_path / "outputs/sparse/result/sparse/0"
    before = (sparse / "images.bin").read_bytes()
    job(tmp_path, "align", input_model=str(sparse.relative_to(tmp_path)), reference="reference.txt")
    assert invoke(tmp_path, *args, "--phase", "align").returncode == 0
    assert (sparse / "images.bin").read_bytes() == before
    job(tmp_path, "dense", images=images.name, input_model="outputs/align/result/aligned")
    dense = invoke(tmp_path, *args, "--phase", "dense")
    assert dense.returncode == 0, dense.stdout
    bundle = tmp_path / "outputs/dense"
    assert (bundle / "result/dense/textured.obj").is_file()
    rows = [json.loads(line) for line in (bundle / "timings.jsonl").read_text().splitlines()]
    assert [r["stage"] for r in rows] == ["undistort", "interface", "densify", "mesh", "texture"]
    assert all(r["returncode"] == 0 and r["wall_s"] > 0 for r in rows)
    assert all((bundle / r["log"]).is_file() for r in rows)
    assert (images / "photo.jpg").read_bytes() == b"synthetic photo"
    assert json.loads(invoke(tmp_path, *args, "--phase", "dense").stdout)["error"]["code"] == (
        "E_OUTPUT_EXISTS"
    )


def test_failure_retains_logs_without_result(tmp_path, binaries, monkeypatch):
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/photo.jpg").touch()
    job(tmp_path, images="photos")
    monkeypatch.setenv("PHOTOGRAMMETRY_TEST_FAIL", "exhaustive_matcher")
    result = invoke(tmp_path, "run", "--config", "job.json")
    assert result.returncode == 5
    error = json.loads(result.stdout)["error"]
    assert error["context"]["exit_code"] == 7
    bundle = tmp_path / "outputs/scan"
    assert not (bundle / "result").exists()
    assert not (bundle / "logs/mapping.log").exists()
    assert (bundle / "logs/matching.log").read_text().strip() == "synthetic failure"
    assert json.loads((bundle / "timings.jsonl").read_text().splitlines()[-1])["returncode"] == 7


@pytest.mark.parametrize(
    ("phase", "artifact", "defect"),
    [
        ("sparse", "sparse/0/cameras.bin", "missing"),
        ("sparse", "sparse/0/images.bin", "empty"),
        ("sparse", "sparse/0", "symlink"),
        ("align", "aligned/images.bin", "missing"),
        ("align", "aligned/points3D.bin", "empty"),
        ("align", "aligned/cameras.bin", "symlink"),
        ("dense", "textured.obj", "missing"),
        ("dense", "textured.mtl", "empty"),
        ("dense", "textured.obj", "symlink"),
    ],
)
def test_output_qa_rejects_defective_artifacts(
    tmp_path, binaries, monkeypatch, phase, artifact, defect
):
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/photo.jpg").touch()
    (tmp_path / "reference.txt").write_text("photo.jpg 0 0 0\n", encoding="utf-8")
    make_model(tmp_path / "input")
    job(tmp_path, images="photos", input_model="input", reference="reference.txt")
    monkeypatch.setenv("PHOTOGRAMMETRY_TEST_ARTIFACT", f"{defect}:{artifact}")
    result = invoke(tmp_path, "run", "--config", "job.json", "--phase", phase)
    assert result.returncode == 4, result.stdout
    assert json.loads(result.stdout)["error"]["code"] == "E_QA_FAIL"
    bundle = tmp_path / "outputs/scan"
    assert not (bundle / "result").exists()
    assert not list(bundle.glob(".staging-*"))
    rows = (bundle / "timings.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == {"sparse": 3, "align": 1, "dense": 5}[phase]
    assert all(json.loads(row)["returncode"] == 0 for row in rows)


def test_outputs_file_is_a_config_error(tmp_path):
    (tmp_path / "outputs").write_text("keep", encoding="utf-8")
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/photo.jpg").touch()
    job(tmp_path, images="photos")
    for mode in ((), ("--probe",)):
        result = invoke(tmp_path, "run", "--config", "job.json", *mode)
        assert result.returncode == 2
        assert json.loads(result.stdout)["error"]["code"] == "E_CONFIG"
    assert (tmp_path / "outputs").read_text(encoding="utf-8") == "keep"


def test_empty_colmap_override_uses_default(tmp_path, binaries, monkeypatch):
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/photo.jpg").touch()
    job(tmp_path, images="photos")
    monkeypatch.setenv("MCP_CAD_PHOTOGRAMMETRY_COLMAP", "")
    assert invoke(tmp_path, "run", "--config", "job.json").returncode == 0


def test_subprocess_accepts_utf8_paths_with_decimal_locale(tmp_path, binaries, monkeypatch):
    photos = tmp_path / "fótos"
    photos.mkdir()
    (photos / "fóto.jpg").touch()
    job(tmp_path, images=photos.name)
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("PHOTOGRAMMETRY_TEST_CHECK_LOCALE", "1")
    result = invoke(tmp_path, "run", "--config", "job.json")
    assert result.returncode == 0, result.stdout


@pytest.mark.skipif(sys.platform != "linux", reason="GNU time is a Linux-only wrapper")
def test_non_gnu_time_is_skipped(tmp_path, binaries):
    timer = binaries / "time"
    timer.write_text("#!/bin/sh\necho 'BusyBox time'\nexit 1\n", encoding="utf-8")
    timer.chmod(0o755)
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/photo.jpg").touch()
    job(tmp_path, images="photos")
    result = invoke(tmp_path, "run", "--config", "job.json")
    assert result.returncode == 0, result.stdout


@pytest.mark.skipif(sys.platform != "linux", reason="Uses the Linux full character device")
def test_stdout_write_failure_reserves_exit_one(tmp_path):
    job(tmp_path, images="photos")
    with Path("/dev/full").open("wb") as stdout:
        result = invoke(tmp_path, "config", "show", "--config", "job.json", stdout=stdout)
    assert result.returncode == 1
    assert "Unable to write the photogrammetry JSON envelope." in result.stderr


def test_missing_dependency_and_indirect_paths(tmp_path, monkeypatch, capsys):
    photos = tmp_path / "photos"
    photos.mkdir()
    (photos / "photo.jpg").touch()
    job(tmp_path, images="photos")
    monkeypatch.setenv("MCP_CAD_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("MCP_CAD_PHOTOGRAMMETRY_COLMAP", str(tmp_path / "missing"))
    args = ["run", "--config", "job.json"]
    assert main(args) == 5
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "E_DEPENDENCY"
    assert not (tmp_path / "outputs").exists()
    (photos / "bad").symlink_to(tmp_path / "job.json")
    assert main(args) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "E_PATH_TRAVERSAL"


def test_dense_rejects_escaping_registered_image(tmp_path):
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/photo.jpg").touch()
    make_model(tmp_path / "aligned", "../outside.jpg")
    job(tmp_path, images="photos", input_model="aligned")
    result = invoke(tmp_path, "run", "--config", "job.json", "--phase", "dense")
    assert result.returncode == 2
    assert json.loads(result.stdout)["error"]["code"] == "E_PATH_TRAVERSAL"
    assert not (tmp_path / "outputs").exists()


def test_config_show_and_usage_validate_against_platform_envelope(tmp_path):
    schema = Path(__file__).resolve().parents[1] / "schemas/cli-envelope.v1.schema.json"
    validator = Draft202012Validator(json.loads(schema.read_text(encoding="utf-8")))
    job(tmp_path, images="photos", threads=3)
    shown = invoke(tmp_path, "config", "show", "--config", "job.json")
    assert shown.returncode == 0
    envelope = json.loads(shown.stdout)
    validator.validate(envelope)
    config = envelope["data"]["config"]
    assert config["threads"] == {"source": "config", "value": 3}
    assert config["max_image_size"] == {"source": "default", "value": 3200}
    assert config["output"]["value"] == "outputs/scan"

    invalid = invoke(tmp_path, "run")
    assert invalid.returncode == 2
    envelope = json.loads(invalid.stdout)
    validator.validate(envelope)
    assert envelope["error"]["code"] == "E_PARAM"

    job(tmp_path, images="photos", colmap="untrusted")
    invalid = invoke(tmp_path, "run", "--config", "job.json", "--probe")
    envelope = json.loads(invalid.stdout)
    validator.validate(envelope)
    assert invalid.returncode == 2
    assert envelope["error"]["code"] == "E_CONFIG"
    assert not (tmp_path / "outputs").exists()


def test_concurrent_runs_reserve_one_output(tmp_path, binaries):
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/photo.jpg").touch()
    job(tmp_path, images="photos")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda _: invoke(tmp_path, "run", "--config", "job.json"), range(2))
        )
    assert sorted(result.returncode for result in results) == [0, 2]
    refused = next(result for result in results if result.returncode == 2)
    assert json.loads(refused.stdout)["error"]["code"] == "E_OUTPUT_EXISTS"


def test_probe_refuses_symlinked_outputs(tmp_path):
    (tmp_path / "alternate").mkdir()
    (tmp_path / "outputs").symlink_to(tmp_path / "alternate", target_is_directory=True)
    job(tmp_path, images="photos")
    result = invoke(tmp_path, "run", "--config", "job.json", "--probe")
    assert result.returncode == 2
    assert json.loads(result.stdout)["error"]["code"] == "E_PATH_TRAVERSAL"
    assert not tuple((tmp_path / "alternate").iterdir())


@pytest.mark.parametrize("bad_path", ["../outside", "other/subdir", "other\\subdir"])
def test_output_requires_flat_name(tmp_path, bad_path):
    job(tmp_path, bad_path, images="photos")
    result = invoke(tmp_path, "run", "--config", "job.json", "--probe")
    assert result.returncode == 2
    assert json.loads(result.stdout)["error"]["code"] == "E_CONFIG"
