# PDF layout inspection, QGIS conversion and visual comparison

Use `gis_inspect_template` to inventory the printed appearance of a PDF. The tool
returns a slice of the neutral [layout-template/1 schema](../schemas/layout-template.v1.schema.json).
A successful response contains the source hash, page count, selected page geometry,
item count, diagnostics and the requested slice of items.

## Run the inspector

Install the optional worker with `uv sync --locked --all-packages` from the repository root.
Set `MCP_CAD_PDF_PYTHON` for the GIS server to the absolute path of the Python executable in
that environment, such as `.venv/bin/python` resolved to an absolute path. The default is
`python3` on the server's PATH. The other GIS tools can run without the worker.
The worker uses Unix process limits and is qualified on Linux.

```json
{"pdf_path": "layouts/sample.pdf", "page": 1, "limit": 50, "offset": 0}
```

The PDF path is relative to `MCP_CAD_WORKSPACE_ROOT`. Increment the one-based `page`
up to `data.page_count`. Continue within a page using `data.next_offset` until it
is null. The default item limit is 50 and the cap is 200. The same source bytes and
worker versions give stable item IDs, order and pagination. Each call parses the
selected page again. Use the source hash to detect changes across calls.

The native worker receives the validated PDF as a byte stream. It reads no attachment
or external file referenced by the PDF, starts no PDF actions and makes no service
requests. The inspector writes no files. The worker caps a document at 32 MiB and 32
pages, a selected page at 2,000 source objects and 64 embedded images, and each
image at 8 MiB of raw stream data and 16 million pixels. Two workers can run at a
time. The server caps each worker's elapsed time at 20 seconds and its JSON at 2 MiB.
Use `cannot_open_pdf` for malformed or password-protected input,
`pdf_limit_exceeded` for resource limits, `pdf_worker_unavailable` for worker
startup or protocol failures, and retry `pdf_worker_busy` after another call finishes.

## Interpret the layout

- Page coordinates and absolute path commands are in millimetres from the displayed
  page's top left. The displayed extent is the intersection of CropBox and MediaBox
  after page rotation. Source boxes retain PDF coordinate values in default units of
  1/72 inch, before `user_unit` and rotation. Positive item angles turn clockwise.
- Item boxes are axis-aligned. Text baselines are anchored at the run's source
  origin. Adjacent glyphs with compatible baselines, paint and font traits are
  assembled into editable runs. Grouped records keep the original object IDs in
  `source_item_ids`. Font weight and italic style come from the PDF descriptor
  and standard font names where available. Paint colors are display sRGB
  and alpha reported by PDFium. Stroke widths use millimetres. A zero width denotes
  a PDF hairline. Ink fraction measures rendered grayscale pixels below 250 out of
  255 on white, with a longest raster edge of about 1,024 pixels and annotations disabled.
- Outlined rectangles and small filled rectangles are frame and swatch candidates.
  The inspector nodes straight horizontal and vertical rules and proposes rectangular
  cells that share a ruled edge. Inferred records carry diagnostics and need review.
  Nested Form XObjects inherit transforms, rectangular clip paths and observed
  optional-content group names. Filled rectangles are trimmed to the visible
  intersection and retain their source locator in the clipping diagnostic.
  Nonrectangular clip paths, clipped strokes, annotations and dash patterns can
  reduce the editable inventory. Review diagnostics alongside the rendered appearance.
- Each picture references a page-local embedded asset with a hash of the raw PDF
  image stream. Its provenance identifies the PDF object for conversion.
  PDF inspection leaves layer renderer styles empty.
- Order is PDF object paint order followed by derived cells, which do not add ink.
  Source locators use one-based page and top-level object indices. Nested
  objects also carry `object_path`, the one-based indices from the page to
  the leaf. Item IDs and
  references are local to the layout. Item slices carry their associated assets and
  diagnostics. The first slice also includes a bounded sample of diagnostics for
  omitted objects. When collecting a page, join items by ID and deduplicate
  repeated page diagnostics.
- Missing fields have no value. Use `unset` provenance and a null evidence value
  for explicit unsets, and `inferred` provenance with a diagnostic for inferred
  values. Field-level evidence can retain competing values from distinct sources.

## Generate an editable QGIS template

Install the PDF worker as above and install PyQGIS for the system Python. The
converter was qualified on Linux with QGIS 3.44. The GIS server uses
`MCP_CAD_QGIS_PYTHON` for the headless interpreter and defaults to the system Python
at `/usr/bin/python3`.

Pass a workspace-relative `pdf_path` to extract and convert the full selected PDF
page. `page` is one-based and defaults to 1. This route includes all the page's
extracted items, assets and diagnostics without collecting inspection slices.
Pass `layout_path` instead to convert a complete neutral JSON document, for
example after editing measurements or assembling several pages. Keep the
referenced sources at their workspace-relative paths with their original bytes
so the worker can verify source and image hashes.

```json
{
  "pdf_path": "layouts/sample.pdf",
  "page": 1,
  "output_name": "sample-qgis",
  "font_substitutions": {"Example PDF Font": "DejaVu Sans"}
}
```

`gis_convert_template` publishes a new bundle in `outputs/<output_name>/`.
The response gives the workspace-relative paths of `layout.qpt` and
`manifest.json`, along with page, item, asset, style and diagnostic counts. The QPT
contains native editable labels, map frames, shapes and linework. Pictures
contain embedded PNG bytes so they can be reopened after moving the QPT. The
manifest also lists the PNG copies under `assets/` using paths relative to the
bundle and records their hashes and conversion diagnostics.

The optional font table maps exact source font names to installed QGIS family
names. QGIS placement uses the native label renderer's baseline metrics and
applies observed weight and italic style after the family substitution. The
neutral literal retains its source characters. QPT label text replaces
XML 1.0-forbidden characters with U+FFFD and records a diagnostic. When no
substitution is specified, the worker looks for the source family by name. When
a family is unavailable, the worker uses the system default and reports the
requested and selected families. Missing, changed or unsupported image assets
produce a picture outline and diagnostics. External raster assets support
PNG and JPEG. Filled compound paths without a stroke are rewound into editable
polygons. Compound paths with both paint types retain available strokes and
report omitted fills. Curves are approximated by editable nodes. Diagnostics
always contain `code`, `message` and `provenance`, with `target_id` where applicable.

Map frames are empty until binding. When binding a frame to layers, clear its
data-defined Layers override and set the intended layer list, CRS and extent.
Legend, scale and north-arrow geometry stays static. Field references appear
as editable placeholders. Apply the QML styles to the corresponding layers when binding.

The converter caps the JSON at 8 MiB, the layout at 32 pages and 4,000 items,
the assets at 64 entries and 32 million total decoded pixels, the styles at
100 entries and 2,000 total classes, and the worker at 25 seconds. It stages
the bundle and publishes it as a unit.
`invalid_layout_template` means the input failed validation.
`qgis_worker_unavailable` means the required Python worker could not start.
`qgis_conversion_failed` reports a QGIS conversion failure.
`layout_limit_exceeded` reports a resource limit. Retry `qgis_worker_busy` after
another layout job finishes. Use a new bundle name after `output_exists`.
Bundle publication uses an atomic no-replace directory rename qualified on Linux.
`layout_publication_unavailable` indicates that the platform or filesystem lacks
that operation.

### Generate layer styles

The [layout-template/1 schema](../schemas/layout-template.v1.schema.json) accepts
style records with a unique `id`, a logical `layer_role`, provenance and a
renderer. The order of `classes` defines the legend order. Give each class an
explicit label and one simple symbol with its color, or use `swatch_id` to take
fill paint from a swatch item on any page. Swatch references support polygon
fills and raster classes. PDF inspection provides the swatch items. The caller
supplies the field or band, typed category values or interval bounds and
inclusivity. A direct PDF conversion retains the static swatches in the QPT.

| Renderer type | Supported translation |
| --- | --- |
| `single_symbol` | One simple fill, solid line or circle marker. Lines and markers require a positive `size_mm`. |
| `unique_value` | A literal field and distinct nonempty text values or distinct signed 32-bit integer values. Use one value type throughout. Unmatched and null features are transparent. |
| `graduated` | A literal numeric field and non-overlapping finite intervals with explicit `lower_inclusive` and `upper_inclusive` flags. QGIS rules preserve order and allow gaps. Unmatched and null features are transparent. |
| `classified_raster` | A one-based `band` and ascending contiguous intervals with closed upper bounds. The first lower bound can be open or closed. Subsequent lower bounds are open. Values outside the range and missing pixels are transparent. |

Vector classes use the same geometry type throughout a style. Color alpha
combines with optional renderer `opacity`, which defaults to 1. Raster
`no_data` can specify `{"behavior":"transparent","value":-999}` to make an
additional band value transparent. The lower cutoff and extra no-data value
use QGIS raster transparency, which compares pixel values with an absolute
tolerance of four double-precision machine epsilons. The upper breaks
are serialized at full double precision.

The manifest lists style results in input order. A result with
`status: "written"` gives the bundle-relative `styles/style-N.qml` path.
Apply it to a layer with the matching geometry and field type or raster band.
A result with `status: "unsupported"` has a source-linked
`unsupported_renderer` diagnostic with the reason. The response includes
`style_count` and `unsupported_style_count`. No project or dataset is needed
to write QML.

SLYR Community Edition offers LYR-to-QML conversion for vector and raster
inputs. Its published 7.2.0 package carries GPL-2.0-or-later notices for the
QGIS processing code, with separate terms for its parser. The neutral style
path uses PyQGIS without a SLYR dependency. The comparison covers documented
capabilities and the published package license. A licensed ArcGIS fixture and
LYR rendering comparison remain part of the future sidecar work.
[SLYR tools](https://slyr.north-road.com/user_guide/tools.html)
· [Community Edition 7.2.0](https://plugins.qgis.org/plugins/slyr_community/version/7.2.0/)

## Compare a layout with a reference PDF

```json
{
  "reference_pdf_path": "layouts/reference.pdf",
  "qpt_path": "outputs/sample-qgis/layout.qpt",
  "reference_page": 1,
  "candidate_page": 1,
  "dpi": 150,
  "regions": [{"id": "title", "box_mm": [10, 10, 60, 25]}],
  "output_name": "sample-diff"
}
```

`gis_diff_template` reloads the standalone QPT into an empty headless QGIS
project and renders it to a temporary PDF. The QPT must use the converter's
native item and symbol subset, with embedded PNGs. Templates containing
external resources, HTML, expressions or bound layers return `unsupported_qpt`.
Malformed XML returns `qpt_xml_syntax` with the parser's reason and location.
For a layout rendered in its bound project, pass the resulting PDF as
`candidate_pdf_path` instead of `qpt_path`. All input paths are workspace-relative.
Both page numbers are one-based and default to 1.

The report gives each PDF's CropBox, MediaBox, effective box, rotation,
UserUnit and displayed size. Size deltas are candidate minus reference.
Raster statistics use the common physical extent from the top left at the exact
requested scale of 36–300 DPI. Canvas dimensions round down to whole pixels with
at least one pixel per axis. A pixel changes when any
RGB channel differs by more than `pixel_threshold` (0–254, default 32).
Ink pixels have a channel below 235 in either image. An empty denominator
produces a null fraction. Rectangular regions use top-left millimetres and
report the same statistics. For references with different map content, supply
map interiors as `exclude_mm` rectangles using the same coordinates. Pixels in
those rectangles are masked, and vector items fully inside are excluded. Compare
map interiors only when both maps have equivalent layer bindings, extent, CRS
and scale.

The vector summary gives comparable, excluded, matched, changed and unmatched
record counts. Pairing uses record type and proximity within 3 mm, with bounds
and orientation used to rank nearby non-text records. Adjacent text fragments
are grouped along their baseline, including rotated text. Changed records include measured edge,
baseline and bounds deltas in millimetres, text edits and clipping changes where
observed, and paint changes. Changes and unmatched records in the report identify
their applicable regions. Review PDF inspection diagnostics for clipping, forms,
outlined text and other content with limited vector extraction. Pixel statistics
include visible ink from such content.

Without `output_name` the tool returns statistics only. With it, the tool
publishes `diff.json`, `overlay.png` and `heatmap.png` in a new bundle and
returns their paths. The detailed report includes diagnostics, source hashes and
worker versions. The overlay averages the two RGB images. The heatmap runs from
white at zero difference to red at maximum channel difference. Excluded pixels
appear gray. The worker caps the common raster at 20 million pixels, each PDF at
32 MiB and 32 pages, the QPT at 8 MiB, named regions at 16 and exclusion boxes at 32.
The selected PDF pages use the same PDF object limits as inspection.

## Adjust elements and compare revisions

1. Call `gis_list_elements` with `qpt_path`. The response contains the revision
   `qpt_sha256`, element `total`, and `items` in template order. Pass
   `next_offset` as `offset` to continue listing, with an optional `limit`
   of 1–25. Each item reports its stable ID, native type, lock state,
   one-based page number, and editable style fields. Labels include a preview
   of up to 128 characters.
2. Call `gis_adjust_element` with the same `qpt_path`, its hash as
   `expected_sha256`, an `element_id` from the listing, and a fresh
   `output_name`. Supply at least one of `box_mm`, `text`, and `style`.
   The tool publishes `layout.qpt` and `patch.json` in the named output
   directory. The patch records the requested changes and both revision hashes.
   For a batch, supply `edits` with 1–1,000 entries instead of the top-level
   element fields. Each entry has a distinct `element_id` and the same typed
   edit fields as the single-element operation. All edits share one parent
   hash and one publication. The response includes `edit_count` and includes
   item summaries for batches of at most 25 elements.
3. Pass the returned `qpt_path` to `gis_diff_template` with the same
   `reference_pdf_path` and comparison settings. To undo, compare or edit
   starting from the previous QPT and its hash. Repeat with the revised QPT
   to apply another change. The batch patch includes a relative `parent_qpt`
   path to the exact parent snapshot and includes `reverse_edits` for batches
   with a typed inverse. Apply those edits with the published revision hash to
   undo a supported batch in a new revision. The parent snapshot preserves
   native style and geometry even when a typed inverse is unavailable.

`box_mm` is `[x, y, width, height]`. The origin is the top-left corner of the
element on its current page. Width and height are measured along the element's
local axes. The existing rotation is used to check that the element rectangle
fits on the page. A horizontal or vertical polyline may have one zero dimension.

Labels accept replacement plain `text`, `text_color` and `font_size_pt` (1–144).
Simple shapes, polygons and empty map frames accept `fill_color`, `stroke_color`
and `stroke_width_mm` (0–10). Polylines accept the stroke fields. Color values
use `#RRGGBB` or `#AARRGGBB`. Pictures support geometry edits and keep their
embedded image.

Both tools use the standalone QPT subset supported by `gis_diff_template`.
Elements use unique IDs, with a stored UUID used for an unnamed item. Page
objects are omitted. Mutations reject stale hashes, unknown IDs, locked
elements, unsupported edits, out-of-page geometry and existing output names.

## Dependency and distribution choice

The optional package uses separately installed wheels. No PDF engine binaries are
vendored. PDFium serves object extraction and visible-ink rendering in the same
coordinate model. pypdf reads page box metadata and UserUnit. Shapely nodes and
polygonizes ruled linework. pdfplumber provides object inspection, but would
still require a renderer for the visible-ink metric.

pypdfium2 is offered under Apache-2.0 or BSD-3-Clause and PDFium uses a
BSD-style license. pypdf and Shapely use BSD-3-Clause, and the GEOS library
used by Shapely is LGPL-2.1. Binary redistributors need the applicable notices
and license files from the exact PDFium and GEOS builds they ship.

- [pypdfium2 and PDFium licensing](https://github.com/pypdfium2-team/pypdfium2#licensing)
- [pypdf license](https://github.com/py-pdf/pypdf/blob/main/LICENSE)
- [Shapely and GEOS licensing](https://github.com/shapely/shapely#license)
- [pdfplumber object inspection](https://github.com/jsvine/pdfplumber#objects)
