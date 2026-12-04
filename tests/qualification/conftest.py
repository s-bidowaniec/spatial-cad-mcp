"""Shared binary discovery for the stdio qualification suite."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image
from reportlab.pdfgen.canvas import Canvas

ROOT = Path(__file__).resolve().parents[2]
RUST_SERVERS = ("mcp-dxf", "mcp-gis", "mcp-hdm", "mcp-mesh")


@pytest.fixture(scope="session")
def commands() -> dict[str, list[str]]:
    cargo = shutil.which("cargo")
    assert cargo is not None, "Rust qualification requires cargo"
    build = subprocess.run(  # noqa: S603 - resolved cargo executable and fixed arguments
        [
            cargo,
            "build",
            "--locked",
            "--message-format=json",
            *(arg for name in RUST_SERVERS for arg in ("--bin", name)),
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        text=True,
        check=True,
        timeout=600,
    )
    rust_commands = {
        item["target"]["name"]: [item["executable"]]
        for item in map(json.loads, build.stdout.splitlines())
        if item["reason"] == "compiler-artifact" and item["executable"]
    }
    assert rust_commands.keys() == set(RUST_SERVERS)
    return {"mcp-ifc": [sys.executable, "-m", "mcp_ifc.server"], **rust_commands}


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
