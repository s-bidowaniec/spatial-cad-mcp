"""Qualify neutral layout inspection with PDFs generated entirely in the test."""

import asyncio
import hashlib
import sys
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
)
from reportlab.pdfgen.canvas import Canvas

from .test_stdio import call, connect

TOOL = "gis_inspect_template"
MM = 25.4 / 72
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def pdf_layout(tmp_path):
    png = tmp_path / "patch.png"
    Image.new("RGB", (4, 3), (40, 100, 160)).save(png)
    source = tmp_path / "layout.pdf"
    pdf = Canvas(str(source), pagesize=(360, 240), invariant=True)
    pdf.setLineWidth(0.8)
    pdf.rect(20, 20, 120, 60)
    pdf.line(20, 50, 140, 50)
    pdf.line(80, 20, 80, 80)
    for x, color in [(200, (1, 0, 0)), (220, (0, 0, 1))]:
        pdf.setFillColorRGB(*color)
        pdf.rect(x, 30, 12, 8, stroke=0, fill=1)
    pdf.setFillColorRGB(0, 0, 0)
    pdf.saveState()
    pdf.translate(180, 90)
    pdf.rotate(90)
    pdf.drawString(0, 0, "Sample")
    pdf.restoreState()
    pdf.drawImage(str(png), 280, 40, width=20, height=15)
    pdf.beginForm("test-form")
    pdf.circle(310, 120, 10)
    pdf.endForm()
    pdf.doForm("test-form")
    pdf.linkURL("https://example.invalid/", (0, 0, 12, 12))
    pdf.showPage()
    pdf.setPageRotation(90)
    pdf.setCropBox((20, 30, 220, 330))
    pdf.line(40, 50, 100, 50)
    pdf.line(0, 0, 10, 0)
    pdf.showPage()
    pdf.setPageRotation(0)
    pdf.setCropBox((0, 0, 360, 240))
    pdf.showPage()
    pdf.save()
    return source


def test_inspect_generated_pdf(commands, tmp_path, pdf_layout, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            assert TOOL in {tool.name for tool in (await gis.list_tools()).tools}
            args = {"pdf_path": pdf_layout.name}
            data = await call(gis, TOOL, args)
            assert data == await call(gis, TOOL, args)
            layout = data["layout"]
            import json

            from jsonschema import Draft202012Validator

            schema = json.loads((ROOT / "schemas/layout-template.v1.schema.json").read_text())
            Draft202012Validator.check_schema(schema)
            Draft202012Validator(schema).validate(layout)
            assert layout["schema_version"] == "layout-template/1"
            (source,) = layout["sources"]
            assert source["sha256"] == hashlib.sha256(pdf_layout.read_bytes()).hexdigest()
            assert source["path"] == pdf_layout.name
            (page,) = layout["pages"]
            assert page["size_mm"] == pytest.approx([360 * MM, 240 * MM])
            assert page["origin"] == "top_left"
            assert 0 < page["visible_ink_fraction"] < 1
            items = page["items"]
            assert len({item["id"] for item in items}) == len(items)
            assert all(item["provenance"]["source_id"] == source["id"] for item in items)
            assert [item["z_order"] for item in items] == sorted(i["z_order"] for i in items)
            (frame,) = [item for item in items if item["type"] == "frame"]
            assert frame["stroke"]["width_mm"] == pytest.approx(0.8 * MM)
            cells = [item for item in items if item["type"] == "cell"]
            assert len(cells) == 4
            assert cells[0]["box_mm"] == pytest.approx([20 * MM, 160 * MM, 60 * MM, 30 * MM])
            assert cells[0]["provenance"]["status"] == "inferred"
            (label,) = [item for item in items if item["type"] == "label"]
            assert label["text"]["literal"] == "Sample"
            assert label["text"]["baseline_mm"] == pytest.approx([180 * MM, 150 * MM])
            assert label["rotation_deg"] == pytest.approx(-90)
            assert label["text"]["size_pt"] == pytest.approx(12)
            assert label["text"]["font"]
            assert [i["fill"]["components"] for i in items if i["type"] == "swatch"] == [
                [1, 0, 0],
                [0, 0, 1],
            ]
            (asset,) = layout["assets"]
            (picture,) = [item for item in items if item["type"] == "picture"]
            assert picture["asset_id"] == asset["id"]
            assert picture["box_mm"] == pytest.approx([280 * MM, 185 * MM, 20 * MM, 15 * MM])
            assert len(asset["sha256"]) == 64
            assert any(d["code"] == "unsupported_annotation" for d in layout["diagnostics"])
            (form_path,) = [
                item for item in items if "object_path" in item["provenance"]["locator"]
            ]
            assert form_path["type"] == "path"
            assert form_path["box_mm"] == pytest.approx([300 * MM, 110 * MM, 20 * MM, 20 * MM])
            assert form_path["provenance"]["locator"]["object_path"] == [8, 1]
            assert sum(command["op"] == "C" for command in form_path["path"]) == 4
            assert any(d["code"] == "inferred_cell" for d in layout["diagnostics"])

            subset = await call(gis, TOOL, {**args, "limit": 1, "offset": 1})
            assert subset["layout"]["pages"][0]["items"] == items[1:2]
            assert subset["next_offset"] == 2
            assert subset["item_count"] == len(items)
            zero = await call(gis, TOOL, {**args, "page": 3})
            assert zero["layout"]["pages"][0]["visible_ink_fraction"] == 0
            rotated = await call(gis, TOOL, {**args, "page": 2})
            (page,) = rotated["layout"]["pages"]
            assert page["source_box"]["rotation_deg"] == 90
            assert page["source_box"]["crop_box_pt"] == [20, 30, 220, 330]
            assert page["size_mm"] == pytest.approx([300 * MM, 200 * MM])
            (line,) = page["items"]
            assert line["box_mm"] == pytest.approx([20 * MM, 20 * MM, 0, 60 * MM])
            assert set(tmp_path.iterdir()) == {pdf_layout, tmp_path / "patch.png"}

    asyncio.run(verify())


def test_inspect_pdf_error_envelopes(commands, tmp_path, pdf_layout, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    pdf_layout.rename(workspace / pdf_layout.name)
    (workspace / "broken.pdf").write_bytes(b"%PDF-1.4\nbroken object")
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF-1.4\nbroken object")
    (workspace / "escape.pdf").symlink_to(outside)
    oversized = workspace / "large.pdf"
    with oversized.open("wb") as stream:
        stream.truncate(33 * 1024 * 1024)

    async def verify():
        async with connect(commands, "mcp-gis", workspace) as gis:
            await call(gis, TOOL, {"pdf_path": "broken.pdf"}, "cannot_open_pdf")
            await call(gis, TOOL, {"pdf_path": "large.pdf"}, "pdf_limit_exceeded")
            await call(gis, TOOL, {"pdf_path": "escape.pdf"}, "path_outside_workspace")
            await call(gis, TOOL, {"pdf_path": "../escape.pdf"}, "path_traversal")
            await call(gis, TOOL, {"pdf_path": pdf_layout.name, "page": 4}, "invalid_input")

    asyncio.run(verify())


def test_non_default_pdf_user_unit(commands, tmp_path, pdf_layout, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    writer = PdfWriter(clone_from=pdf_layout)
    writer.pages[1][NameObject("/UserUnit")] = FloatObject(2.5)
    source = tmp_path / "scaled.pdf"
    writer.write(source)

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            data = await call(gis, TOOL, {"pdf_path": source.name, "page": 2})
            (page,) = data["layout"]["pages"]
            assert page["source_box"]["user_unit"] == 2.5
            assert page["size_mm"] == pytest.approx([750 * MM, 500 * MM])
            (line,) = page["items"]
            assert line["box_mm"] == pytest.approx([50 * MM, 50 * MM, 0, 150 * MM])

    asyncio.run(verify())


def test_inspect_type3_font(commands, tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_CAD_PDF_PYTHON", sys.executable)
    writer = PdfWriter()
    page = writer.add_blank_page(width=100, height=100)

    # Encode A as a rectangle painted by a Type 3 glyph program.
    glyph = DecodedStreamObject()
    glyph.set_data(b"600 0 0 0 500 700 d1 0 0 500 700 re f")
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type3"),
            NameObject("/FontBBox"): ArrayObject(map(NumberObject, (0, 0, 500, 700))),
            NameObject("/FontMatrix"): ArrayObject(map(FloatObject, (0.001, 0, 0, 0.001, 0, 0))),
            NameObject("/CharProcs"): DictionaryObject(
                {NameObject("/A"): writer._add_object(glyph)}
            ),
            NameObject("/Encoding"): DictionaryObject(
                {NameObject("/Differences"): ArrayObject([NumberObject(65), NameObject("/A")])}
            ),
            NameObject("/FirstChar"): NumberObject(65),
            NameObject("/LastChar"): NumberObject(65),
            NameObject("/Widths"): ArrayObject([NumberObject(600)]),
            NameObject("/Resources"): DictionaryObject(),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    contents = DecodedStreamObject()
    contents.set_data(b"BT /F1 24 Tf 20 20 Td (A) Tj ET")
    page.replace_contents(contents)
    source = tmp_path / "type3.pdf"
    writer.write(source)

    async def verify():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            data = await call(gis, TOOL, {"pdf_path": source.name})
            (page,) = data["layout"]["pages"]
            assert page["visible_ink_fraction"] > 0
            (label,) = page["items"]
            assert label["type"] == "label"
            assert label["text"]["literal"] == "A"
            (warning,) = [
                diagnostic
                for diagnostic in data["layout"]["diagnostics"]
                if diagnostic["code"] == "unsupported_font"
            ]
            assert warning["provenance"]["status"] == "unsupported"
            assert warning["provenance"]["locator"] == {"page": 1, "object_index": 1}

    asyncio.run(verify())
