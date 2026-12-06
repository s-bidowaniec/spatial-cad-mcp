//! Close paired terrain contours with a source-vertex-preserving mantle and two caps.

mod intersection;

use crate::cad3d::clip_poly_edge;
use crate::mesh::{
    Face, Mesh, MeshFormat, analyze_mesh, cross3, dot3, sub3, triangle_weights, write_mesh_file,
};
use cad_envelope::{ToolError, publish_output};
use cad_sandbox::WorkspaceSandbox;
use geo::triangulate_delaunay::DelaunayTriangulationConfig;
use geo::{Area, Coord, LineString, Polygon, TriangulateDelaunay, Validation};
use rmcp::schemars;
use serde::{Deserialize, Serialize};
use std::path::Path;

type Point = [f64; 3];
type Triangle = [usize; 3];

const MAX_RING_VERTICES: usize = 512;

#[derive(Debug, Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct SolidParams {
    /// Lower ring of [x, y, z] points, 3 to 512 vertices. A repeated closing point is optional.
    pub lower: Vec<Point>,
    /// Upper ring of [x, y, z] points in the same winding and units, starting at the matching seam.
    /// Equal-length rings pair by index. Unequal-length rings pair by normalized XY perimeter.
    pub upper: Vec<Point>,
    /// New plain .obj filename under <workspace>/outputs.
    pub output_name: String,
}

#[derive(Serialize)]
pub(crate) struct SolidReport {
    pub output_path: String,
    pub vertex_count: usize,
    pub triangle_count: usize,
    pub cap_triangles: [usize; 2],
    pub mantle_triangles: usize,
    pub unique_edges: usize,
    pub boundary_edges: usize,
    pub non_manifold_edges: usize,
    pub watertight: bool,
    pub min_thickness: f64,
    pub volume: f64,
}

fn invalid(message: impl Into<String>) -> ToolError {
    ToolError::new("invalid_input", message)
}

pub(crate) fn build_and_publish(
    sandbox: &WorkspaceSandbox,
    params: SolidParams,
) -> Result<SolidReport, ToolError> {
    let SolidParams {
        lower,
        upper,
        output_name,
    } = params;
    publish_output(sandbox, &output_name, |output| {
        if !Path::new(&output_name)
            .extension()
            .and_then(|ext| ext.to_str())
            .is_some_and(|ext| ext.eq_ignore_ascii_case("obj"))
        {
            return Err(ToolError::new(
                "unsupported_format",
                "Choose an .obj output file.",
            ));
        }
        let (mesh, mut report) = build(lower, upper)?;
        write_mesh_file(&mesh, output)?;
        report.output_path = format!("outputs/{output_name}");
        Ok(report)
    })
}

fn open_ring(points: &mut Vec<Point>, label: &str) -> Result<(), ToolError> {
    if points.len() > 1 && points.first() == points.last() {
        points.pop();
    }
    if !(3..=MAX_RING_VERTICES).contains(&points.len())
        || points.iter().flatten().any(|v| !v.is_finite())
    {
        return Err(invalid(format!(
            "Supply 3 to {MAX_RING_VERTICES} finite XYZ vertices for the {label} ring."
        )));
    }
    Ok(())
}

fn xy([x, y, _]: Point) -> [f64; 2] {
    [x, y]
}

fn cap(ring: &[Point], offset: usize, label: &str) -> Result<(bool, Vec<Triangle>), ToolError> {
    let plan: Vec<_> = ring.iter().map(|&point| Coord::from(xy(point))).collect();
    let polygon = Polygon::new(LineString::new(plan.clone()), vec![]);
    let area = polygon.signed_area();
    if !area.is_finite() || area == 0.0 || !polygon.is_valid() {
        return Err(invalid(format!(
            "Supply a simple {label} XY ring with distinct vertices and positive area."
        )));
    }
    let facets = polygon
        .constrained_triangulation(DelaunayTriangulationConfig { snap_radius: 0.0 })
        .map_err(|error| {
            invalid(format!(
                "Could not triangulate the {label} contour: {error}"
            ))
        })?;
    let mut triangles = Vec::with_capacity(facets.len());
    for facet in facets {
        let mut ids = [0; 3];
        for (id, point) in ids.iter_mut().zip(facet.to_array()) {
            *id = plan.iter().position(|&p| p == point).ok_or_else(|| {
                invalid(format!(
                    "Triangulation of the {label} ring changed a contour vertex."
                ))
            })?;
        }
        let [a, b, c] = ids.map(|id| ring[id]);
        let normal_z = cross3(sub3(b, a), sub3(c, a))[2];
        if normal_z < 0.0 {
            ids.swap(1, 2);
        }
        if normal_z == 0.0 {
            return Err(invalid(format!(
                "Degenerate {label} cap triangle. Check the ring geometry."
            )));
        }
        triangles.push(ids.map(|id| id + offset));
    }
    if triangles.len() != ring.len() - 2 {
        return Err(invalid(format!(
            "Could not preserve all {label} contour edges in its cap."
        )));
    }
    Ok((area > 0.0, triangles))
}

fn perimeter(ring: &[Point]) -> Result<Vec<f64>, ToolError> {
    let mut stations = vec![0.0];
    for (&a, &b) in ring.iter().zip(ring.iter().cycle().skip(1)) {
        let [dx, dy, _] = sub3(b, a);
        stations.push(stations.last().unwrap() + dx.hypot(dy));
    }
    let total = stations[ring.len()];
    for station in &mut stations {
        *station /= total;
    }
    if stations
        .windows(2)
        .any(|p| p[0].partial_cmp(&p[1]) != Some(std::cmp::Ordering::Less))
    {
        return Err(invalid(
            "Use distinct contour vertices at the coordinate precision of the ring.",
        ));
    }
    Ok(stations)
}

fn interpolate(ring: &[Point], stations: &[f64], i: usize, station: f64) -> Point {
    let a = ring[i];
    let b = ring[(i + 1) % ring.len()];
    let t = (station - stations[i]) / (stations[i + 1] - stations[i]);
    if t == 1.0 {
        return b;
    }
    std::array::from_fn(|axis| a[axis] + t * (b[axis] - a[axis]))
}

struct Thickness {
    min: f64,
    origin: Point,
}

impl Thickness {
    fn check(&mut self, value: f64, [x, y]: [f64; 2]) -> Result<(), ToolError> {
        if !value.is_finite() || value <= 0.0 {
            let [ox, oy, _] = self.origin;
            return Err(invalid(format!(
                "Non-positive or unresolved thickness {value} at XY ({}, {}). Raise the upper contour or check ring correspondence.",
                x + ox,
                y + oy,
            )));
        }
        self.min = self.min.min(value);
        Ok(())
    }

    fn check_pair(&mut self, lower: Point, upper: Point) -> Result<(), ToolError> {
        self.check(upper[2] - lower[2], xy(lower))
    }
}

fn mantle(
    lower: &[Point],
    upper: &[Point],
    thickness: &mut Thickness,
) -> Result<Vec<Triangle>, ToolError> {
    let (nb, nt) = (lower.len(), upper.len());
    let mut faces = Vec::with_capacity(nb + nt);

    if nb == nt {
        for (i, (&bottom, &top)) in lower.iter().zip(upper).enumerate() {
            thickness.check_pair(bottom, top)?;
            let next = (i + 1) % nb;
            faces.extend([[i, next, nb + i], [next, nb + next, nb + i]]);
        }
        return Ok(faces);
    }

    // Merge the two perimeter station lists. A tie advances the lower ring first,
    // matching the equal-count diagonal and preserving all original vertices.
    let lower_stations = perimeter(lower)?;
    let upper_stations = perimeter(upper)?;
    thickness.check_pair(lower[0], upper[0])?;
    let (mut i, mut j) = (0, 0);
    while i < nb || j < nt {
        let (b, t) = (i % nb, nb + j % nt);
        if j == nt || (i < nb && lower_stations[i + 1] <= upper_stations[j + 1]) {
            let next = (i + 1) % nb;
            if j < nt {
                let top = interpolate(upper, &upper_stations, j, lower_stations[i + 1]);
                thickness.check_pair(lower[next], top)?;
            }
            faces.push([b, next, t]);
            i += 1;
        } else {
            let next = (j + 1) % nt;
            if i < nb {
                let bottom = interpolate(lower, &lower_stations, i, upper_stations[j + 1]);
                thickness.check_pair(bottom, upper[next])?;
            }
            faces.push([b, nb + next, t]);
            j += 1;
        }
    }
    Ok(faces)
}

fn cap_thickness(
    vertices: &[Point],
    lower: &[Triangle],
    upper: &[Triangle],
    thickness: &mut Thickness,
) -> Result<(), ToolError> {
    let lower: Vec<_> = lower.iter().map(|ids| ids.map(|id| vertices[id])).collect();
    for high_ids in upper {
        let high = high_ids.map(|id| vertices[id]);
        let high_xy = high.map(xy);
        for &low in &lower {
            if !intersection::bounds_overlap(&low, &high, 2) {
                continue;
            }
            let mut overlap = low.map(xy).to_vec();
            for i in 0..3 {
                overlap = clip_poly_edge(&overlap, high_xy[i], high_xy[(i + 1) % 3], 0.0);
            }
            // Cap elevations are affine on this convex overlap. Their difference
            // attains its minimum at one of its vertices, including edge crossings.
            for point in overlap {
                let elevation = |triangle: [Point; 3]| {
                    let (_, [_, u, v]) = triangle_weights(point, triangle);
                    let [a, b, c] = triangle;
                    a[2] + u * (b[2] - a[2]) + v * (c[2] - a[2])
                };
                thickness.check(elevation(high) - elevation(low), point)?;
            }
        }
    }
    Ok(())
}

fn build(mut lower: Vec<Point>, mut upper: Vec<Point>) -> Result<(Mesh, SolidReport), ToolError> {
    open_ring(&mut lower, "lower")?;
    open_ring(&mut upper, "upper")?;
    let origin = lower[0];
    let local: Vec<_> = lower
        .iter()
        .chain(&upper)
        .map(|&p| sub3(p, origin))
        .collect();
    if local
        .iter()
        .flatten()
        .any(|v| !v.is_finite() || v.abs() > 1e90)
    {
        return Err(invalid(
            "Contour coordinate range exceeds numeric limits. Check the units.",
        ));
    }
    let (bottom, top) = local.split_at(lower.len());
    let (ccw, lower_cap) = cap(bottom, 0, "lower")?;
    let (upper_ccw, upper_cap) = cap(top, lower.len(), "upper")?;
    if ccw != upper_ccw {
        return Err(invalid(
            "Supply both contours in the same winding around their matching seam.",
        ));
    }

    let mut thickness = Thickness {
        min: f64::INFINITY,
        origin,
    };
    let mantle = mantle(bottom, top, &mut thickness)?;
    cap_thickness(&local, &lower_cap, &upper_cap, &mut thickness)?;
    let cap_triangles = [lower_cap.len(), upper_cap.len()];
    let mantle_triangles = mantle.len();
    let mut faces = Vec::with_capacity(mantle_triangles + cap_triangles.iter().sum::<usize>());
    let parts = [
        ("lower_cap", lower_cap, true),
        ("upper_cap", upper_cap, false),
        ("mantle", mantle, !ccw),
    ];
    let mut volume_terms = Vec::with_capacity(faces.capacity());
    for (part, triangles, reverse) in parts {
        for mut ids in triangles {
            if reverse {
                ids.swap(1, 2);
            }
            let [a, b, c] = ids.map(|id| local[id]);
            if cross3(sub3(b, a), sub3(c, a)) == [0.0; 3] {
                return Err(invalid(format!(
                    "Degenerate {part} triangle at contour vertex {}. Check the ring geometry.",
                    ids[0] + 1
                )));
            }
            volume_terms.push(dot3(a, cross3(b, c)) / 6.0);
            faces.push(Face {
                id: faces.len() as i64 + 1,
                verts: ids.to_vec(),
                part: part.into(),
            });
        }
    }
    intersection::check_shell(&local, &faces)?;
    // Sum local signed tetrahedra with compensation to reduce cancellation.
    let (mut volume, mut rounding) = (0.0, 0.0);
    for term in volume_terms {
        let adjusted = term - rounding;
        let next = volume + adjusted;
        rounding = (next - volume) - adjusted;
        volume = next;
    }
    if !volume.is_finite() || volume <= 0.0 {
        return Err(invalid(
            "The oriented shell has no positive finite volume. Check ring correspondence.",
        ));
    }

    lower.extend(upper);
    let mesh = Mesh {
        format: MeshFormat::Obj,
        vertices: lower,
        faces,
    };
    let topology = analyze_mesh(&mesh).topology;
    if !topology.watertight || topology.euler_characteristic != 2 {
        return Err(invalid(
            "The shell is not closed with two incident faces per edge. Check the rings.",
        ));
    }
    let report = SolidReport {
        output_path: String::new(),
        vertex_count: mesh.vertices.len(),
        triangle_count: mesh.faces.len(),
        cap_triangles,
        mantle_triangles,
        unique_edges: topology.unique_edges,
        boundary_edges: topology.boundary_edges,
        non_manifold_edges: topology.non_manifold_edges,
        watertight: topology.watertight,
        min_thickness: thickness.min,
        volume,
    };
    Ok((mesh, report))
}
