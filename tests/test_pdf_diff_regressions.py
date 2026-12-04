"""Regression controls for PDF layout comparison, generated without project data."""

import json

import pytest
from pypdf import PdfWriter
from pypdf.generic import NameObject, NumberObject
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from mcp_gis_pdf.diff import diff

PT_PER_MM = 72 / 25.4


def compare(tmp_path):
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "reference": str(tmp_path / "reference.pdf"),
                "candidate": str(tmp_path / "candidate.pdf"),
                "reference_page": 1,
                "candidate_page": 1,
                "is_qpt": False,
                "artifacts": True,
                "dpi": 150,
                "threshold": 32,
                "regions": [],
                "exclude_mm": [],
            }
        )
    )
    diff(request)
    return json.loads((tmp_path / "bundle" / "diff.json").read_text())


def test_fractional_page_sizes_share_exact_pixel_grid(tmp_path):
    for name, width in (("reference", 593.990), ("candidate", 594.078)):
        pdf = Canvas(
            str(tmp_path / f"{name}.pdf"),
            pagesize=(width * PT_PER_MM, 419.890 * PT_PER_MM),
            invariant=True,
        )
        pdf.line(*(mm * PT_PER_MM for mm in (550, 300, 550, 400)))
        pdf.save()

    pixel = compare(tmp_path)["pixel"]
    assert pixel["page"]["ink_pixels"] > 1000
    assert pixel["page"]["changed_pixels"] == 0
    assert pixel["size_px"] == [3507, 2479]


def test_exact_grid_respects_rotated_crop_and_user_unit(tmp_path):
    plain = Canvas(str(tmp_path / "reference.pdf"), pagesize=(200, 160), invariant=True)
    plain.line(30, 140, 30, 60)
    plain.save()

    source = tmp_path / "rotated.pdf"
    rotated = Canvas(str(source), pagesize=(140, 160), invariant=True)
    rotated.setLineWidth(0.5)
    rotated.setCropBox((20, 30, 100, 130))
    rotated.line(30, 45, 70, 45)
    rotated.save()
    writer = PdfWriter(clone_from=source)
    writer.pages[0].rotate(90)[NameObject("/UserUnit")] = NumberObject(2)
    writer.write(tmp_path / "candidate.pdf")

    report = compare(tmp_path)
    assert report["page"]["size_delta_mm"] == pytest.approx([0, 0])
    assert report["pixel"]["page"]["ink_pixels"] > 0
    assert report["pixel"]["page"]["changed_pixels"] == 0


def test_missing_frame_edge_is_reported_with_same_bounds(tmp_path):
    for name in ("reference", "candidate"):
        pdf = Canvas(str(tmp_path / f"{name}.pdf"), pagesize=(180, 180), invariant=True)
        frame = pdf.beginPath()
        frame.moveTo(20, 20)
        frame.lineTo(120, 20)
        frame.lineTo(120, 120)
        frame.lineTo(20, 120)
        if name == "reference":
            frame.close()
        pdf.drawPath(frame)
        pdf.save()

    vector = compare(tmp_path)["vector"]
    assert vector["matched"] == 1
    assert vector["changed"] == 1
    (change,) = vector["changes"]
    assert "bounds_delta_mm" not in change
    assert change["edge_delta_mm"] == pytest.approx(50 / PT_PER_MM)


@pytest.mark.parametrize("shape", ["concentric_frames", "crossing_rules"])
def test_pairing_uses_bounds_and_orientation(tmp_path, shape):
    for name, shift in (("reference", 0), ("candidate", 0.5)):
        pdf = Canvas(str(tmp_path / f"{name}.pdf"), pagesize=(180, 180), invariant=True)
        if shape == "concentric_frames":
            shapes = [(20, 20, 100, 100), (40, 40, 60, 60)]
            draw = pdf.rect
        else:
            shapes = [(20, 20, 120, 120), (20, 120, 120, 20)]
            draw = pdf.line
        if shift:
            shapes.reverse()
        for x, y, a, b in shapes:
            draw(x + shift, y, a + (shift if shape == "crossing_rules" else 0), b)
        pdf.save()

    vector = compare(tmp_path)["vector"]
    assert vector["matched"] == vector["changed"] == 2
    for change in vector["changes"]:
        assert change["edge_delta_mm"] == pytest.approx(0.5 / PT_PER_MM)


@pytest.mark.parametrize("angle", [45, 179.999])
def test_rotated_fragments_match_their_unsplit_label(tmp_path, angle):
    font, size = "Helvetica", 20
    for name in ("reference", "candidate"):
        pdf = Canvas(str(tmp_path / f"{name}.pdf"), pagesize=(180, 180), invariant=True)
        pdf.setFont(font, size)
        pdf.translate(90, 90)
        pdf.rotate(angle)
        if name == "reference":
            pdf.drawString(0, 0, "HH")
        else:
            pdf.drawString(0, 0, "H")
            pdf.translate(stringWidth("H", font, size), 0)
            if angle > 90:
                pdf.rotate(0.002)
            pdf.drawString(0, 0, "H")
        pdf.save()

    vector = compare(tmp_path)["vector"]
    assert vector["reference_records"] == vector["candidate_records"] == vector["matched"] == 1
    assert vector["changed"] == 0


def test_pdfium_word_boundary_does_not_double_space(tmp_path):
    for name in ("reference", "candidate"):
        pdf = Canvas(str(tmp_path / f"{name}.pdf"), pagesize=(180, 180), invariant=True)
        pdf.setFont("Helvetica", 20)
        if name == "reference":
            pdf.drawString(20, 90, "MAP TITLE")
        else:
            pdf.drawString(20, 90, "MAP")
            pdf.drawString(20 + stringWidth("MAP", "Helvetica", 20) + 7, 90, "TITLE")
        pdf.save()

    vector = compare(tmp_path)["vector"]
    assert vector["matched"] == 1
    assert all(not change.get("text_changed") for change in vector["changes"])


def test_close_rules_with_shared_bounds_prefer_the_same_type(tmp_path):
    for name, line_shift, frame_shift in (("reference", 0, 0), ("candidate", 0.125, 0.25)):
        pdf = Canvas(str(tmp_path / f"{name}.pdf"), pagesize=(180, 180), invariant=True)
        shapes = [
            (pdf.line, (20 + line_shift, 20, 120 + line_shift, 120)),
            (pdf.rect, (20 + frame_shift, 20, 100, 100)),
        ]
        for draw, args in reversed(shapes) if line_shift else shapes:
            draw(*args)
        pdf.save()

    vector = compare(tmp_path)["vector"]
    assert vector["matched"] == vector["changed"] == 2
    assert sorted(change["edge_delta_mm"] for change in vector["changes"]) == pytest.approx(
        [0.125 / PT_PER_MM, 0.25 / PT_PER_MM]
    )
