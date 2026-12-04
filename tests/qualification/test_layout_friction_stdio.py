"""Regressions for PDF layout conversion and revisions using generated inputs."""

import asyncio
import json
import sys
import xml.etree.ElementTree as ET

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)
from reportlab.lib.pagesizes import A0, landscape
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from .test_pdf_layout_stdio import MM
from .test_qgis_layout_stdio import QGIS_PYTHON, qgis_available
from .test_stdio import call, connect, result_envelope

INSPECT = "gis_inspect_template"
CONVERT = "gis_convert_template"
DIFF = "gis_diff_template"
ADJUST = "gis_adjust_element"
LIST = "gis_list_elements"


@pytest.fixture
def layout_worker(monkeypatch):
    if not qgis_available():
        pytest.skip("System PyQGIS is unavailable")
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    monkeypatch.setenv("MCP_CAD_QGIS_PYTHON", QGIS_PYTHON)


def test_control_glyph_and_qpt_syntax(commands, tmp_path, layout_worker):
    pdf = Canvas(str(tmp_path / "source.pdf"), pagesize=(144, 144), invariant=True)
    pdf.drawString(20, 100, "AXB")
    pdf.save()
    writer = PdfWriter(clone_from=PdfReader(tmp_path / "source.pdf"))
    font = writer.pages[0]["/Resources"]["/Font"]["/F1"]
    cmap = DecodedStreamObject()
    cmap.set_data(b"""
        /CIDInit /ProcSet findresource begin 12 dict begin begincmap
        /CMapName /Synthetic def /CMapType 2 def
        1 begincodespacerange <00> <FF> endcodespacerange
        3 beginbfchar <41> <0041> <58> <0002> <42> <0042> endbfchar
        endcmap CMapName currentdict /CMap defineresource pop end end
    """)
    font[NameObject("/ToUnicode")] = writer._add_object(cmap)
    writer.write(tmp_path / "control.pdf")

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            data = await call(gis, INSPECT, {"pdf_path": "control.pdf"})
            layout = data["layout"]
            (label,) = layout["pages"][0]["items"]
            assert label["text"]["literal"] == "A\x02B"
            (tmp_path / "neutral.json").write_text(json.dumps(layout))
            result = await call(
                gis, CONVERT, {"layout_path": "neutral.json", "output_name": "clean"}
            )
            qpt = tmp_path / result["qpt_path"]
            assert ET.parse(qpt).find("./LayoutItem").get("labelText") == "A\ufffdB"
            manifest = json.loads((tmp_path / result["manifest_path"]).read_text())
            assert any(
                row["code"] == "label_xml_character_replaced" for row in manifest["diagnostics"]
            )
            args = {"qpt_path": result["qpt_path"], "reference_pdf_path": "control.pdf"}
            await call(gis, DIFF, args)
            (tmp_path / "bad.qpt").write_bytes(qpt.read_bytes().replace("�".encode(), b"\x02"))
            error = result_envelope(
                await gis.call_tool(DIFF, {**args, "qpt_path": "bad.qpt"}), success=False
            )["error"]
            assert error["code"] == "qpt_xml_syntax"
            assert "invalid token" in error["hints"][0]
            assert "line" in error["hints"][0] and "column" in error["hints"][0]

    asyncio.run(verify())


def test_complete_conversion_preserves_late_assets(commands, tmp_path, layout_worker):
    image = tmp_path / "pixel.png"
    Image.new("RGB", (4, 4), "red").save(image)
    pdf = Canvas(str(tmp_path / "many.pdf"), pagesize=(250, 250), invariant=True)
    for index in range(200):
        pdf.rect(5 + (index % 20) * 10, 5 + (index // 20) * 10, 5, 5, stroke=0, fill=1)
    pdf.beginForm("picture", 0, 0, 12, 12)
    pdf.drawImage(str(image), 0, 0, 12, 12)
    pdf.endForm()
    pdf.translate(10, 130)
    pdf.doForm("picture")
    pdf.save()

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            args = {"pdf_path": "many.pdf"}
            first = await call(gis, INSPECT, {**args, "limit": 200})
            assert first["next_offset"] == 200 and first["item_count"] == 201
            assert not first["layout"]["assets"]
            second = await call(gis, INSPECT, {**args, "offset": 200})
            assert second["next_offset"] is None
            (asset,) = second["layout"]["assets"]
            result = await call(gis, CONVERT, {**args, "page": 1, "output_name": "full"})
            assert result["item_count"] == 201
            manifest = json.loads((tmp_path / result["manifest_path"]).read_text())
            assert [row["id"] for row in manifest["assets"]] == [asset["id"]]
            assert sum(row["code"] == "inferred_swatch" for row in manifest["diagnostics"]) == 200
            listing = await call(gis, LIST, {"qpt_path": result["qpt_path"], "limit": 1})
            revised = await call(
                gis,
                ADJUST,
                {
                    "qpt_path": result["qpt_path"],
                    "expected_sha256": listing["qpt_sha256"],
                    "edits": [
                        {"element_id": item["id"], "box_mm": [x + 1, y, width, height]}
                        for item in first["layout"]["pages"][0]["items"]
                        for x, y, width, height in [item["box_mm"]]
                    ],
                    "output_name": "bulk-move",
                },
            )
            assert revised["edit_count"] == 200
            assert "items" not in revised
            patch = json.loads((tmp_path / revised["patch_path"]).read_text())
            assert len(patch["reverse_edits"]) == 200
            await call(gis, CONVERT, {**args, "page": 2, "output_name": "bad"}, "invalid_input")
            await call(
                gis,
                CONVERT,
                {**args, "layout_path": "neutral.json", "output_name": "bad"},
                "invalid_input",
            )
            await call(
                gis, CONVERT, {"pdf_path": "../many.pdf", "output_name": "bad"}, "path_traversal"
            )

    asyncio.run(verify())


def test_grouped_pdf_glyphs_round_trip_with_style_and_baseline(commands, tmp_path, layout_worker):
    pdf = Canvas(str(tmp_path / "glyphs.pdf"), pagesize=(185, 144), invariant=True)
    for literal, font, baseline in (
        ("Bold  run", "Helvetica-Bold", 100),
        ("Plain run", "Helvetica", 80),
        ("Italic run", "Helvetica-Oblique", 60),
    ):
        pdf.setFont(font, 12)
        x = 20
        for char in literal:
            pdf.drawString(x, baseline, char)
            x += stringWidth(char, font, 12)
    pdf.save()

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            args = {"pdf_path": "glyphs.pdf"}
            inspected = await call(gis, INSPECT, args)
            labels = [row["text"] for row in inspected["layout"]["pages"][0]["items"]]
            assert [row["literal"] for row in labels] == ["Bold  run", "Plain run", "Italic run"]
            assert labels[0]["weight"] >= 700
            assert labels[2]["italic"] is True
            assert [row["baseline_mm"][1] for row in labels] == pytest.approx(
                [44 * MM, 64 * MM, 84 * MM]
            )
            result = await call(
                gis,
                CONVERT,
                {
                    **args,
                    "output_name": "grouped",
                    "font_substitutions": {row["font"]: "Liberation Sans" for row in labels},
                },
            )
            root = ET.parse(tmp_path / result["qpt_path"])
            formats = {
                row.get("labelText"): row.find(".//text-style")
                for row in root.findall("./LayoutItem")
            }
            assert set(formats) == {"Bold  run", "Plain run", "Italic run"}
            fonts = [formats[text] for text in ("Bold  run", "Plain run", "Italic run")]
            assert [row.get("fontWeight") for row in fonts] == ["75", "50", "50"]
            assert [row.get("fontItalic") for row in fonts] == ["0", "0", "1"]
            compared = await call(
                gis,
                DIFF,
                {
                    "qpt_path": result["qpt_path"],
                    "reference_pdf_path": "glyphs.pdf",
                    "dpi": 144,
                    "output_name": "baseline-diff",
                },
            )
            assert compared["vector"]["matched"] == 3
            diff = json.loads((tmp_path / "outputs/baseline-diff/diff.json").read_text())
            for row in diff["vector"]["changes"]:
                assert row.get("baseline_delta_mm", 0) < 0.15
                assert not row.get("text_changed")

    asyncio.run(verify())


def test_nested_clipped_swatches(commands, tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    render = qgis_available()
    if render:
        monkeypatch.setenv("MCP_CAD_QGIS_PYTHON", QGIS_PYTHON)
    pdf = Canvas(str(tmp_path / "swatches.pdf"), pagesize=(180, 160), invariant=True)
    pdf.beginForm("swatch", 0, 0, 50, 50)
    pdf.setFillColorRGB(1, 0, 0)
    pdf.rect(0, 0, 20, 12, stroke=0, fill=1)
    pdf.setFillColorRGB(0, 0, 1)
    pdf.rect(20, 0, 20, 12, stroke=0, fill=1)
    pdf.endForm()
    pdf.beginForm("legend", 0, 0, 80, 60)
    pdf.translate(5, 3)
    pdf.doForm("swatch")
    pdf.endForm()
    pdf.translate(30, 40)
    path = pdf.beginPath()
    path.rect(10, 2, 28, 16)
    pdf.clipPath(path, stroke=0, fill=0)
    pdf.addLiteral("/OC << /Type /OCG /Name (SyntheticLegend) >> BDC")
    pdf.doForm("legend")
    pdf.addLiteral("EMC")
    pdf.save()

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            result = await call(gis, INSPECT, {"pdf_path": "swatches.pdf"})
            layout = result["layout"]
            red, blue = layout["pages"][0]["items"]
            for item, box, color, locator in (
                (red, [40, 105, 15, 12], [1, 0, 0], [1, 1, 1]),
                (blue, [55, 105, 13, 12], [0, 0, 1], [1, 1, 2]),
            ):
                assert item["type"] == "swatch"
                assert item["box_mm"] == pytest.approx([coord * MM for coord in box])
                assert item["fill"]["components"] == color
                assert item["layer_roles"] == ["SyntheticLegend"]
                assert item["evidence"][0]["value"] == ["SyntheticLegend"]
                assert item["provenance"]["locator"]["object_path"] == locator
                assert any(
                    row["target_id"] == item["id"] and row["code"] == "rectangular_clip_applied"
                    for row in layout["diagnostics"]
                )

            if render:
                converted = await call(
                    gis, CONVERT, {"pdf_path": "swatches.pdf", "output_name": "swatches"}
                )
                diff = await call(
                    gis,
                    DIFF,
                    {
                        "reference_pdf_path": "swatches.pdf",
                        "qpt_path": converted["qpt_path"],
                        "output_name": "swatch-diff",
                        "regions": [
                            {"id": "red", "box_mm": [43 * MM, 108 * MM, 7 * MM, 5 * MM]},
                            {"id": "blue", "box_mm": [58 * MM, 108 * MM, 7 * MM, 5 * MM]},
                        ],
                    },
                )
                assert diff["vector"]["matched"] == 2
                for region in diff["pixel"]["regions"]:
                    assert region["ink_pixels"] == region["compared_pixels"] > 0
                    assert region["changed_pixels"] == 0
                details = json.loads((tmp_path / "outputs/swatch-diff/diff.json").read_text())
                clipped = {
                    row["target_id"]
                    for row in details["vector"]["reference_diagnostics"]
                    if row["code"] == "rectangular_clip_applied"
                }
                assert clipped == {red["id"], blue["id"]}

    asyncio.run(verify())


@pytest.mark.parametrize("fill", [False, True], ids=["frame", "swatch"])
@pytest.mark.parametrize("large_sheet", [False, True], ids=["small-sheet", "a0"])
def test_nested_matching_clip_preserves_stroke(commands, tmp_path, monkeypatch, fill, large_sheet):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    page_size = landscape(A0) if large_sheet else (180, 160)
    form_width = 11000 if large_sheet else 100
    page_scale = 0.24 if large_sheet else 1
    pdf = Canvas(str(tmp_path / "matching.pdf"), pagesize=page_size, invariant=True)
    pdf.beginForm("rectangle", 0, 0, form_width, 60)
    # Large form coordinates amplify rounding before the page transform is applied.
    pdf.translate(10000.3 if large_sheet else 5.3, 10.2)
    pdf.scale(1.13, 1.13)
    pdf.saveState()
    path = pdf.beginPath()
    path.rect(0, 0, 20, 12)
    pdf.clipPath(path, stroke=0, fill=0)
    pdf.rect(0, 0, 20, 12, stroke=1, fill=fill)
    pdf.restoreState()
    if not fill:
        pdf.line(10, 0, 10, 12)
    pdf.endForm()
    pdf.beginForm("legend", 0, 0, form_width, 100)
    pdf.translate(8.7, 9.1)
    pdf.scale(0.9, 0.9)
    pdf.doForm("rectangle")
    pdf.endForm()
    pdf.translate(30.4, 40.2)
    pdf.scale(page_scale, page_scale)
    pdf.doForm("legend")
    pdf.save()

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            result = await call(gis, INSPECT, {"pdf_path": "matching.pdf"})
            layout = result["layout"]
            page = layout["pages"][0]
            assert page["size_mm"] == pytest.approx([dimension * MM for dimension in page_size])
            assert not {
                "unsupported_clip",
                "unsupported_clip_stroke",
                "rectangular_clip_applied",
                "crop_clipped_object",
            }.intersection(row["code"] for row in layout["diagnostics"])
            items = page["items"]
            if not fill:
                assert sum(item["type"] == "cell" for item in items) == 2
            (rectangle,) = [item for item in items if item["type"] not in {"line", "cell"}]
            assert rectangle["type"] == ("swatch" if fill else "frame")
            assert rectangle["stroke"]["width_mm"] == pytest.approx(1.13 * 0.9 * page_scale * MM)
            assert ("fill" in rectangle) is fill

    asyncio.run(verify())


@pytest.mark.parametrize("clip_left, visible", [(10.16801, True), (11, False)])
def test_nested_rectangular_clip_on_label(commands, tmp_path, monkeypatch, clip_left, visible):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    pdf = Canvas(str(tmp_path / "label.pdf"), pagesize=(180, 160), invariant=True)
    pdf.beginForm("label", 0, 0, 60, 60)
    # Helvetica's A starts at x=10.168 pt for this font size and text origin.
    path = pdf.beginPath()
    path.rect(clip_left, 20, 20, 30)
    pdf.clipPath(path, stroke=0, fill=0)
    pdf.drawString(10, 30, "A")
    pdf.endForm()
    pdf.beginForm("legend", 0, 0, 80, 80)
    pdf.translate(5.3, 10.2)
    pdf.scale(1.13, 1.13)
    pdf.doForm("label")
    pdf.endForm()
    pdf.translate(30.4, 40.2)
    pdf.doForm("legend")
    pdf.save()

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            result = await call(gis, INSPECT, {"pdf_path": "label.pdf"})
            layout = result["layout"]
            assert [item["text"]["literal"] for item in layout["pages"][0]["items"]] == (
                ["A"] if visible else []
            )
            unsupported = any(row["code"] == "unsupported_clip" for row in layout["diagnostics"])
            assert unsupported is (not visible)

    asyncio.run(verify())


def test_text_clip_omits_clipped_path(commands, tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    pdf = Canvas(str(tmp_path / "text-clip.pdf"), pagesize=(100, 100), invariant=True)
    pdf.saveState()
    text = pdf.beginText(10, 10)
    text.setFont("Helvetica", 20)
    text.setTextRenderMode(7)
    text.textOut("A")
    pdf.drawText(text)
    pdf.setFillColorRGB(1, 0, 0)
    pdf.rect(0, 0, 50, 50, stroke=0, fill=1)
    pdf.restoreState()
    pdf.rect(65, 65, 10, 10, stroke=0, fill=1)
    pdf.save()

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            result = await call(gis, INSPECT, {"pdf_path": "text-clip.pdf"})
            layout = result["layout"]
            (swatch,) = [item for item in layout["pages"][0]["items"] if item["type"] == "swatch"]
            assert swatch["box_mm"] == pytest.approx([65 * MM, 25 * MM, 10 * MM, 10 * MM])
            assert any(row["code"] == "unsupported_clip" for row in layout["diagnostics"])

    asyncio.run(verify())


def test_descriptor_weight_with_style_word_in_family(commands, tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    pdf = Canvas(str(tmp_path / "base.pdf"), pagesize=(100, 100), invariant=True)
    pdf.drawString(10, 50, "A")
    pdf.save()
    writer = PdfWriter(clone_from=PdfReader(tmp_path / "base.pdf"))
    font = writer.pages[0]["/Resources"]["/Font"]["/F1"]
    name = NameObject("/Blackbird")
    font[NameObject("/BaseFont")] = name
    font[NameObject("/FontDescriptor")] = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/FontDescriptor"),
                NameObject("/FontName"): name,
                NameObject("/FontWeight"): NumberObject(450),
                NameObject("/Flags"): NumberObject(32),
                NameObject("/FontBBox"): ArrayObject([NumberObject(x) for x in (0, 0, 700, 800)]),
                NameObject("/Ascent"): NumberObject(800),
                NameObject("/Descent"): NumberObject(-200),
                NameObject("/CapHeight"): NumberObject(700),
                NameObject("/ItalicAngle"): NumberObject(0),
                NameObject("/StemV"): NumberObject(80),
            }
        )
    )
    font[NameObject("/FirstChar")] = NumberObject(65)
    font[NameObject("/LastChar")] = NumberObject(65)
    font[NameObject("/Widths")] = ArrayObject([NumberObject(650)])
    writer.write(tmp_path / "descriptor.pdf")

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            result = await call(gis, INSPECT, {"pdf_path": "descriptor.pdf"})
            (label,) = result["layout"]["pages"][0]["items"]
            assert label["text"]["weight"] == 450

    asyncio.run(verify())


def test_atomic_reversible_batch_edit(commands, tmp_path, layout_worker):
    pdf = Canvas(str(tmp_path / "two.pdf"), pagesize=(144, 144), invariant=True)
    pdf.drawString(20, 100, "One")
    pdf.drawString(20, 70, "Two")
    pdf.save()

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            inspected = await call(gis, INSPECT, {"pdf_path": "two.pdf"})
            (tmp_path / "neutral.json").write_text(json.dumps(inspected["layout"]))
            base = await call(gis, CONVERT, {"layout_path": "neutral.json", "output_name": "base"})
            listing = await call(gis, LIST, {"qpt_path": base["qpt_path"]})
            edits = [
                {"element_id": item["id"], "box_mm": [x, y + 1, width, height]}
                for item in listing["items"]
                for x, y, width, height in [item["box_mm"]]
            ]
            args = {
                "qpt_path": base["qpt_path"],
                "expected_sha256": listing["qpt_sha256"],
                "edits": edits,
                "output_name": "batch",
            }
            await call(gis, ADJUST, {**args, "expected_sha256": "0" * 64}, "stale_layout_revision")
            await call(gis, ADJUST, {**args, "edits": [edits[0], edits[0]]}, "invalid_input")
            await call(
                gis,
                ADJUST,
                {**args, "edits": [edits[0], {**edits[1], "box_mm": [1000, 0, 4, 4]}]},
                "layout_element_out_of_bounds",
            )
            assert not (tmp_path / "outputs/batch").exists()
            replies = await asyncio.gather(*(gis.call_tool(ADJUST, args) for _ in range(2)))
            assert sorted(reply.isError for reply in replies) == [False, True]
            successful = next(reply for reply in replies if not reply.isError)
            failed = next(reply for reply in replies if reply.isError)
            assert result_envelope(failed, success=False)["error"]["code"] == "output_exists"
            revised = result_envelope(successful, success=True)["data"]
            patch_path = tmp_path / revised["patch_path"]
            assert {path.name for path in patch_path.parent.iterdir()} == {
                "layout.qpt",
                "patch.json",
                "parent.qpt",
            }
            published = await call(gis, LIST, {"qpt_path": revised["qpt_path"]})
            assert published["qpt_sha256"] == revised["qpt_sha256"]
            patch = json.loads(patch_path.read_text())
            assert (patch_path.parent / patch["parent_qpt"]).read_bytes() == (
                tmp_path / base["qpt_path"]
            ).read_bytes()
            assert patch["parent_sha256"] == listing["qpt_sha256"]
            assert patch["qpt_sha256"] == revised["qpt_sha256"]
            for item, edit in zip(revised["items"], edits, strict=True):
                assert item["id"] == edit["element_id"]
                assert item["box_mm"] == pytest.approx(edit["box_mm"], abs=1e-4)
            restored = await call(
                gis,
                ADJUST,
                {
                    "qpt_path": revised["qpt_path"],
                    "expected_sha256": patch["qpt_sha256"],
                    "edits": patch["reverse_edits"],
                    "output_name": "restored",
                },
            )
            for actual, expected in zip(restored["items"], listing["items"], strict=True):
                assert actual.pop("box_mm") == pytest.approx(expected.pop("box_mm"), abs=1e-4)
                assert actual == expected
            assert (await call(gis, LIST, {"qpt_path": base["qpt_path"]}))["qpt_sha256"] == listing[
                "qpt_sha256"
            ]

    asyncio.run(verify())
