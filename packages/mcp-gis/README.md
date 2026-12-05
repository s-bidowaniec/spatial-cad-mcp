# GIS server

The tool index and workspace setup are in the [agent guide](../../docs/agent-guide.md).

## PDF drawings

`gis_pdf_extract` reads one selected page of a vector PDF. Use the same operation
from the command line with `mcp-gis pdf-extract`. Both require a workspace-relative
PDF path, `MCP_CAD_WORKSPACE_ROOT`, and the [optional PDF worker](../../docs/layout-template.md#run-the-inspector).

```sh
mcp-gis pdf-extract section.pdf --page 1 --scale 20 100 120 100 5
```

Pass the same settings to MCP.

```json
{
  "pdf_path": "section.pdf",
  "page": 1,
  "scale": {"page_points_mm": [[20, 100], [120, 100]], "real_distance_m": 5}
}
```

The success envelope includes `data.page` (one-based), `page_count`, `size_mm`
(`[width, height]`), totals by kind in `counts`, `diagnostic_counts`, optional
`scale`, and `items` in paint order. Use `meta.pagination.next_offset` to fetch
the next slice and compare `source_sha256` across calls to detect input changes.
`limit` defaults to 50 and is capped at 200. `offset` defaults to 0.
The CLI prints the envelope on stdout and exits nonzero on errors.

- Coordinates use the displayed page's top-left origin and millimetres. `box_mm`
  is `[x, y, width, height]`. Positive `rotation_deg` is clockwise on the page.
- Each `line`, `polyline`, `frame` or `path` carries a command sequence in `path`.
  `M` moves, `L` draws a segment, `C` draws a cubic Bézier (two controls followed
  by its endpoint), and `Z` closes the subpath. Each command carries `points_mm`.
  Stroke and fill colours use sRGB components and alpha in `[0, 1]`. Stroke width
  is `stroke.width_mm` when available. Frames are candidates inferred from
  individual stroked, unfilled, axis-aligned rectangular paths.
- Each `text` item includes decoded `text.literal` and `text.baseline_mm`.
  `layers` carries source PDF optional-content names when present.
- Scale uses one known real distance and two distinct points in the returned page
  coordinates. The example yields a `denominator` of 50 (1:50) and
  `meters_per_mm` of 0.05. Item coordinates remain in page millimetres.
  `scale` is null when omitted.

The worker supports machine-generated vector PDFs. It skips raster images and
reports omissions and approximations in `diagnostic_counts`, including complex
clipping and oversized paths. Crop-crossing paths can extend beyond the page bounds.
Limits include 32 MiB per PDF, 32 document pages, 2,000 objects per selected page,
1,024 segments per path and 2 MiB per reply. For an oversized reply, lower
`limit`. Drawing and layout inspection use the [same PDF dependencies](../../docs/layout-template.md#dependency-and-distribution-choice).
The CLI uses the workspace's existing [Clap dependency](https://github.com/clap-rs/clap#clap)
under MIT or Apache-2.0.

## PDF layouts

Use the read-only `gis_inspect_template` tool for printed appearance, geometry and
layout candidates. Use `gis_convert_template` to generate an editable QGIS template
bundle from the complete neutral layout. The [layout guide](../../docs/layout-template.md)
covers worker setup, font substitution, and portable assets. Use `gis_diff_template`
to reload a standalone QPT and compare it with a reference PDF, with optional
report and preview images. Use `gis_list_elements` and `gis_adjust_element` to
inspect an editable template, publish individual element edits as new revisions,
and compare each revision with the same reference.

## DXF conversion

Call `gis_summary` before `gis_gpkg_to_dxf` to inspect the feature tables. Provide a
relative `dataset_path` to a standalone GeoPackage and a new `output_name` ending in
`.dxf`. Close dataset writers and checkpoint any pending writes before conversion.
The `layer_field` argument defaults to `layer`. If the column or its value is missing
or empty, the feature table name becomes the DXF layer name.

Points become DXF POINT entities. Lines and polygon boundaries become 3D POLYLINE entities.
DXF extended data links each polygon's boundaries so that
[`dxf_to_gpkg`](../mcp-dxf/README.md) can reconstruct the exterior and holes. Multipart
features and geometry collections become individual parts. Empty geometries are counted
and skipped. Existing XYZ values are preserved, and XY coordinates receive Z=0. CRS and
measure values are omitted from the drawing. Assign the source CRS when converting the
DXF back to GeoPackage.

The file is published under `outputs/` in the workspace. Use `dxf_summary` to inspect
the drawing.

## Administrative and cadastral locations

`gis_admin_lookup` and `gis_cadastre_lookup` accept a GeoJSON geometry and its
integer EPSG code. For example, the following arguments look up Weißenfels.

```json
{"geometry":{"type":"Point","coordinates":[705400,5676900]},"crs":25832}
```

Use XY order (longitude, latitude for geographic CRS). Geocentric input requires
XYZ. Intersections use the horizontal geometry after reprojection. The tools use GDAL with
PROJ and GEOS to reproject and intersect points, lines and polygons. MultiLineString
and MultiPolygon are supported. Set `country` to `DE` or `PL` to restrict the search.
With automatic detection, any supported country intersecting the input is reported.
Each enabled country is confirmed against its first-level administrative boundaries.

- `level1`, `level2` and `level3` contain native names and identifiers for
  Land/województwo, Kreis/powiat and Gemeinde/gmina. German units also carry AGS
  and ARS. Point matches have a share of 1, including on shared boundaries.
  Line shares are the fraction of total length and polygon shares are the fraction
  of total area in the provider's projected CRS. Boundary-only touches are
  included and can have zero share.
- `parcels` contains native cadastral district (Gemarkung/obręb) and parcel
  (Flurstück/działka) names and IDs, plus Flur where the German source supplies it.
  For example, Sachsen's ALKIS records can omit Flur. German states without a
  configured cadastral service appear in `unavailable_states`.
- `sources` records attribution, terms, retrieval date and available source dates.
  BKG source date is the edition listed on the WFS product page. Feature dates
  have provider-specific meanings and are preserved as supplied.
- Administrative results paginate across levels 1, 2 and 3 in that order, then by
  country and native ID. Cadastral results paginate parcels by country and parcel
  ID and retain the administrative context on each page. Pagination fields are
  `limit` (50 by default, up to 200) and `offset`.

The [country and state provider registry](location-providers.toml) ships in the
binary. Update the TOML and rebuild to change a provider. Germany uses BKG
VG250 and the owner-free ALKIS WFS for Sachsen and Sachsen-Anhalt. Poland uses
GUGiK PRG for administrative boundaries, ULDK for point parcels and the aggregate
EGiB WFS for line and polygon parcels. VG250 boundaries are generalized at
1:250,000, so administrative and cadastral boundaries can differ.

Requests send a bounded spatial filter to the configured public WFS or a point to ULDK.
Bounding boxes can span up to 100 km per side for administrative queries or 5 km
per side for cadastral queries. The tools reject a WFS response at the 500-candidate
cap or when the provider reports additional candidates. Use a smaller geometry
after `E_RESOURCE_LIMIT`. HTTP responses use a five-minute in-process cache and
requests to each host start at least 500 ms apart. Network, provider and unusable
response failures return retryable `E_EXTERNAL`.

Building the GIS server requires GDAL 3.4+ with PROJ and GEOS (on Ubuntu,
`libgdal-dev`). Offline tests run by default. To run public-provider smoke tests,
use `MCP_CAD_LIVE_TESTS=1 uv run pytest -m live`.

## LAS and LAZ point clouds

Install the optional worker with `uv sync --locked --all-packages`. Start `mcp-gis`
with `MCP_CAD_WORKSPACE_ROOT` set and set `MCP_CAD_LAS_PYTHON` to the Python executable
that has `mcp-gis-las` installed. It defaults to `python3` on PATH. The worker uses
laspy with the single-threaded lazrs backend.

| MCP tool | CLI command | Result |
| --- | --- | --- |
| `gis_las_inspect` | `mcp-gis las-inspect source.laz` | Version, point format, exact stored and effective counts, dimensions, scale, offset, header bounds and CRS |
| `gis_las_summary` | `mcp-gis las-summary source.laz --chunk-size 50000` | Decoded count, scaled XYZ bounds, classification and return-number histograms |
| `gis_las_repair_header` | `mcp-gis las-repair-header legacy.las fixed.las --chunk-size 50000` | New `outputs/fixed.las`, before/after counts and versions, and the number of byte-verified records |

All tools take `las_path` relative to the workspace root. Summary and repair take an
optional `chunk_size` (default 100,000 points, with a 16 MiB cap per decoded chunk).
Repair also requires a new plain `.las` filename as `output_name`. The CLI uses the
same JSON envelope and exits with 0 for success, 1 for operation errors and 2 for
workspace setup or argument errors.

Inspect validates the header and declared byte ranges without decoding points. CRS metadata
includes the original WKT and GeoTIFF projection payloads as base64, the decoded WKT, and an
EPSG code when PROJ can identify one. LAS 1.4 uses the 64-bit extended count, including with
legacy point formats. LAS 1.0–1.3 use the 32-bit count. LAZ inspection validates the LASzip
chunk table and the per-chunk counts where layered LAZ stores them. The decodable count in
older fixed-size LAZ uses the header for the final chunk's length. Run summary to decode the
entire point stream. The reader caps the VLR and EVLR regions and encoded LAZ chunk table at
16 MiB each, the chunk table at two million entries, a layered LAZ chunk at 64 MiB, and the
inspection response at 2 MiB.

For a saturated legacy count in uncompressed LAS, the reader derives the count from the
exact file size after subtracting the point-data offset, provided the remaining bytes form
whole point records and there is no internal waveform payload. Repair rewrites the count,
return counts and bounds in a staged copy, promotes LAS 1.1–1.3 to 1.4 if the count needs
64 bits, and compares every packed record after reopening both files. Projection records,
point format and the coordinate transform are also checked before atomic publication.
An existing destination returns `output_exists`. Repair refuses LAZ, files with waveform
payloads, and LAS 1.0 repairs that would require version promotion
(`las_repair_unsupported`). A valid count that needs no recovery returns
`las_repair_not_needed`. Unexpected extra records return `las_count_mismatch`; partial records
or a conflicting point record layout return `las_record_length_mismatch`. Truncated headers,
out-of-file offsets and missing whole records return `truncated_las`. An unusable compressed
stream or chunk table returns `invalid_laz_data`; a failed read-back comparison returns
`las_verification_failed`.

### Python point streaming

Python consumers can read all attributes through the same validated reader. Each chunk
is a laspy scale-aware record with scaled `x`, `y`, `z`, packed fields, and extra
dimensions. For LAS 1.0 the classification byte is available as
`points.array["raw_classification"]`, and the summary uses that byte directly.

```python
from pathlib import Path

from mcp_gis_las.reader import open_cloud

with Path("source.laz").open("rb") as source, open_cloud(source) as cloud:
    print(cloud.header.point_count)
    for points in cloud.chunks(chunk_size=50_000):
        print(len(points), points.x.min(), points.intensity.max())
```
