# SPDX-License-Identifier: GPL-3.0-or-later
"""Plan and run the external CPU reconstruction stages."""

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from cad_photogrammetry.config import Job, validate_model_files, validate_output_file
from cad_photogrammetry.errors import CliError
from cad_photogrammetry.model import validate_image_names

_OPENMVS = ("InterfaceCOLMAP", "DensifyPointCloud", "ReconstructMesh", "TextureMesh")
_RESOURCE_FORMAT = '{"peak_rss_kib": %M, "user_s": %U, "system_s": %S}'
_DENSE_MIN_RESOLUTION = 640


@dataclass(frozen=True)
class Stage:
    """One external command with an explicit working directory."""

    name: str
    argv: list[str]
    cwd: str = "."

    def preview(self, result: Path) -> dict[str, Any]:
        """Describe equivalent commands in the eventual result directory."""
        return {"stage": self.name, "argv": self.argv, "cwd": str(result / self.cwd)}


def _sparse(job: Job, colmap: str) -> list[Stage]:
    database = ["--database_path", "database.db"]
    images = ["--image_path", str(job.images)]
    threads = str(job.threads)
    return [
        Stage(
            "features",
            [
                colmap,
                "feature_extractor",
                *database,
                *images,
                "--ImageReader.single_camera",
                "1",
                "--ImageReader.camera_model",
                "OPENCV",
                "--SiftExtraction.use_gpu",
                "0",
                "--SiftExtraction.num_threads",
                threads,
                "--SiftExtraction.max_image_size",
                str(job.max_image_size),
            ],
        ),
        Stage(
            "matching",
            [
                colmap,
                "exhaustive_matcher",
                *database,
                "--SiftMatching.use_gpu",
                "0",
                "--SiftMatching.num_threads",
                threads,
            ],
        ),
        Stage(
            "mapping",
            [
                colmap,
                "mapper",
                *database,
                *images,
                "--output_path",
                "sparse",
                "--Mapper.num_threads",
                threads,
            ],
        ),
    ]


def _align(job: Job, colmap: str) -> list[Stage]:
    return [
        Stage(
            "align",
            [
                colmap,
                "model_aligner",
                "--input_path",
                str(job.input_model),
                "--output_path",
                "aligned",
                "--ref_images_path",
                str(job.reference),
                "--ref_is_gps",
                "0",
                "--alignment_type",
                "custom",
                "--alignment_max_error",
                "3",
                "--transform_path",
                "alignment_transform.txt",
            ],
        ),
    ]


def _dense(job: Job, colmap: str, openmvs: list[str]) -> list[Stage]:
    interface, densify, mesh, texture = openmvs
    common = ["-w", ".", "--max-threads", str(job.threads)]
    return [
        Stage(
            "undistort",
            [
                colmap,
                "image_undistorter",
                "--image_path",
                str(job.images),
                "--input_path",
                str(job.input_model),
                "--output_path",
                "dense",
                "--output_type",
                "COLMAP",
                "--max_image_size",
                str(job.max_image_size),
            ],
        ),
        Stage(
            "interface",
            [
                interface,
                "-i",
                ".",
                "--image-folder",
                "images/",
                "-o",
                "scene.mvs",
                *common,
            ],
            "dense",
        ),
        Stage(
            "densify",
            [
                densify,
                "-i",
                "scene.mvs",
                "-o",
                "scene_dense.mvs",
                "--resolution-level",
                str(job.dense_resolution_level),
                "--max-resolution",
                str(job.dense_max_resolution),
                "--min-resolution",
                str(min(_DENSE_MIN_RESOLUTION, job.dense_max_resolution)),
                *common,
            ],
            "dense",
        ),
        Stage(
            "mesh",
            [
                mesh,
                "-i",
                "scene_dense.mvs",
                "-p",
                "scene_dense.ply",
                "-o",
                "mesh.mvs",
                *common,
            ],
            "dense",
        ),
        Stage(
            "texture",
            [
                texture,
                "-i",
                "scene_dense.mvs",
                "-m",
                "mesh.ply",
                "-o",
                "textured.obj",
                "--export-type",
                "obj",
                *common,
            ],
            "dense",
        ),
    ]


def _program(candidate: str, *, probe: bool) -> str:
    location = shutil.which(candidate)
    if location:
        return str(Path(location).absolute())
    if probe:
        return candidate
    raise CliError("E_DEPENDENCY", f"Install or configure the executable {Path(candidate).name}.")


def _plan(job: Job, phase: str, *, probe: bool) -> list[Stage]:
    colmap = _program(os.environ.get("MCP_CAD_PHOTOGRAMMETRY_COLMAP") or "colmap", probe=probe)
    if phase == "sparse":
        return _sparse(job, colmap)
    if phase == "align":
        return _align(job, colmap)
    folder = Path(os.environ.get("MCP_CAD_PHOTOGRAMMETRY_OPENMVS_BIN", ""))
    openmvs = [_program(str(folder / name), probe=probe) for name in _OPENMVS]
    return _dense(job, colmap, openmvs)


def _gnu_time() -> str | None:
    if sys.platform != "linux" or not (candidate := shutil.which("time")):
        return None
    candidate = str(Path(candidate).absolute())
    try:
        version = subprocess.run(  # noqa: S603 - optional program on the operator's PATH
            [candidate, "--version"],
            env={**os.environ, "LC_ALL": "C"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if version.returncode == 0 and version.stdout.startswith((b"time (GNU Time)", b"GNU time ")):
        return candidate
    return None


def _resource_command(
    argv: list[str], threads: int, resource_file: Path, gnu_time: str | None
) -> list[str]:
    actual = argv
    if hasattr(os, "sched_getaffinity") and (taskset := shutil.which("taskset")):
        cpus = sorted(os.sched_getaffinity(0))[-threads:]
        actual = [taskset, "-c", ",".join(map(str, cpus)), *actual]
    if gnu_time:
        actual = [gnu_time, "-f", _RESOURCE_FORMAT, "-o", str(resource_file), *actual]
    return actual


def _environment(threads: int, scratch: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("LC_ALL", None)
    for key in (
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
    ):
        env[key] = str(threads)
    env.update(
        LC_NUMERIC="C",
        QT_QPA_PLATFORM="offscreen",
        MPLBACKEND="Agg",
        PYTHONDONTWRITEBYTECODE="1",
        HOME=str(scratch),
        XDG_CONFIG_HOME=str(scratch),
        XDG_CACHE_HOME=str(scratch),
        XDG_DATA_HOME=str(scratch),
        XDG_STATE_HOME=str(scratch),
        TMPDIR=str(scratch),
        TMP=str(scratch),
        TEMP=str(scratch),
    )
    return env


def _read_resources(path: Path) -> dict[str, Any]:
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("{"):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    break
    return {}


def _execute(
    stage: Stage, bundle: Path, work: Path, threads: int, scratch: Path, gnu_time: str | None
) -> dict[str, Any]:
    log = bundle / "logs" / f"{stage.name}.log"
    resources = log.with_suffix(".resource.json")
    argv = _resource_command(stage.argv, threads, resources, gnu_time)
    started = time.monotonic()
    record: dict[str, Any] = {
        "stage": stage.name,
        "argv": stage.argv,
        "executed_argv": argv,
        "cwd": str(work / stage.cwd),
        "log": log.relative_to(bundle).as_posix(),
        "returncode": None,
        "error": None,
    }
    with log.open("x", encoding="utf-8") as stdout:
        try:
            completed = subprocess.run(  # noqa: S603 - fixed operator-selected tools and argv
                argv,
                cwd=work / stage.cwd,
                env=_environment(threads, scratch),
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=subprocess.STDOUT,
                check=False,
            )
            record["returncode"] = completed.returncode
        except OSError as exc:
            record["error"] = str(exc)
    record["wall_s"] = time.monotonic() - started
    record.update(_read_resources(resources))
    with (bundle / "timings.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    if record["returncode"] != 0:
        raise CliError(
            "E_EXECUTION",
            f"Stage {stage.name} failed. Inspect its log and choose a fresh output.",
            context={
                "stage": stage.name,
                "exit_code": record["returncode"],
                "log": log.relative_to(bundle.parent.parent).as_posix(),
            },
        )
    return record


def _required_artifacts(phase: str, work: Path) -> list[Path]:
    if phase == "sparse":
        sparse = work / "sparse"
        if sparse.is_symlink() or not sparse.is_dir():
            raise CliError(
                "E_QA_FAIL", "Missing or invalid sparse output. Inspect the mapping log."
            )
        models = sorted(
            item for item in sparse.iterdir() if item.name.isascii() and item.name.isdigit()
        )
        if not models:
            raise CliError("E_QA_FAIL", "COLMAP produced no sparse model. Inspect the mapping log.")
        for model in models:
            validate_model_files(model, output=True)
        database = work / "database.db"
        validate_output_file(database)
        return [database, sparse]
    if phase == "align":
        aligned = work / "aligned"
        validate_model_files(aligned, output=True)
        transform = work / "alignment_transform.txt"
        validate_output_file(transform)
        return [aligned, transform]
    dense = work / "dense"
    if dense.is_symlink() or not dense.is_dir():
        raise CliError("E_QA_FAIL", "Missing or invalid dense output. Inspect the logs.")
    artifacts = [
        dense / name for name in ("textured.obj", "textured.mtl", "scene_dense.ply", "mesh.ply")
    ]
    for artifact in artifacts:
        validate_output_file(artifact)
    return artifacts


def _publish(job: Job, phase: str, stages: list[Stage]) -> dict[str, Any]:
    try:
        job.output.parent.mkdir(exist_ok=True)
    except FileExistsError as exc:
        raise CliError("E_CONFIG", "Use a directory for workspace outputs.") from exc
    try:
        job.output.mkdir()
    except FileExistsError as exc:
        raise CliError("E_OUTPUT_EXISTS", "Choose a fresh photogrammetry output name.") from exc
    (job.output / "logs").mkdir()
    gnu_time = _gnu_time()
    with TemporaryDirectory(prefix=".staging-", dir=job.output) as directory:
        work = Path(directory) / "result"
        work.mkdir()
        scratch = work.parent / "scratch"
        scratch.mkdir()
        if phase in ("sparse", "align"):
            (work / ("sparse" if phase == "sparse" else "aligned")).mkdir()
        for stage in stages:
            _execute(stage, job.output, work, job.threads, scratch, gnu_time)
        artifacts = _required_artifacts(phase, work)
        result = job.output / "result"
        work.rename(result)
    workspace = job.output.parent.parent
    return {
        "phase": phase,
        "output": job.output.relative_to(workspace).as_posix(),
        "products": [
            (result / path.relative_to(work)).relative_to(workspace).as_posix()
            for path in artifacts
        ],
        "receipt": (job.output / "timings.jsonl").relative_to(workspace).as_posix(),
    }


def run(job: Job, phase: str, *, probe: bool) -> dict[str, Any]:
    """Preview or execute a phase, reserving a unique output and retaining receipts."""
    if probe:
        plan = _plan(job, phase, probe=True)
        return {"commands": [stage.preview(job.output / "result") for stage in plan]}
    if os.path.lexists(job.output):
        raise CliError("E_OUTPUT_EXISTS", "Choose a fresh photogrammetry output name.")
    job.validate_inputs(phase)
    if phase == "dense":
        assert job.input_model is not None and job.images is not None  # noqa: S101
        validate_image_names(job.input_model, job.images)
    return _publish(job, phase, _plan(job, phase, probe=False))
