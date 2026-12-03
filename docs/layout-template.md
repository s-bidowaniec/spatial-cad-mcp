# PDF layout inspection and QGIS conversion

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
  origin. Font names and sizes come from the PDF. Paint colors are display sRGB
  and alpha reported by PDFium. Stroke widths use millimetres. A zero width denotes
  a PDF hairline. Ink fraction measures rendered grayscale pixels below 250 out of
  255 on white, with a longest raster edge of about 1,024 pixels and annotations disabled.
- Outlined rectangles and small filled rectangles are frame and swatch candidates.
  The inspector nodes straight horizontal and vertical rules and proposes rectangular
  cells that share a ruled edge. Inferred records carry diagnostics and need review.
  Clipping, form XObjects, annotations, dash patterns and other unsupported content
  can reduce the editable inventory. Review diagnostics alongside the rendered appearance.
- Each picture references a page-local embedded asset with a hash of the raw PDF
  image stream. Its provenance identifies the PDF object for conversion.
  PDF inspection leaves layer renderer styles empty.
- Order is PDF object paint order followed by derived cells, which do not add ink.
  Source locators use one-based page and top-level object indices. Item IDs and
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

Save the complete `data.layout` as a JSON file in the workspace. Collect every item
slice for each intended page before conversion. Keep the referenced PDFs in the
workspace with their original bytes so the worker can verify source and image hashes.
Use workspace-relative paths for both PDF sources and external image assets.

```json
{
  "layout_path": "layouts/sample.json",
  "output_name": "sample-qgis",
  "font_substitutions": {"Example PDF Font": "DejaVu Sans"}
}
```

`gis_convert_template` publishes a new bundle in `outputs/<output_name>/`.
The response gives the workspace-relative paths of `layout.qpt` and
`manifest.json`, along with page, item, asset and diagnostic counts. The QPT
contains native editable labels, map frames, shapes and linework. Pictures
contain embedded PNG bytes so they can be reopened after moving the QPT. The
manifest also lists the PNG copies under `assets/` using paths relative to the
bundle and records their hashes and conversion diagnostics.

The optional font table maps exact source font names to installed QGIS family
names. Without an entry, the worker looks for the source family by name. When
a family is unavailable, the worker uses the system default and reports the
requested and selected families. Missing, changed or unsupported image assets
produce a picture outline and diagnostics. External raster assets support
PNG and JPEG. Compound paths retain available strokes and curved paths are
approximated by editable nodes with diagnostics.

Map frames are empty until binding. When binding a frame to layers, clear its
data-defined Layers override and set the intended layer list, CRS and extent.
Legend, scale and north-arrow geometry stays static. Field references appear
as editable placeholders and layer styles await binding.

The converter caps the JSON at 8 MiB, the layout at 32 pages and 4,000 items,
the assets at 64 entries and 32 million total decoded pixels, and the worker at
25 seconds. It stages the bundle and publishes it as a unit.
`invalid_layout_template` means the input failed validation.
`qgis_worker_unavailable` means the required Python worker could not start.
`qgis_conversion_failed` reports a QGIS conversion failure.
`layout_limit_exceeded` reports a resource limit. Retry `qgis_worker_busy` after
another conversion finishes. Use a new bundle name after `output_exists`.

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
