# GIS server

The tool index and workspace setup are in the [agent guide](../../docs/agent-guide.md).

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
