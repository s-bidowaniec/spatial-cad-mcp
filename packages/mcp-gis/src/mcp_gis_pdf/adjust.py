"""Validate standalone QPTs and publish immutable element revisions."""

import json
import re
import resource
import subprocess
import sys
import xml.etree.ElementTree as ET
from hashlib import sha256
from pathlib import Path

from .convert import MAX_LAYOUT_BYTES, ConversionError, read_limited, run_qgis
from .render import PROPERTY_TAGS, validate_qpt


def adjust(request: Path) -> dict:
    stage = request.parent
    job = json.loads(request.read_text(encoding="utf-8"))
    data = read_limited(Path(job["qpt"]), MAX_LAYOUT_BYTES)
    digest = sha256(data).hexdigest()
    editing = "edits" in job
    if editing:
        expected = job["expected_sha256"]
        if not re.fullmatch(r"[a-fA-F0-9]{64}", expected):
            raise ConversionError("invalid_adjustment")
        if expected.lower() != digest:
            raise ConversionError("stale_layout_revision")
        edits = {edit["element_id"]: edit for edit in job["edits"]}
        if len(edits) != len(job["edits"]):
            raise ConversionError("invalid_adjustment")
        for edit in edits.values():
            validate_patch(edit)

    clean = validate_qpt(data, 36)
    # Use stable document order, independently of selection or scene stacking.
    elements = clean.findall("./LayoutItem")
    targets = {element.get("id") or element.get("uuid", ""): element for element in elements}
    uuids = {element.get("uuid") for element in elements}
    if (
        len(targets) != len(elements)
        or len(uuids) != len(elements)
        or None in uuids
        or "" in uuids
        or any(not key or len(key.encode()) > 128 for key in targets)
    ):
        raise ConversionError("ambiguous_layout_elements")
    if editing:
        if edits.keys() - targets.keys():
            raise ConversionError("layout_element_not_found")
        keys = list(edits)
        job["edits"] = edits
    else:
        offset, limit = job["offset"], job["limit"]
        keys = list(targets)[offset : offset + limit]

    # QGIS assigns fresh UUIDs on template import. Use temporary unique item IDs
    # inside the worker, then restore the selected item's original identity.
    worker_ids = {key: f"element-{i}" for i, key in enumerate(targets)}
    for key, element in targets.items():
        element.set("id", worker_ids[key])
    job["targets"] = {key: worker_ids[key] for key in keys}
    (stage / "reload.qpt").write_bytes(ET.tostring(clean, encoding="utf-8"))
    qgis_job = stage / "element-job.json"
    qgis_job.write_text(json.dumps(job), encoding="utf-8")
    run_qgis("qgis_adjust.py", qgis_job, "qgis_adjustment_failed")
    result = json.loads((stage / "element-result.json").read_text(encoding="utf-8"))
    if "error" in result:
        raise ConversionError(result["error"])
    if not editing:
        end = offset + len(keys)
        return {
            "qpt_sha256": digest,
            "total": len(targets),
            "items": result["items"],
            "next_offset": end if end < len(targets) else None,
        }

    # Keep untouched items and layout settings verbatim at the XML element level.
    original = ET.fromstring(data.decode("utf-8"))
    selected = {targets[key].get("uuid"): worker_ids[key] for key in keys}
    written = ET.fromstring(read_limited(stage / "elements.xml", MAX_LAYOUT_BYTES))
    revised_nodes = {node.get("id"): node for node in written.findall("./LayoutItem")}
    if revised_nodes.keys() != set(selected.values()):
        raise ConversionError("qgis_adjustment_failed")
    for index, old in enumerate(original):
        worker_id = selected.get(old.get("uuid")) if old.tag == "LayoutItem" else None
        if worker_id is not None:
            revised = revised_nodes[worker_id]
            restore_metadata(old, revised)
            original[index] = revised
    output = ET.tostring(original, encoding="utf-8")
    if len(output) > MAX_LAYOUT_BYTES:
        raise ConversionError("layout_limit_exceeded")
    validate_qpt(output, 36)
    bundle = stage / "bundle"
    bundle.mkdir()
    (bundle / "layout.qpt").write_bytes(output)
    revision = {"qpt_sha256": sha256(output).hexdigest(), "parent_sha256": digest}
    forward = [
        {key: value for key, value in edit.items() if value is not None} for edit in edits.values()
    ]
    if job["batch"]:
        # Preserve the exact parent for changes with no typed inverse, such as
        # enabling a previously disabled frame or replacing an out-of-page box.
        (bundle / "parent.qpt").write_bytes(data)
        reverse = reversible_edits(result["reverse_edits"])
        patch = {
            "edits": forward,
            "reverse_edits": reverse,
            "parent_qpt": "parent.qpt",
        }
        response = {**revision, "edit_count": len(forward)}
        if len(forward) <= 25:
            response["items"] = result["items"]
    else:
        patch = forward[0]
        response = {**revision, "item": result["items"][0]}
    (bundle / "patch.json").write_text(
        json.dumps({**revision, **patch}, indent=2) + "\n", encoding="utf-8"
    )
    return response


def restore_metadata(old: ET.Element, revised: ET.Element) -> None:
    for key in ("id", "uuid", "templateUuid"):
        if key in old.attrib:
            revised.set(key, old.attrib[key])
        else:
            revised.attrib.pop(key, None)
    for child in list(revised):
        if child.tag in PROPERTY_TAGS or child.tag in {"LayoutObject", "customproperties"}:
            revised.remove(child)
    for child in old:
        if child.tag in PROPERTY_TAGS or child.tag in {"LayoutObject", "customproperties"}:
            revised.append(child)
    # Qt may emit attributes in hash order. Keep revision hashes reproducible.
    for element in revised.iter():
        attributes = sorted(element.attrib.items())
        element.attrib.clear()
        element.attrib.update(attributes)


def reversible_edits(edits: list[dict | None]) -> list[dict] | None:
    for edit in edits:
        if edit is None:
            return None
        try:
            validate_patch({"box_mm": None, "style": None, "text": None, **edit})
        except ConversionError:
            return None
    return edits


def validate_patch(job: dict) -> None:
    box, text = job["box_mm"], job["text"]
    style = {key: value for key, value in (job["style"] or {}).items() if value is not None}
    job["style"] = style or None
    if (
        not 0 < len(job["element_id"].encode()) <= 128
        or (box is None and text is None and not style)
        or (box is not None and (not all(-5000 <= dim <= 5000 for dim in box) or min(box[2:]) < 0))
        or (
            text is not None
            and (
                len(text.encode()) > 4096
                or "[%" in text
                or any(ord(char) < 32 and char not in "\n\t" for char in text)
                or any(char in text for char in "\ufffe\uffff")
            )
        )
        or not 1 <= style.get("font_size_pt", 12) <= 144
        or not 0 <= style.get("stroke_width_mm", 0) <= 10
        or any(
            not re.fullmatch(r"#[a-fA-F0-9]{6}(?:[a-fA-F0-9]{2})?", value)
            for key, value in style.items()
            if key.endswith("_color")
        )
    ):
        raise ConversionError("invalid_adjustment")


def main() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (12, 14))
    try:
        report = adjust(Path(sys.argv[1]))
    except ConversionError as exc:
        report = {"error": str(exc), "detail": exc.detail}
    except (MemoryError, subprocess.TimeoutExpired):
        report = {"error": "layout_limit_exceeded"}
    except FileNotFoundError:
        report = {"error": "qgis_worker_unavailable"}
    except (ValueError, OSError):
        report = {"error": "qgis_adjustment_failed"}
    sys.stdout.write(json.dumps(report, allow_nan=False, ensure_ascii=False))


if __name__ == "__main__":
    main()
