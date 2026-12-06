# CPU photogrammetry

`cad-photogrammetry` groups supplied photo metadata and runs COLMAP and OpenMVS as separate
executables. Use it to reconstruct a scene from overlapping photos. It installs with the
Python workspace and has no MCP endpoint.

## Setup

Install COLMAP 3.10 and CPU-only OpenMVS separately. The runner uses the OpenMVS 2.3.0
command interface. For OBJ texturing, use a build containing the single-atlas fix included in
[OpenMVS 2.4.0](https://github.com/cdcseacave/openMVS/blob/v2.4.0/libs/MVS/Mesh.cpp),
or backport the fix to 2.3.0. Check executable help and run a small reconstruction before
changing either version. See [CPU OpenMVS build notes](photogrammetry-openmvs.md).

Place `colmap`, `InterfaceCOLMAP`, `DensifyPointCloud`, `ReconstructMesh` and `TextureMesh`
on `PATH`. The operator can also set `MCP_CAD_PHOTOGRAMMETRY_COLMAP` to an installed executable
and `MCP_CAD_PHOTOGRAMMETRY_OPENMVS_BIN` to the directory containing the four OpenMVS programs.
Use absolute paths for these environment overrides. Installations and their dependencies are
trusted as local executables and licensed separately from the GPL-3.0-or-later runner.

Set `MCP_CAD_WORKSPACE_ROOT` to the workspace containing the configuration, photos and reference
data. Keep these inputs and the generated products outside the repository. Do not modify the
workspace inputs while a phase is in progress.

## Reconstruction

Save these example configurations at the workspace root. File paths in a config are relative
to that file. Command-line file paths are workspace-relative. Each `output` is a fresh, plain
name under `outputs/`. The [job schema](../packages/cad-photogrammetry/src/cad_photogrammetry/job.schema.json)
lists the optional CPU and image-resolution settings.

`sparse.json`

```json
{"schema_version":"photogrammetry-job/1","images":"photos","output":"sparse","threads":6}
```

`align.json`

```json
{"schema_version":"photogrammetry-job/1","input_model":"outputs/sparse/result/sparse/0","reference":"reference.txt","output":"alignment"}
```

`dense.json`

```json
{"schema_version":"photogrammetry-job/1","images":"photos","input_model":"outputs/alignment/result/aligned","output":"dense"}
```

```bash
uv run cad-photogrammetry config show --config sparse.json
uv run cad-photogrammetry run --config sparse.json --probe
uv run cad-photogrammetry run --config sparse.json
uv run cad-photogrammetry run --config align.json --phase align
uv run cad-photogrammetry run --config dense.json --phase dense
```

- **Probe** shows the stage order, argv and working directories using their eventual result paths.
  You can probe before installing executables or preparing inputs. During execution, the working
  directories are staged and the receipt records the actual locations.
- **Sparse** uses one OPENCV camera, CPU SIFT, exhaustive matching and incremental mapping.
  Supply a single camera and calibration per run. Inspect registered photo counts, track length
  and reprojection errors for the numbered models before choosing the binary model for alignment.
  The phase creates a fresh database. If you reuse a database manually outside this CLI, verify
  the camera-to-image assignments before running extraction again.
- **Align** reads a binary COLMAP model and a text file with rows `image_name x y z`. Supply metric
  camera positions in a local coordinate frame and keep a sidecar recording the horizontal CRS,
  origin and vertical reference. Alignment fits a similarity with a 3 m RANSAC threshold. Check
  residuals, scale sensitivity and independent control before using the reconstructed coordinates.
  Relative drone altitude describes the aircraft relative to its takeoff reference.
- **Dense** undistorts the registered images and runs InterfaceCOLMAP, DensifyPointCloud,
  ReconstructMesh and TextureMesh. Keep the original photo names and relative paths. The working
  directory retains the OpenMVS archive and point/mesh PLY sidecars. Keep the OBJ, MTL and textures
  together when moving or viewing the mesh. Review coverage, topology and scale before measuring.

Each phase reserves its output directory exclusively. After successful subprocesses and product
checks, it publishes the complete `result/` directory in one rename. A failed phase keeps
`logs/` and `timings.jsonl`. Use a new output name when retrying, and keep the logs for diagnosis.
Each receipt row records the stage, argv with any resource wrappers, working directory, wall time,
exit code and log path. On Linux, install GNU `time` and put it on `PATH` to record peak process
RSS in KiB and CPU time. Other `time` implementations are skipped. When available, `taskset`
caps inherited CPU affinity. Run with up to six threads.

## Group photo metadata

Supply a JSON array with one row per photo, such as:

```json
[{"name":"image01.jpg","time":"2020-01-01T12:00:00Z","latitude":0,"longitude":0}]
```

```bash
uv run cad-photogrammetry group --metadata metadata.json --time-gap 300 --gps-gap 100
```

All timestamps must be timezone-aware or all must be naive. Photos sort by time and name.
A new group starts when adjacent photos exceed either gap. At the exact threshold they stay
together. If either photo lacks a coordinate, the comparison uses time alone. Groups represent
candidate capture sessions. The command consumes prepared metadata and leaves photos untouched.

Each page returns up to 200 names. Pass `next_cursor` as `--offset` to continue. Add the page's
`group_offset` to each array index to join slices of a group across pages.

## Migration and verification

Replace `python -m fotogrammetrie` with `uv run cad-photogrammetry`. JSON output is the default.
Clients read `ok`, `data` and `error` from the [platform CLI envelope](../schemas/cli-envelope.v1.schema.json).
Add `schema_version` to each phase configuration. Replace the legacy numeric `model` with an
explicit `input_model`, pass `reference` for alignment, and move legacy executable overrides to
the operator environment. For new reconstructions, use a separate output name per phase.
Existing binary models and metric reference files inside the workspace can serve as inputs.

`uv run --locked pytest tests/test_photogrammetry.py` runs the CLI against synthetic metadata,
models and executable stand-ins. It verifies orchestration, file isolation and receipts.
