mod dxf;
mod glb;
mod gpkg;
mod section;
mod shell;

use crate::cad3d::export_mesh_to_dxf;
use crate::mesh::{parse_solid_obj, write_mesh_file};
use cad_envelope::{ToolError, resolve_input_file};
use cad_sandbox::WorkspaceSandbox;
use rmcp::schemars;
use section::{Section, SectionReport};
use serde::{Deserialize, Serialize};
use shell::{Metrics, Shells, from_obj, joined_mesh};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::io::{ErrorKind, Read};
use std::path::Path;

const MAX_SOLIDS: usize = 200;
const MAX_FILE_BYTES: u64 = 64 * 1024 * 1024;
const MAX_SECTION_POINTS: usize = 20_000;

#[derive(Debug, Deserialize, schemars::JsonSchema)]
pub(crate) struct Source {
    /// Sandbox-relative triangular OBJ.
    obj_path: String,
    /// Combine the OBJ groups into one named shell. Omit to use each OBJ group as a shell.
    name: Option<String>,
}

#[derive(Debug, Deserialize, schemars::JsonSchema)]
pub(crate) struct ExportParams {
    sources: Vec<Source>,
    /// New basenames with .dxf, .gpkg, .obj or .glb extensions, one per requested format.
    output_names: Vec<String>,
    /// EPSG code for GPKG. Required with a .gpkg output. Coordinates are written as supplied.
    epsg: Option<u32>,
}

#[derive(Debug, Deserialize, schemars::JsonSchema)]
pub(crate) struct QaParams {
    sources: Vec<Source>,
    /// Sandbox-relative path to one exchange file to reopen.
    export_path: String,
    /// Maximum relative volume error for each solid (default 1e-6).
    relative_volume_tolerance: Option<f64>,
    /// Maximum error on each XYZ axis, in metres (default 1e-5).
    coordinate_tolerance: Option<f64>,
    /// Two XY points defining the infinite vertical section plane.
    section_plane: Option<[[f64; 2]; 2]>,
    /// Optional finite vertical section along 2 to 33 XY points. Exclusive with section_plane.
    section_polyline: Option<Vec<[f64; 2]>>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize)]
#[serde(rename_all = "lowercase")]
enum Format {
    Dxf,
    Gpkg,
    Obj,
    Glb,
}

impl Format {
    fn from_path(path: &Path) -> Result<Self, ToolError> {
        match path
            .extension()
            .and_then(|ext| ext.to_str())
            .map(str::to_ascii_lowercase)
            .as_deref()
        {
            Some("dxf") => Ok(Self::Dxf),
            Some("gpkg") => Ok(Self::Gpkg),
            Some("obj") => Ok(Self::Obj),
            Some("glb") => Ok(Self::Glb),
            _ => Err(ToolError::new(
                "unsupported_format",
                "Use a DXF, GPKG, OBJ or GLB file.",
            )),
        }
    }

    fn read(self, path: &Path) -> Result<Shells, ToolError> {
        let bytes = read_bounded(path)?;
        match self {
            Self::Dxf => dxf::read(&bytes),
            Self::Gpkg => gpkg::read(bytes),
            Self::Obj => read_obj(&bytes, None),
            Self::Glb => glb::read(&bytes),
        }
    }

    fn write(self, path: &Path, shells: &Shells, epsg: Option<u32>) -> Result<(), ToolError> {
        match self {
            Self::Dxf => export_mesh_to_dxf(&joined_mesh(shells.values()), false, path).map(|_| ()),
            Self::Obj => write_mesh_file(&joined_mesh(shells.values()), path),
            Self::Gpkg => gpkg::write(
                path,
                shells,
                epsg.ok_or_else(|| invalid("Supply epsg for GeoPackage output."))?,
            ),
            Self::Glb => glb::write(path, shells),
        }
    }
}

#[derive(Serialize)]
struct ExportFile {
    format: Format,
    output_path: String,
}

#[derive(Serialize)]
pub(crate) struct ExportReport {
    solid_count: usize,
    vertex_count: usize,
    face_count: usize,
    files: Vec<ExportFile>,
}

#[derive(Serialize)]
pub(crate) struct QaReport {
    export_path: String,
    format: Format,
    solid_count: usize,
    coordinate_tolerance: f64,
    relative_volume_tolerance: f64,
    solids: Vec<SolidReport>,
}

#[derive(Serialize)]
struct SolidReport {
    name: String,
    source: Metrics,
    reopened: Metrics,
    relative_volume_error: f64,
    max_xyz_error: [f64; 3],
    #[serde(skip_serializing_if = "Option::is_none")]
    section: Option<SectionReport>,
}

fn invalid(message: impl Into<String>) -> ToolError {
    ToolError::new("invalid_input", message)
}

fn unreadable(message: impl Into<String>) -> ToolError {
    ToolError::new("cannot_open_solid_export", message)
}

fn failed(message: impl Into<String>) -> ToolError {
    ToolError::new("solid_qa_failed", message)
}

fn output_error(error: std::io::Error) -> ToolError {
    if error.kind() == ErrorKind::AlreadyExists {
        ToolError::new("output_exists", "Choose new, unique output names.")
    } else {
        ToolError::new(
            "internal_error",
            format!("Cannot stage or publish solid exports: {error}"),
        )
    }
}

fn read_bounded(path: &Path) -> Result<Vec<u8>, ToolError> {
    let mut bytes = Vec::new();
    fs::File::open(path)
        .and_then(|file| file.take(MAX_FILE_BYTES + 1).read_to_end(&mut bytes))
        .map_err(|error| unreadable(format!("Cannot read geometry: {error}")))?;
    if bytes.len() as u64 > MAX_FILE_BYTES {
        return Err(unreadable("Geometry files may be at most 64 MiB."));
    }
    Ok(bytes)
}

fn read_obj(bytes: &[u8], name: Option<&str>) -> Result<Shells, ToolError> {
    let text = std::str::from_utf8(bytes).map_err(|_| unreadable("Expected a UTF-8 OBJ."))?;
    let mesh = parse_solid_obj(text).map_err(|error| unreadable(error.message))?;
    from_obj(mesh, name)
}

fn load_sources(sandbox: &WorkspaceSandbox, sources: Vec<Source>) -> Result<Shells, ToolError> {
    if !(1..=MAX_SOLIDS).contains(&sources.len()) {
        return Err(invalid(format!("Supply 1 to {MAX_SOLIDS} source OBJs.")));
    }
    let mut shells = BTreeMap::new();
    let mut face_count = 0;
    for Source { obj_path, name } in sources {
        let path = resolve_input_file(sandbox, &obj_path)?;
        if Format::from_path(&path)? != Format::Obj {
            return Err(invalid("Solid sources must be triangular OBJ files."));
        }
        let parts = read_obj(&read_bounded(&path)?, name.as_deref())
            .map_err(|error| invalid(error.message))?;
        for (name, shell) in parts {
            if !valid_name(&name) {
                return Err(invalid(
                    "Solid names must be 1–31 ASCII letters, digits, underscores or hyphens.",
                ));
            }
            shell.inspect().map_err(|error| invalid(error.message))?;
            face_count += shell.triangles.len();
            if shells.insert(name.clone(), shell).is_some() {
                return Err(invalid(format!("Duplicate solid name: {name}.")));
            }
            if shells.len() > MAX_SOLIDS || face_count > shell::MAX_FACES {
                return Err(invalid(
                    "Supply at most 200 named shells and 250,000 total triangles.",
                ));
            }
        }
    }
    Ok(shells)
}

fn valid_name(name: &str) -> bool {
    (1..=31).contains(&name.len())
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
}

pub(crate) fn export(
    sandbox: &WorkspaceSandbox,
    params: ExportParams,
) -> Result<ExportReport, ToolError> {
    let mut formats = BTreeSet::new();
    if !(1..=4).contains(&params.output_names.len()) {
        return Err(invalid("Request one to four outputs, one per format."));
    }
    let outputs = params
        .output_names
        .iter()
        .map(|name| {
            let target = sandbox
                .resolve_output(name)
                .map_err(ToolError::from_sandbox)?;
            let format = Format::from_path(&target)?;
            if !formats.insert(format) {
                return Err(invalid("Request only one output per format."));
            }
            Ok((name, target, format))
        })
        .collect::<Result<Vec<_>, _>>()?;
    if formats.contains(&Format::Gpkg) != params.epsg.is_some() {
        return Err(invalid("Supply epsg when requesting GeoPackage output."));
    }

    let shells = load_sources(sandbox, params.sources)?;
    if formats.contains(&Format::Dxf) {
        let layers: BTreeSet<_> = shells
            .keys()
            .map(|name| name.to_ascii_lowercase())
            .collect();
        if layers.len() != shells.len() {
            return Err(invalid(
                "DXF layer names must be unique regardless of case.",
            ));
        }
    }

    let parent = outputs[0]
        .1
        .parent()
        .ok_or_else(|| invalid("Missing output directory."))?;
    let staging = tempfile::tempdir_in(parent).map_err(output_error)?;
    for (name, _, format) in &outputs {
        let staged = staging.path().join(name);
        format.write(&staged, &shells, params.epsg)?;
        if staged.metadata().map_err(output_error)?.len() > MAX_FILE_BYTES {
            return Err(invalid("An export exceeds the 64 MiB readback limit."));
        }
    }

    let mut published = Vec::new();
    for (name, target, format) in &outputs {
        if let Err(error) = fs::hard_link(staging.path().join(name), target) {
            for (_, linked, _) in published {
                fs::remove_file(linked).map_err(output_error)?;
            }
            return Err(output_error(error));
        }
        published.push((*name, target, *format));
    }
    Ok(ExportReport {
        solid_count: shells.len(),
        vertex_count: shells.values().map(|shell| shell.vertices.len()).sum(),
        face_count: shells.values().map(|shell| shell.triangles.len()).sum(),
        files: published
            .into_iter()
            .map(|(name, _, format)| ExportFile {
                format,
                output_path: format!("outputs/{name}"),
            })
            .collect(),
    })
}

pub(crate) fn qualify(sandbox: &WorkspaceSandbox, params: QaParams) -> Result<QaReport, ToolError> {
    let volume_tol = tolerance(params.relative_volume_tolerance.unwrap_or(1e-6))?;
    let coord_tol = tolerance(params.coordinate_tolerance.unwrap_or(1e-5))?;
    let section = Section::from_input(params.section_plane, params.section_polyline)?;
    let sources = load_sources(sandbox, params.sources)?;
    let path = resolve_input_file(sandbox, &params.export_path)?;
    let format = Format::from_path(&path)?;
    let reopened = format.read(&path)?;
    if sources.keys().ne(reopened.keys()) {
        return Err(failed("Reopened solid names differ from the sources."));
    }

    let mut solids = Vec::with_capacity(sources.len());
    let mut section_points = 0;
    for (name, source) in &sources {
        let candidate = &reopened[name];
        let source_metrics = source.inspect()?;
        let reopened_metrics = candidate.inspect()?;
        let relative_volume_error = (reopened_metrics.volume / source_metrics.volume - 1.0).abs();
        if relative_volume_error > volume_tol {
            return Err(failed(format!(
                "Solid {name}: relative volume error {relative_volume_error:e} exceeds {volume_tol:e}."
            )));
        }
        let max_xyz_error =
            source.compare(candidate, &source_metrics, &reopened_metrics, coord_tol)?;
        let section = section
            .as_ref()
            .map(|section| section.cut(candidate, &mut section_points))
            .transpose()?;
        solids.push(SolidReport {
            name: name.clone(),
            source: source_metrics,
            reopened: reopened_metrics,
            relative_volume_error,
            max_xyz_error,
            section,
        });
    }
    Ok(QaReport {
        export_path: params.export_path,
        format,
        solid_count: solids.len(),
        coordinate_tolerance: coord_tol,
        relative_volume_tolerance: volume_tol,
        solids,
    })
}

fn tolerance(value: f64) -> Result<f64, ToolError> {
    if value.is_finite() && value >= 0.0 {
        Ok(value)
    } else {
        Err(invalid("Tolerances must be finite and nonnegative."))
    }
}
