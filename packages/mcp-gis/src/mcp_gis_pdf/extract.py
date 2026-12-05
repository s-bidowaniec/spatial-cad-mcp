"""Extract styled vector drawing records from a single PDF page."""

from collections import Counter

from .inspect import InspectionOptions
from .pdf_source import inspect_pdf


def _drawing_item(item: dict) -> dict:
    record = {
        key: item[key]
        for key in (
            "id",
            "type",
            "box_mm",
            "rotation_deg",
            "path",
            "text",
            "stroke",
            "fill",
            "fill_rule",
        )
        if key in item
    }
    if item["type"] == "label":
        record["type"] = "text"
    elif item["type"] in {"path", "swatch"}:
        ops = [command["op"] for command in item["path"]]
        record["type"] = (
            "polyline" if ops.count("M") == 1 and "L" in ops and "C" not in ops else "path"
        )
    for evidence in item.get("evidence", ()):
        if evidence["property"] == "pdf_optional_content_names":
            record["layers"] = evidence["value"]
    return record


def extract_pdf(data: bytes, number: int, window: range) -> dict:
    """Return one bounded slice and counts for the selected drawing page."""
    report = inspect_pdf(
        data, "", number, options=InspectionOptions(measure_ink=False, drawing_only=True)
    )
    layout = report["layout"]
    (page,) = layout["pages"]
    items = [_drawing_item(item) for item in page["items"]]
    return {
        "item_count": len(items),
        "drawing": {
            "page": number,
            "page_count": report["page_count"],
            "source_sha256": layout["sources"][0]["sha256"],
            "size_mm": page["size_mm"],
            "origin": page["origin"],
            "counts": dict(Counter(item["type"] for item in items)),
            "diagnostic_counts": dict(Counter(record["code"] for record in layout["diagnostics"])),
            "items": items[window.start : window.stop],
        },
    }
