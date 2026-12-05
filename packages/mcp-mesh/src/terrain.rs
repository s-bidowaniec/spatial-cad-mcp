//! Input adapters for 2.5D terrain and the usable-facet census.

use std::collections::{HashMap, HashSet};
use std::fs::File;
use std::io::{BufRead, BufReader, Read, Seek};
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};

use cad_envelope::ToolError;
use gdal::{Dataset, DatasetOptions, GdalOpenFlags, vsi};
use serde::Serialize;
use spade::{
    ConstrainedDelaunayTriangulation, HasPosition, Intersection, LineIntersectionIterator, Point2,
    Triangulation,
};

use crate::cad3d::mesh_triangles;
use crate::mesh::{BBox3D, Face, Mesh, MeshFormat, load_mesh_file};

pub(crate) const MIN_TWICE_AREA: f64 = 1e-12;

pub(crate) fn twice_projected_area([a, b, c]: [[f64; 3]; 3]) -> f64 {
    (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
}

#[derive(Debug, Serialize)]
pub(crate) struct TerrainSummary {
    vertex_count: usize,
    triangle_count: usize,
    bbox: Option<BBox3D>,
    projected_area: f64,
}

pub(crate) fn summarize(mesh: &Mesh) -> TerrainSummary {
    let mut used = HashSet::new();
    let mut triangle_count = 0;
    let mut projected_area = 0.0;
    for indices in mesh_triangles(mesh) {
        let triangle = indices.map(|i| mesh.vertices[i]);
        let area = twice_projected_area(triangle).abs();
        if area.is_finite()
            && area >= MIN_TWICE_AREA
            && triangle.iter().flatten().all(|coordinate| coordinate.is_finite())
        {
            used.extend(indices);
            triangle_count += 1;
            projected_area += area / 2.0;
        }
    }

    let mut min = [f64::INFINITY; 3];
    let mut max = [f64::NEG_INFINITY; 3];
    for &index in &used {
        for (axis, coordinate) in mesh.vertices[index].into_iter().enumerate() {
            min[axis] = min[axis].min(coordinate);
            max[axis] = max[axis].max(coordinate);
        }
    }
    TerrainSummary {
        vertex_count: used.len(),
        triangle_count,
        bbox: (!used.is_empty()).then_some(BBox3D { min, max }),
        projected_area,
    }
}

fn invalid(message: impl Into<String>) -> ToolError {
    ToolError::new("invalid_input", message)
}

pub(crate) fn load(path: &Path, layer: Option<&str>) -> Result<Mesh, ToolError> {
    let suffix = path
        .extension()
        .and_then(|s| s.to_str())
        .unwrap_or_default()
        .to_ascii_lowercase();
    if layer.is_some() && suffix != "dxf" {
        return Err(invalid(
            "Source layer selection is available for DXF terrain.",
        ));
    }
    match suffix.as_str() {
        "csv" => load_csv(path),
        "dxf" => load_dxf(path, layer),
        "tif" | "tiff" | "asc" => load_raster(path, &suffix),
        _ => load_mesh_file(path),
    }
}

fn load_csv(path: &Path) -> Result<Mesh, ToolError> {
    let csv_error = |error| invalid(format!("Cannot read XYZ CSV: {error}"));
    let mut input = BufReader::new(File::open(path).map_err(csv_error)?);
    let mut header = String::new();
    input.read_line(&mut header).map_err(csv_error)?;
    input.rewind().map_err(csv_error)?;
    let delimiter = (*b";\t,")
        .into_iter()
        .max_by_key(|&separator| header.bytes().filter(|&b| b == separator).count())
        .unwrap_or(b',');
    let mut rows = csv::ReaderBuilder::new()
        .delimiter(delimiter)
        .trim(csv::Trim::All)
        .from_reader(input);
    let header = rows
        .headers()
        .map_err(|error| invalid(format!("Invalid XYZ CSV header: {error}")))?;
    let columns = ["x", "y", "z"].map(|name| {
        let mut matches = header
            .iter()
            .enumerate()
            .filter(|(_, s)| s.eq_ignore_ascii_case(name));
        let index = matches.next().map(|(index, _)| index);
        index.filter(|_| matches.next().is_none())
    });
    let [Some(x), Some(y), Some(z)] = columns else {
        return Err(invalid(
            "XYZ CSV requires one column each named x, y and z.",
        ));
    };

    let mut points = Vec::new();
    for row in rows.records() {
        let row = row.map_err(|error| invalid(format!("Invalid XYZ CSV row: {error}")))?;
        let parse = |column| {
            let value: &str = &row[column];
            if delimiter == b',' {
                value.parse::<f64>()
            } else {
                value.replace(',', ".").parse::<f64>()
            }
        };
        let [Ok(x), Ok(y), Ok(z)] = [x, y, z].map(parse) else {
            let line = row.position().map_or(0, |p| p.line());
            return Err(invalid(format!(
                "Invalid XYZ coordinate on CSV line {line}."
            )));
        };
        points.push([x, y, z]);
    }
    triangulate(MeshFormat::XyzCsv, points, Vec::new())
}

fn key<const N: usize>(point: [f64; N]) -> [u64; N] {
    point.map(|value| if value == 0.0 { 0 } else { value.to_bits() })
}

fn load_dxf(path: &Path, layer: Option<&str>) -> Result<Mesh, ToolError> {
    let drawing = mcp_dxf::cad3d::extract_terrain_geometry(path, layer)?;
    if drawing.faces.is_empty() {
        let points = drawing.points.into_iter().map(|point| point.xyz).collect();
        let breaklines = drawing
            .lines
            .into_iter()
            .map(|mut line| {
                if line.closed && line.pts.first() != line.pts.last() {
                    line.pts.push(line.pts[0]);
                }
                line.pts
            })
            .collect();
        return triangulate(MeshFormat::Dxf, points, breaklines);
    }

    let mut mesh = Mesh {
        format: MeshFormat::Dxf,
        vertices: Vec::new(),
        faces: Vec::new(),
    };
    let mut indices = HashMap::new();
    for face in drawing.faces {
        let mut verts = Vec::with_capacity(face.verts.len());
        for point in face.verts {
            if !point.into_iter().all(f64::is_finite) {
                return Err(invalid("DXF terrain coordinates must be finite."));
            }
            verts.push(*indices.entry(key(point)).or_insert_with(|| {
                let index = mesh.vertices.len();
                mesh.vertices.push(point);
                index
            }));
        }
        mesh.faces.push(Face {
            id: mesh.faces.len() as i64 + 1,
            verts,
            part: face.layer,
        });
    }
    Ok(mesh)
}

#[derive(Clone, Copy)]
struct TinVertex([f64; 3]);

impl HasPosition for TinVertex {
    type Scalar = f64;

    fn position(&self) -> Point2<f64> {
        Point2::new(self.0[0], self.0[1])
    }
}

fn add_breakline(
    tin: &mut ConstrainedDelaunayTriangulation<TinVertex>,
    from: spade::handles::FixedVertexHandle,
    to: spade::handles::FixedVertexHandle,
) -> Result<(), ToolError> {
    let [a, b] = [from, to].map(|handle| tin.vertex(handle).data().0);
    let elevation = |xy: Point2<f64>| interpolate_z(a, b, xy);
    for intersection in LineIntersectionIterator::new_from_handles(tin, from, to) {
        let delta = match intersection {
            Intersection::VertexIntersection(vertex) => {
                (elevation(vertex.position()) - vertex.data().0[2]).abs()
            }
            Intersection::EdgeIntersection(edge) if edge.is_constraint_edge() => {
                let [c, d] = [edge.from(), edge.to()].map(|vertex| vertex.data().0);
                let u = [b[0] - a[0], b[1] - a[1]];
                let v = [d[0] - c[0], d[1] - c[1]];
                let t = ((c[0] - a[0]) * v[1] - (c[1] - a[1]) * v[0]) / (u[0] * v[1] - u[1] * v[0]);
                let xy = Point2::new(a[0] + t * u[0], a[1] + t * u[1]);
                (elevation(xy) - interpolate_z(c, d, xy)).abs()
            }
            _ => continue,
        };
        if !delta.is_finite() || delta > 1e-7 {
            return Err(invalid(
                "DXF breaklines or points assign conflicting elevations at the same XY.",
            ));
        }
    }
    tin.add_constraint_and_split(from, to, |xy| TinVertex([xy.x, xy.y, elevation(xy)]));
    Ok(())
}

fn interpolate_z(a: [f64; 3], b: [f64; 3], xy: Point2<f64>) -> f64 {
    let dx = b[0] - a[0];
    let dy = b[1] - a[1];
    let t = if dx.abs() >= dy.abs() {
        (xy.x - a[0]) / dx
    } else {
        (xy.y - a[1]) / dy
    };
    a[2] + t * (b[2] - a[2])
}

fn triangulate(
    format: MeshFormat,
    points: Vec<[f64; 3]>,
    breaklines: Vec<Vec<[f64; 3]>>,
) -> Result<Mesh, ToolError> {
    let mut unique = HashMap::new();
    let mut vertices: Vec<TinVertex> = Vec::new();
    for point in points
        .into_iter()
        .chain(breaklines.iter().flatten().copied())
    {
        let [x, y, z] = point;
        if !point.into_iter().all(f64::is_finite) {
            return Err(invalid("Terrain coordinates must be finite."));
        }
        let index = *unique.entry(key([x, y])).or_insert_with(|| {
            let index = vertices.len();
            vertices.push(TinVertex(point));
            index
        });
        if (vertices[index].0[2] - z).abs() > 1e-7 {
            return Err(invalid(
                "Terrain points assign conflicting elevations at the same XY.",
            ));
        }
    }
    let mut tin =
        ConstrainedDelaunayTriangulation::<TinVertex>::bulk_load_cdt(vertices, vec![])
            .map_err(|error| invalid(format!("Cannot triangulate terrain points: {error}")))?;
    for segment in breaklines.iter().flat_map(|line| line.windows(2)) {
        let handles = [segment[0], segment[1]]
            .map(|[x, y, _]| spade::handles::FixedVertexHandle::from_index(unique[&key([x, y])]));
        if handles[0] != handles[1] {
            add_breakline(&mut tin, handles[0], handles[1])?;
        }
    }
    let vertices = tin.vertices().map(|v| v.data().0).collect();
    let faces = tin
        .inner_faces()
        .enumerate()
        .map(|(index, face)| Face {
            id: index as i64 + 1,
            verts: face.vertices().map(|v| v.index()).to_vec(),
            part: "Terrain".to_owned(),
        })
        .collect::<Vec<_>>();
    if faces.is_empty() {
        return Err(invalid(
            "Need at least three non-collinear XYZ points to build a terrain.",
        ));
    }
    Ok(Mesh {
        format,
        vertices,
        faces,
    })
}

fn load_raster(path: &Path, suffix: &str) -> Result<Mesh, ToolError> {
    const MAX_FILE_BYTES: u64 = 128 * 1024 * 1024;
    const MAX_CELLS: usize = 4_000_000;
    static NEXT_ID: AtomicU64 = AtomicU64::new(0);

    let mut bytes = Vec::new();
    File::open(path)
        .and_then(|file| file.take(MAX_FILE_BYTES + 1).read_to_end(&mut bytes))
        .map_err(|error| invalid(format!("Cannot read terrain raster: {error}")))?;
    if bytes.len() as u64 > MAX_FILE_BYTES {
        return Err(invalid(
            "Terrain raster exceeds 128 MiB. Supply a smaller raster window.",
        ));
    }

    // GDAL sees only the sandbox-resolved input bytes. VRT and external sidecars are unavailable.
    let id = NEXT_ID.fetch_add(1, Ordering::Relaxed);
    let memory_path = format!("/vsimem/cadmesh-terrain-{id}.{suffix}");
    let raster_error = |error| invalid(format!("Cannot read terrain raster: {error}"));
    let _memory = vsi::create_mem_file_from_ref(&memory_path, &mut bytes).map_err(raster_error)?;
    let driver = if suffix == "asc" { "AAIGrid" } else { "GTiff" };
    let dataset = Dataset::open_ex(
        &memory_path,
        DatasetOptions {
            open_flags: GdalOpenFlags::GDAL_OF_RASTER | GdalOpenFlags::GDAL_OF_INTERNAL,
            allowed_drivers: Some(&[driver]),
            ..Default::default()
        },
    )
    .map_err(raster_error)?;
    let [x, dx, rx, y, ry, dy] = dataset.geo_transform().map_err(raster_error)?;
    if ![x, dx, rx, y, ry, dy].into_iter().all(f64::is_finite)
        || dx <= 0.0
        || dy >= 0.0
        || rx != 0.0
        || ry != 0.0
    {
        return Err(invalid("Terrain raster must have a north-up geotransform."));
    }
    let (width, height) = dataset.raster_size();
    if width.saturating_mul(height) > MAX_CELLS {
        return Err(invalid(
            "Terrain raster exceeds 4,000,000 cells. Supply a smaller raster window.",
        ));
    }
    let band = dataset.rasterband(1).map_err(raster_error)?;
    let data = band.read_band_as::<f64>().map_err(raster_error)?;
    let flags = band.mask_flags().map_err(raster_error)?;
    let mask = if flags.is_all_valid() {
        None
    } else {
        Some(
            band.open_mask_band()
                .and_then(|mask| mask.read_band_as::<u8>())
                .map_err(raster_error)?,
        )
    };
    let nodata = band.no_data_value();
    let mut ids = vec![None; data.data().len()];
    let mut vertices = Vec::new();
    for (index, &z) in data.data().iter().enumerate() {
        if !z.is_finite()
            || nodata == Some(z)
            || mask.as_ref().is_some_and(|mask| mask.data()[index] == 0)
        {
            continue;
        }
        let (row, col) = (index / width, index % width);
        ids[index] = Some(vertices.len());
        vertices.push([x + (col as f64 + 0.5) * dx, y + (row as f64 + 0.5) * dy, z]);
    }

    let mut faces = Vec::new();
    for row in 0..height.saturating_sub(1) {
        for col in 0..width.saturating_sub(1) {
            let nw = row * width + col;
            let [a, b, c, d] = [nw, nw + 1, nw + width, nw + width + 1].map(|index| ids[index]);
            // Keep the NW–SE diagonal unless it would discard the three valid corners.
            let triangles = if a.is_some() && d.is_some() {
                [[a, c, d], [a, d, b]]
            } else {
                [[a, c, b], [b, c, d]]
            };
            for triangle in triangles {
                if let [Some(a), Some(b), Some(c)] = triangle {
                    faces.push(Face {
                        id: faces.len() as i64 + 1,
                        verts: vec![a, b, c],
                        part: "Terrain".to_owned(),
                    });
                }
            }
        }
    }
    if faces.is_empty() {
        return Err(invalid(
            "Terrain raster has no triangles with three valid cells.",
        ));
    }
    Ok(Mesh {
        format: MeshFormat::Raster,
        vertices,
        faces,
    })
}
