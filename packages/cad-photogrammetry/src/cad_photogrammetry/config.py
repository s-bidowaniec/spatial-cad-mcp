# SPDX-License-Identifier: GPL-3.0-or-later
"""Validate workspace paths and versioned job definitions."""

import json
import os
import re
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path, PureWindowsPath
from typing import Any

from jsonschema import Draft202012Validator

from cad_photogrammetry.errors import CliError
from mcp_cad_core.sandbox import WorkspaceSandbox

_MAX_JSON_BYTES = 16 * 1024 * 1024
_PATH_FIELDS = ("images", "input_model", "reference")
_NUMBER_FIELDS = ("threads", "max_image_size", "dense_resolution_level", "dense_max_resolution")
_REQUIRED_INPUTS = {
    "sparse": ("images",),
    "align": ("input_model", "reference"),
    "dense": ("images", "input_model"),
}
_VALIDATOR = Draft202012Validator(
    json.loads(files("cad_photogrammetry").joinpath("job.schema.json").read_text(encoding="utf-8"))
)


def read_json(path: Path, code: str) -> Any:
    """Read bounded UTF-8 JSON with a caller-specific error code."""
    if not path.is_file():
        raise CliError("E_NO_DATA", "Provide a readable JSON input file.")
    with path.open("rb") as stream:
        data = stream.read(_MAX_JSON_BYTES + 1)
    if len(data) > _MAX_JSON_BYTES:
        raise CliError("E_RESOURCE_LIMIT", "JSON inputs must be at most 16 MiB.")
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise CliError(code, "Provide valid UTF-8 JSON.") from exc


def relative_path(value: str) -> Path:
    """Reject absolute paths, traversal and Windows separators."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise CliError("E_PATH_TRAVERSAL", "Use a valid UTF-8 path.") from exc
    path = Path(value)
    if (
        path.is_absolute()
        or PureWindowsPath(value).anchor
        or ".." in path.parts
        or "\\" in value
        or "\0" in value
    ):
        raise CliError("E_PATH_TRAVERSAL", "Use a relative path inside the workspace.")
    return path


@dataclass(frozen=True)
class Job:
    """Resolved paths and numeric settings for a single reconstruction phase."""

    output: Path
    provided: frozenset[str]
    images: Path | None = None
    input_model: Path | None = None
    reference: Path | None = None
    threads: int = 6
    max_image_size: int = 3200
    dense_resolution_level: int = 1
    dense_max_resolution: int = 1600

    @classmethod
    def load(cls, workspace: WorkspaceSandbox, config_arg: str, phase: str) -> "Job":
        """Resolve config-relative inputs and a workspace output bundle."""
        path = workspace.resolve(relative_path(config_arg), must_exist=True, expect=("file",))
        data = read_json(path, "E_CONFIG")
        problem = next(_VALIDATOR.iter_errors(data), None)
        if problem is not None:
            field = ".".join(map(str, problem.absolute_path)) or "job"
            raise CliError("E_CONFIG", f"Invalid {field}. See the photogrammetry job schema.")
        output_name = data.pop("output")
        # A regex ending in '$' can match before a final newline in JSON Schema.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", output_name):
            raise CliError("E_CONFIG", "Use a plain output name with at most 128 characters.")
        data.pop("schema_version")
        for field in _REQUIRED_INPUTS[phase]:
            if field not in data:
                raise CliError("E_CONFIG", f"The {phase} phase requires {field}.")
        for field in _PATH_FIELDS:
            if field in data:
                data[field] = workspace.resolve(path.parent / relative_path(data[field]))

        outputs = workspace.resolve("outputs")
        if outputs != workspace.root / "outputs":
            raise CliError("E_PATH_TRAVERSAL", "Use a regular workspace outputs directory.")
        if outputs.exists() and not outputs.is_dir():
            raise CliError("E_CONFIG", "Use a directory for workspace outputs.")
        output = outputs / output_name
        if data.get("images") is not None and (
            output.is_relative_to(data["images"]) or data["images"].is_relative_to(output)
        ):
            raise CliError("E_CONFIG", "Use separate image and output directory trees.")
        provided = frozenset(data) | {"schema_version", "output"}
        numbers = {field: int(data.pop(field)) for field in _NUMBER_FIELDS if field in data}
        return cls(output=output, provided=provided, **data, **numbers)

    def show(self, workspace: Path) -> dict[str, Any]:
        """Return effective job values and where they came from."""
        values = {key: getattr(self, key) for key in (*_PATH_FIELDS, *_NUMBER_FIELDS)}
        values.update(output=self.output, schema_version="photogrammetry-job/1")
        return {
            key: {
                "value": value.relative_to(workspace).as_posix()
                if isinstance(value, Path)
                else value,
                "source": "config" if key in self.provided else "default",
            }
            for key, value in values.items()
        }

    def validate_inputs(self, phase: str) -> None:
        """Check required inputs and descendants passed to third-party programs."""
        if phase in ("sparse", "dense"):
            assert self.images is not None  # noqa: S101 - validated by load
            validate_photo_tree(self.images)
        if phase in ("align", "dense"):
            assert self.input_model is not None  # noqa: S101 - validated by load
            validate_model_files(self.input_model)
        if phase == "align" and (self.reference is None or not self.reference.is_file()):
            raise CliError("E_NO_DATA", "Provide an existing metric reference file.")


def validate_photo_tree(root: Path) -> None:
    """Reject links and special files before COLMAP recursively reads the image tree."""
    if not root.is_dir():
        raise CliError("E_NO_DATA", "Provide an existing image directory.")

    def raise_walk_error(exc: OSError) -> None:
        raise exc

    has_files = False
    for folder, dirs, names in os.walk(root, followlinks=False, onerror=raise_walk_error):
        for name in (*dirs, *names):
            entry = Path(folder) / name
            if entry.is_symlink() or not (entry.is_file() or entry.is_dir()):
                raise CliError(
                    "E_PATH_TRAVERSAL", "Use only regular files and directories in the image tree."
                )
        has_files |= bool(names)
    if not has_files:
        raise CliError("E_NO_DATA", "Provide at least one photo in the image directory.")


_MODEL_FILES = ("cameras.bin", "images.bin", "points3D.bin")


def validate_model_files(folder: Path, *, output: bool = False) -> None:
    """Validate an input model or check the staged files for publication."""
    if output and (folder.is_symlink() or not folder.is_dir()):
        raise CliError("E_QA_FAIL", "Missing or invalid COLMAP output directory. Inspect the logs.")
    for name in _MODEL_FILES:
        path = folder / name
        if output:
            validate_output_file(path)
            continue
        if path.is_symlink():
            raise CliError("E_PATH_TRAVERSAL", "Use regular files for the COLMAP model.")
        if not path.is_file():
            raise CliError("E_NO_DATA", "Provide a complete binary COLMAP model.")


def validate_output_file(path: Path) -> None:
    """Require a non-empty regular staged output file."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
        raise CliError("E_QA_FAIL", f"Missing or invalid output {path.name}. Inspect the logs.")
