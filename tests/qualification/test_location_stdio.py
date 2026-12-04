"""Qualify location tools over MCP with optional public-provider smoke tests."""

import asyncio
import os

import pytest

from .test_stdio import connect, result_envelope

ADMIN = "gis_admin_lookup"
CADASTRE = "gis_cadastre_lookup"


def test_location_tools_reject_invalid_geometry(commands, tmp_path):
    async def workflow():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            tools = {tool.name: tool for tool in (await gis.list_tools()).tools}
            for name in (ADMIN, CADASTRE):
                assert set(tools[name].inputSchema["required"]) == {"geometry", "crs"}
                result = await gis.call_tool(
                    name, {"geometry": {"type": "FeatureCollection", "features": []}, "crs": 4326}
                )
                assert result_envelope(result, success=False)["error"]["code"] == "invalid_input"

    asyncio.run(workflow())


@pytest.mark.live
@pytest.mark.skipif(
    os.environ.get("MCP_CAD_LIVE_TESTS") != "1", reason="public services are opt-in"
)
@pytest.mark.parametrize(
    ("country", "crs", "geometry", "tool", "field", "identifier"),
    [
        (
            "DE",
            25832,
            {"type": "Point", "coordinates": [705400, 5676900]},
            ADMIN,
            "level3",
            "15084550",
        ),
        (
            "DE",
            25832,
            {"type": "LineString", "coordinates": [[705400, 5676900], [705402, 5676900]]},
            ADMIN,
            "level3",
            "15084550",
        ),
        (
            "DE",
            25832,
            {"type": "Point", "coordinates": [705400, 5676900]},
            CADASTRE,
            "parcels",
            None,
        ),
        (
            "DE",
            4326,
            {"type": "Point", "coordinates": [13.7373, 51.0504]},
            CADASTRE,
            "parcels",
            None,
        ),
        (
            "PL",
            4326,
            {"type": "Point", "coordinates": [21.0122, 52.2297]},
            CADASTRE,
            "parcels",
            "146510_8.0502.1/3",
        ),
        (
            "PL",
            2180,
            {"type": "LineString", "coordinates": [[637382, 486757], [637383, 486757]]},
            CADASTRE,
            "parcels",
            "146510_8.0502.1/3",
        ),
    ],
)
def test_public_location_providers(
    commands, tmp_path, *, country, crs, geometry, tool, field, identifier
):
    async def workflow():
        async with connect(commands, "mcp-gis", tmp_path) as gis:
            result = await gis.call_tool(
                tool, {"geometry": geometry, "crs": crs, "country": country}
            )
            data = result_envelope(result, success=True)["data"]
            assert data["countries"] == [country]
            assert data[field]
            if field == "level3":
                assert any(
                    unit["ags"] == identifier and unit["native"]["name"] == "Weißenfels"
                    for unit in data[field]
                )
                assert data["level2"][0]["native"]["name"] == "Burgenlandkreis"
            elif identifier is not None:
                assert any(parcel["parcel"]["id"] == identifier for parcel in data[field])

    asyncio.run(workflow())
