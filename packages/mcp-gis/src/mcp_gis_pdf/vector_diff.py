"""Match observed PDF items by kind and position, then measure printed changes."""

from collections import defaultdict, deque
from heapq import nsmallest
from itertools import pairwise
from math import atan2, cos, degrees, dist, isclose, radians, sin

from shapely import MultiLineString, Point, STRtree, box, hausdorff_distance

from .geometry import straight_edges

ANGLE_TOLERANCE_DEG = 0.01
BASELINE_TOLERANCE_MM = 0.08
MAX_TEXT_RUN_CHARS = 1024

MATCH_MM = 3
GEOMETRY_TOLERANCE_MM = 0.01


def center(item):
    """Return the center of the item's page bounds."""
    x, y, w, h = item["box_mm"]
    return x + w / 2, y + h / 2


def contains(rect, point):
    """Check whether a point is within a page rectangle."""
    x, y, w, h = rect
    return x <= point[0] < x + w and y <= point[1] < y + h


def anchor(item):
    """Return the text baseline or the center used for candidate matching."""
    return item.get("text", {}).get("baseline_mm", center(item))


def family(item):
    """Group line-like vector types for matching."""
    return "rule" if item["type"] in {"frame", "line", "path"} else item["type"]


def literal(item):
    """Read a label's literal text when available."""
    return item.get("text", {}).get("literal")


def corners(item):
    """Return the item's bounding coordinates."""
    x, y, w, h = item["box_mm"]
    return x, y, x + w, y + h


def bounds_distance(reference, candidate):
    """Return the largest displacement of corresponding bounds."""
    return max(abs(a - b) for a, b in zip(corners(reference), corners(candidate), strict=True))


def angle_distance(reference, candidate, period=360):
    """Measure the shortest angular distance on the supplied period."""
    return abs((candidate - reference + period / 2) % period - period / 2)


def orientation(item):
    """Return the item orientation used in comparisons."""
    if item["type"] == "line":
        (((x1, y1), (x2, y2)),) = straight_edges(item["path"])
        return degrees(atan2(y2 - y1, x2 - x1))
    return item["rotation_deg"]


def pairing_score(reference, candidate, distance):
    """Rank candidate pairs using the available geometry and text evidence."""
    if reference["type"] == "label":
        return distance
    bounds = bounds_distance(reference, candidate)
    if reference["type"] != candidate["type"]:
        # Prefer the same type at near-equal distances, while allowing a frame
        # that lost an edge to match its replacement path.
        return bounds + 0.1
    period = 180 if reference["type"] == "line" else 360
    angle = angle_distance(orientation(reference), orientation(candidate), period)
    return bounds + MATCH_MM * angle / (period / 2)


def projected_bounds(record, direction):
    """Project text bounds onto the supplied comparison direction."""
    points = record.get("_text_quad_mm")
    if points is None:
        x1, y1, x2, y2 = corners(record)
        points = ((x1, y1), (x1, y2), (x2, y1), (x2, y2))
    positions = [x * direction[0] + y * direction[1] for x, y in points]
    return min(positions), max(positions)


def text_runs(items, *, glyphs_only=False):
    """Join adjacent PDF text fragments on a common baseline, including QGIS glyph runs."""
    runs = []
    for prior, item in pairwise([None, *items]):
        text = item.get("text")
        if not text or not runs or not runs[-1].get("text"):
            runs.append(item)
            continue
        previous = runs[-1]
        a, b = previous["text"], text
        if glyphs_only and (
            len(prior["text"]["literal"].strip()) > 1 or len(b["literal"].strip()) > 1
        ):
            runs.append(item)
            continue
        angle = radians(previous["rotation_deg"])
        direction = cos(angle), sin(angle)
        normal = -direction[1], direction[0]
        offset = tuple(v - u for u, v in zip(anchor(previous), anchor(item), strict=True))
        across = sum(value * component for value, component in zip(offset, normal, strict=True))
        em_mm = a.get("size_pt", 0) * 25.4 / 72
        same_style = (
            a.get("font") == b.get("font")
            and isclose(a.get("size_pt", 0), b.get("size_pt", 0), rel_tol=1e-6)
            and previous.get("fill") == item.get("fill")
            and previous.get("stroke") == item.get("stroke")
            and previous.get("layer_roles") == item.get("layer_roles")
            and a.get("weight") == b.get("weight")
            and a.get("italic") == b.get("italic")
            and angle_distance(previous["rotation_deg"], item["rotation_deg"]) < ANGLE_TOLERANCE_DEG
        )
        if not same_style or abs(across) > BASELINE_TOLERANCE_MM or not em_mm:
            runs.append(item)
            continue

        if glyphs_only and len(a["literal"]) + len(b["literal"]) > MAX_TEXT_RUN_CHARS:
            runs.append(item)
            continue
        start, end = projected_bounds(prior, direction)
        next_start, _ = projected_bounds(item, direction)
        gap = next_start - end
        if next_start < start - BASELINE_TOLERANCE_MM or not -0.5 * em_mm <= gap <= 0.48 * em_mm:
            runs.append(item)
            continue
        x1, y1, x2, y2 = corners(previous)
        r1, s1, r2, s2 = corners(item)
        x, y = min(x1, r1), min(y1, s1)
        needs_space = (
            gap > 0.27 * em_mm
            and not a["literal"][-1:].isspace()
            and not b["literal"][:1].isspace()
        )
        separator = " " if needs_space else ""
        right = b["literal"]
        if item.get("_space_only") and not prior.get("_space_only") and a["literal"].endswith(" "):
            # The text-page API may have appended this same space to the prior glyph.
            right = ""
        runs[-1] = {
            **previous,
            "source_item_ids": [*previous.get("source_item_ids", [previous["id"]]), item["id"]],
            "box_mm": [x, y, max(x2, r2) - x, max(y2, s2) - y],
            "text": {**a, "literal": a["literal"] + separator + right},
        }
    return [item for item in runs if not item.get("text") or item["text"]["literal"].strip()]


def clip_flags(item, clipped):
    """Report whether the item has clip evidence."""
    return item["id"] in clipped or any(
        item_id in clipped for item_id in item.get("source_item_ids", ())
    )


def changes(reference, candidate, ref_clipped, cand_clipped):
    """Describe geometric or style differences between paired items."""
    bounds = bounds_distance(reference, candidate)
    delta = {"bounds_delta_mm": bounds} if bounds > GEOMETRY_TOLERANCE_MM else {}
    if family(reference) in {"cell", "rule"}:
        left = straight_edges(reference.get("path", ()))
        right = straight_edges(candidate.get("path", ()))
        if left and right:
            error = hausdorff_distance(MultiLineString(left), MultiLineString(right), densify=0.05)
        else:
            error = bounds
            if bool(left) != bool(right):
                delta["path_representation_changed"] = True
        if error > GEOMETRY_TOLERANCE_MM:
            delta["edge_delta_mm"] = error
    if reference["type"] == "label":
        if literal(reference) != literal(candidate):
            delta.update(
                text_changed=True,
                reference_text=literal(reference),
                candidate_text=literal(candidate),
            )
        error = dist(anchor(reference), anchor(candidate))
        if error > GEOMETRY_TOLERANCE_MM:
            delta["baseline_delta_mm"] = error
        if ref_clipped != cand_clipped:
            delta.update(reference_clipped=ref_clipped, candidate_clipped=cand_clipped)
    _paint_changes(reference, candidate, delta)
    rotation_error = angle_distance(reference["rotation_deg"], candidate["rotation_deg"])
    if rotation_error > ANGLE_TOLERANCE_DEG:
        delta["rotation_delta_deg"] = rotation_error
    return delta


def _paint_changes(reference, candidate, delta):
    if reference.get("fill") != candidate.get("fill"):
        delta.update(
            fill_changed=True,
            reference_fill=reference.get("fill"),
            candidate_fill=candidate.get("fill"),
        )
    stroke_a = reference.get("stroke") or {}
    stroke_b = candidate.get("stroke") or {}
    width_a = stroke_a.get("width_mm", 0)
    width_b = stroke_b.get("width_mm", 0)
    paint_keys = ("space", "components", "alpha")
    if abs(width_b - width_a) > GEOMETRY_TOLERANCE_MM or any(
        stroke_a.get(key) != stroke_b.get(key) for key in paint_keys
    ):
        delta["stroke_changed"] = True
        delta["stroke_width_delta_mm"] = width_b - width_a


def _nearby_pairs(reference, candidate, used_ref, used_cand):
    spatial = STRtree([Point(anchor(item)) for item in candidate])
    pairs = []
    for index, item in enumerate(reference):
        if index in used_ref:
            continue
        x, y = anchor(item)
        neighbors = spatial.query(box(x - MATCH_MM, y - MATCH_MM, x + MATCH_MM, y + MATCH_MM))
        # Keep the pairing matrix bounded even for stacked and duplicated artwork.
        ranked = nsmallest(
            8,
            (
                (
                    pairing_score(item, candidate[j], distance),
                    literal(item) != literal(candidate[j]),
                    int(j),
                )
                for j in neighbors
                if j not in used_cand and family(item) == family(candidate[j])
                if (distance := dist((x, y), anchor(candidate[j]))) <= MATCH_MM
            ),
        )
        pairs.extend((score, text_edit, index, j) for score, text_edit, j in ranked)
    return pairs


def _included(item, common, excludes):
    x1, y1, x2, y2 = corners(item)
    return (
        x1 <= common[0]
        and y1 <= common[1]
        and x2 >= 0
        and y2 >= 0
        and not any(x < x1 <= x2 < x + w and y < y1 <= y2 < y + h for x, y, w, h in excludes)
    )


def compare_vectors(reference, candidate, regions, excludes, common, clipped):
    """Pair and compare vector items in the selected page regions."""
    ref_clipped, cand_clipped = clipped

    def region_ids(item):
        return [r["id"] for r in regions if contains(r["box_mm"], center(item))]

    reference, candidate = text_runs(reference), text_runs(candidate)
    all_ref, all_cand = len(reference), len(candidate)
    reference = list(filter(lambda item: _included(item, common, excludes), reference))
    candidate = list(filter(lambda item: _included(item, common, excludes), candidate))
    used_ref, used_cand = set(), set()

    def signature(item):
        keys = ("type", "box_mm", "rotation_deg", "text", "path", "fill", "stroke", "fill_rule")
        return tuple(repr(item.get(key)) for key in keys)

    # Consume identical records first, including any number of stacked copies.
    identical = defaultdict(deque)
    for index, item in enumerate(candidate):
        identical[signature(item), clip_flags(item, cand_clipped)].append(index)
    for index, item in enumerate(reference):
        bucket = identical.get((signature(item), clip_flags(item, ref_clipped)))
        if bucket:
            used_ref.add(index)
            used_cand.add(bucket.popleft())

    pairs = _nearby_pairs(reference, candidate, used_ref, used_cand)
    changed = []
    for _, _, i, j in sorted(pairs):
        if i in used_ref or j in used_cand:
            continue
        used_ref.add(i)
        used_cand.add(j)
        ref, cand = reference[i], candidate[j]
        delta = changes(ref, cand, clip_flags(ref, ref_clipped), clip_flags(cand, cand_clipped))
        if delta:
            ids = region_ids(ref)
            changed.append(
                {
                    "reference_id": ref["id"],
                    "candidate_id": cand["id"],
                    "type": ref["type"],
                    "reference_item_ids": ref.get("source_item_ids", [ref["id"]]),
                    "candidate_item_ids": cand.get("source_item_ids", [cand["id"]]),
                    "region": ids[0] if ids else None,
                    "regions": ids,
                    **delta,
                }
            )

    def unmatched(items, used):
        return [
            {
                "id": item["id"],
                "type": item["type"],
                "box_mm": item["box_mm"],
                "regions": region_ids(item),
            }
            for index, item in enumerate(items)
            if index not in used
        ]

    ref_only = unmatched(reference, used_ref)
    cand_only = unmatched(candidate, used_cand)
    return {
        "reference_records": len(reference),
        "candidate_records": len(candidate),
        "reference_excluded": all_ref - len(reference),
        "candidate_excluded": all_cand - len(candidate),
        "matched": len(used_ref),
        "changed": len(changed),
        "reference_only": len(ref_only),
        "candidate_only": len(cand_only),
    }, {
        "changes": changed,
        "unmatched_reference": ref_only,
        "unmatched_candidate": cand_only,
    }
