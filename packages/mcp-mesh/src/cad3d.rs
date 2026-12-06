//! General-purpose 3D CAD surface geometry operations on `.2dm`/`.obj`/`.stl` meshes:
//! - `mesh_cut_plane`: exact mesh/plane intersection -> chained 3D DXF polylines (contours / arbitrary planes)
//! - `mesh_volumes_intersect`: exact cut/fill volume & zero-line overlay between two surfaces (no rasterization)
//! - `mesh_to_dxf`: export mesh faces (`3DFACE` per part/material) + 3D boundary polylines to DXF

use crate::mesh::Mesh;
use crate::terrain::{MIN_TWICE_AREA, twice_projected_area};
use cad_envelope::ToolError;
use rstar::{
    AABB, RTree,
    primitives::{GeomWithData, Line, Rectangle},
};
use serde::Serialize;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::path::Path;

fn round3(v: f64) -> f64 {
    (v * 1000.0).round() / 1000.0
}

fn round4(v: f64) -> f64 {
    (v * 10_000.0).round() / 10_000.0
}

pub(crate) enum DxfUnits {
    Unspecified = 0,
    Meters = 6,
}

/// Write 3D polylines and singleton points as an R12 ASCII DXF file.
pub(crate) fn write_dxf_polylines_3d(
    lines: &[(&str, &[[f64; 3]], bool)],
    output_path: &Path,
    units: DxfUnits,
) -> Result<(), ToolError> {
    let mut layers: BTreeSet<&str> = BTreeSet::new();
    let mut min_pt = [f64::INFINITY; 3];
    let mut max_pt = [f64::NEG_INFINITY; 3];
    for &(layer, pts, _) in lines {
        layers.insert(layer);
        for p in pts {
            for k in 0..3 {
                min_pt[k] = min_pt[k].min(p[k]);
                max_pt[k] = max_pt[k].max(p[k]);
            }
        }
    }

    let mut out = String::new();
    out.push_str(&format!(
        "0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1009\n9\n$INSUNITS\n70\n{}\n",
        units as u8
    ));
    if min_pt[0].is_finite() {
        out.push_str(&format!(
            "9\n$EXTMIN\n10\n{}\n20\n{}\n30\n{}\n9\n$EXTMAX\n10\n{}\n20\n{}\n30\n{}\n",
            min_pt[0], min_pt[1], min_pt[2], max_pt[0], max_pt[1], max_pt[2]
        ));
    }
    out.push_str("0\nENDSEC\n0\nSECTION\n2\nTABLES\n0\nTABLE\n2\nLAYER\n");
    for layer in &layers {
        out.push_str(&format!("0\nLAYER\n2\n{layer}\n70\n0\n62\n7\n6\nCONTINUOUS\n"));
    }
    out.push_str("0\nENDTAB\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n");

    for &(layer, pts, closed) in lines {
        if let [[x, y, z]] = pts {
            out.push_str(&format!("0\nPOINT\n8\n{layer}\n10\n{x}\n20\n{y}\n30\n{z}\n"));
            continue;
        }
        if pts.len() < 2 {
            continue;
        }
        let flag = 8 | if closed { 1 } else { 0 };
        out.push_str(&format!(
            "0\nPOLYLINE\n8\n{layer}\n66\n1\n10\n0.0\n20\n0.0\n30\n0.0\n70\n{flag}\n"
        ));
        for p in pts {
            out.push_str(&format!(
                "0\nVERTEX\n8\n{layer}\n10\n{}\n20\n{}\n30\n{}\n70\n32\n",
                p[0], p[1], p[2]
            ));
        }
        out.push_str(&format!("0\nSEQEND\n8\n{layer}\n"));
    }
    out.push_str("0\nENDSEC\n0\nEOF\n");

    std::fs::write(output_path, out).map_err(|e| {
        ToolError::new("internal_error", format!("Failed writing DXF output: {e}"))
    })
}

/// Chain undirected segments `(a, b)` into deterministic open paths and closed loops.
fn chain_segments<K: Copy + Ord + std::hash::Hash>(segments: &[(K, K)]) -> Vec<Vec<K>> {
    let mut adj: BTreeMap<K, Vec<usize>> = BTreeMap::new();
    let mut seen: BTreeSet<(K, K)> = BTreeSet::new();
    let mut edges: Vec<(K, K)> = Vec::new();
    for &(a, b) in segments {
        if a == b {
            continue;
        }
        let key = if a <= b { (a, b) } else { (b, a) };
        if !seen.insert(key) {
            continue;
        }
        let idx = edges.len();
        edges.push((a, b));
        adj.entry(a).or_default().push(idx);
        adj.entry(b).or_default().push(idx);
    }

    let mut used = vec![false; edges.len()];
    let mut chains = Vec::new();

    let walk = |start: K, first_e: usize, used: &mut [bool]| -> Vec<K> {
        let mut chain = vec![start];
        let mut cur = start;
        let mut eidx = Some(first_e);
        while let Some(ei) = eidx {
            used[ei] = true;
            let (a, b) = edges[ei];
            let nxt = if a == cur { b } else { a };
            chain.push(nxt);
            cur = nxt;
            let deg = adj.get(&cur).map_or(0, Vec::len);
            if deg != 2 {
                break;
            }
            eidx = adj[&cur].iter().copied().find(|&e| !used[e]);
        }
        chain
    };

    // Open chains start at degree != 2
    let keys: Vec<K> = adj.keys().copied().collect();
    for v in keys {
        if adj[&v].len() != 2 {
            let es = adj[&v].clone();
            for e in es {
                if !used[e] {
                    chains.push(walk(v, e, &mut used));
                }
            }
        }
    }
    // Remaining are closed rings
    for (e, &(a, _)) in edges.iter().enumerate() {
        if !used[e] {
            chains.push(walk(a, e, &mut used));
        }
    }
    chains
}

/// Triangulate all faces of a mesh (quads split along diagonal 0-2).
pub(crate) fn mesh_triangles(mesh: &Mesh) -> Vec<[usize; 3]> {
    let mut tris = Vec::with_capacity(mesh.faces.len());
    for f in &mesh.faces {
        if f.verts.len() == 3 {
            tris.push([f.verts[0], f.verts[1], f.verts[2]]);
        } else if f.verts.len() >= 4 {
            for k in 1..f.verts.len() - 1 {
                tris.push([f.verts[0], f.verts[k], f.verts[k + 1]]);
            }
        }
    }
    tris
}

// ---------- mesh_cut_plane ----------

#[derive(Debug, Clone, Copy)]
pub struct Plane3D {
    pub origin: [f64; 3],
    pub normal: [f64; 3],
}

impl Plane3D {
    pub fn horizontal(z: f64) -> Self {
        Self {
            origin: [0.0, 0.0, z],
            normal: [0.0, 0.0, 1.0],
        }
    }

    pub fn from_point_normal(origin: [f64; 3], normal: [f64; 3]) -> Result<Self, ToolError> {
        let len = (normal[0] * normal[0] + normal[1] * normal[1] + normal[2] * normal[2]).sqrt();
        if !len.is_finite() || len <= 1e-12 {
            return Err(ToolError::new(
                "invalid_input",
                "Plane normal vector must be finite and non-zero.",
            ));
        }
        Ok(Self {
            origin,
            normal: [normal[0] / len, normal[1] / len, normal[2] / len],
        })
    }

    pub fn from_three_points(p1: [f64; 3], p2: [f64; 3], p3: [f64; 3]) -> Result<Self, ToolError> {
        let u = [p2[0] - p1[0], p2[1] - p1[1], p2[2] - p1[2]];
        let v = [p3[0] - p1[0], p3[1] - p1[1], p3[2] - p1[2]];
        let n = [
            u[1] * v[2] - u[2] * v[1],
            u[2] * v[0] - u[0] * v[2],
            u[0] * v[1] - u[1] * v[0],
        ];
        let scale = (u[0] * u[0] + u[1] * u[1] + u[2] * u[2])
            .max(v[0] * v[0] + v[1] * v[1] + v[2] * v[2]);
        let nlen = (n[0] * n[0] + n[1] * n[1] + n[2] * n[2]).sqrt();
        if scale <= 1e-18 || nlen <= 1e-9 * scale {
            return Err(ToolError::new(
                "invalid_input",
                "The three plane points are collinear (or nearly collinear).",
            ));
        }
        Self::from_point_normal(p1, n)
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct CutPlaneReport {
    pub polyline_count: usize,
    pub closed_count: usize,
    pub total_length_3d: f64,
    pub triangles_cut: usize,
    pub coplanar_triangles: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
enum CutKey {
    Vert(usize),
    Edge(usize, usize),
}

pub(crate) type Polylines = Vec<(Vec<[f64; 3]>, bool)>;

pub(crate) fn export_polylines(
    polylines: &Polylines,
    layer: &str,
    output: &Path,
) -> Result<(), ToolError> {
    let refs = polylines
        .iter()
        .map(|(pts, closed)| (layer, pts.as_slice(), *closed))
        .collect::<Vec<_>>();
    write_dxf_polylines_3d(&refs, output, DxfUnits::Meters)
}

/// Cut a surface mesh with an arbitrary 3D plane and chain the resulting lines.
pub fn cut_mesh_with_plane(
    mesh: &Mesh,
    plane: Plane3D,
) -> Result<(CutPlaneReport, Polylines), ToolError> {
    if mesh.vertices.is_empty() {
        return Err(ToolError::new("invalid_input", "Mesh has no vertices."));
    }
    let (polylines, mut report) = plane_polylines(mesh, plane);
    report.total_length_3d = round3(report.total_length_3d);
    let polylines = polylines
        .into_iter()
        .map(|line| (line.points, line.closed))
        .collect();
    Ok((report, polylines))
}

#[derive(Debug, Serialize)]
pub(crate) struct CutPolyline {
    pub points: Vec<[f64; 3]>,
    pub closed: bool,
}

/// Intersect an already validated nonempty mesh in memory.
pub(crate) fn plane_polylines(mesh: &Mesh, plane: Plane3D) -> (Vec<CutPolyline>, CutPlaneReport) {
    let origin = mesh.vertices[0];
    let local_plane_origin = [
        plane.origin[0] - origin[0],
        plane.origin[1] - origin[1],
        plane.origin[2] - origin[2],
    ];
    let tol = 1e-7;
    let dists: Vec<f64> = mesh
        .vertices
        .iter()
        .map(|v| {
            let d = (v[0] - origin[0] - local_plane_origin[0]) * plane.normal[0]
                + (v[1] - origin[1] - local_plane_origin[1]) * plane.normal[1]
                + (v[2] - origin[2] - local_plane_origin[2]) * plane.normal[2];
            if d.abs() <= tol { 0.0 } else { d }
        })
        .collect();
    let signs: Vec<i8> = dists
        .iter()
        .map(|&d| if d > 0.0 { 1 } else if d < 0.0 { -1 } else { 0 })
        .collect();

    let tris = mesh_triangles(mesh);
    let mut points: HashMap<CutKey, [f64; 3]> = HashMap::new();
    let mut segments: Vec<(CutKey, CutKey)> = Vec::new();
    let mut coplanar = 0usize;

    for t in tris {
        let s = [signs[t[0]], signs[t[1]], signs[t[2]]];
        if (s[0] > 0 && s[1] > 0 && s[2] > 0) || (s[0] < 0 && s[1] < 0 && s[2] < 0) {
            continue;
        }
        if s[0] == 0 && s[1] == 0 && s[2] == 0 {
            coplanar += 1;
            continue;
        }
        let mut keys: Vec<CutKey> = Vec::with_capacity(3);
        for i in 0..3 {
            let a = t[i];
            let b = t[(i + 1) % 3];
            if s[i] == 0 {
                let k = CutKey::Vert(a);
                points.entry(k).or_insert_with(|| mesh.vertices[a]);
                if !keys.contains(&k) {
                    keys.push(k);
                }
            }
            if s[i] * s[(i + 1) % 3] < 0 {
                let k = if a < b {
                    CutKey::Edge(a, b)
                } else {
                    CutKey::Edge(b, a)
                };
                points.entry(k).or_insert_with(|| {
                    let frac = dists[a] / (dists[a] - dists[b]);
                    let va = mesh.vertices[a];
                    let vb = mesh.vertices[b];
                    [
                        va[0] + frac * (vb[0] - va[0]),
                        va[1] + frac * (vb[1] - va[1]),
                        va[2] + frac * (vb[2] - va[2]),
                    ]
                });
                if !keys.contains(&k) {
                    keys.push(k);
                }
            }
        }
        if keys.len() == 2 && points[&keys[0]] != points[&keys[1]] {
            segments.push((keys[0], keys[1]));
        }
    }

    let chains = chain_segments(&segments);
    let mut polylines = Vec::with_capacity(chains.len());
    let mut total_len = 0.0;
    let mut closed_count = 0usize;

    for ch in chains {
        let closed = ch.len() > 2 && ch.first() == ch.last();
        let mut pts: Vec<[f64; 3]> = ch.iter().map(|k| points[k]).collect();
        for w in pts.windows(2) {
            let dx = w[1][0] - w[0][0];
            let dy = w[1][1] - w[0][1];
            let dz = w[1][2] - w[0][2];
            total_len += (dx * dx + dy * dy + dz * dz).sqrt();
        }
        if closed {
            pts.pop(); // DXF closed flag closes last -> first automatically
            closed_count += 1;
        }
        polylines.push(CutPolyline {
            points: pts,
            closed,
        });
    }

    let report = CutPlaneReport {
        polyline_count: polylines.len(),
        closed_count,
        total_length_3d: total_len,
        triangles_cut: segments.len(),
        coplanar_triangles: coplanar,
    };
    (polylines, report)
}

// ---------- mesh_volumes_intersect ----------

#[derive(Debug, Clone, Serialize)]
pub struct VolumesIntersectReport {
    pub surface_a_area: f64,
    pub surface_b_area: f64,
    pub exclusive_a_area: f64,
    pub exclusive_b_area: f64,
    pub common_area: f64,
    pub fill_area: f64,
    pub cut_area: f64,
    pub coplanar_area: f64,
    pub fill_volume: f64,
    pub cut_volume: f64,
    pub net_volume: f64,
    pub dz_min: Option<f64>,
    pub dz_max: Option<f64>,
    pub zero_line_count: usize,
    pub zero_line_length_2d: f64,
    pub overlap_pieces: usize,
}

struct Tri25D {
    xy: [[f64; 2]; 3], // CCW in local XY
    aabb: AABB<[f64; 2]>,
    area: f64,
    plane: [f64; 3], // z = plane[0]*x + plane[1]*y + plane[2]
}

fn build_tri25d(mesh: &Mesh, origin: [f64; 3]) -> Vec<Tri25D> {
    let tris = mesh_triangles(mesh);
    let mut out = Vec::with_capacity(tris.len());
    for t in tris {
        let world = t.map(|index| mesh.vertices[index]);
        let cross = twice_projected_area(world);
        if !cross.is_finite()
            || cross.abs() < MIN_TWICE_AREA
            || !world.iter().flatten().all(|coordinate| coordinate.is_finite())
        {
            continue;
        }
        let mut p = world.map(|[x, y, z]| [x - origin[0], y - origin[1], z - origin[2]]);
        if cross < 0.0 {
            p.swap(1, 2);
        }
        let ux = p[1][0] - p[0][0];
        let uy = p[1][1] - p[0][1];
        let uz = p[1][2] - p[0][2];
        let vx = p[2][0] - p[0][0];
        let vy = p[2][1] - p[0][1];
        let vz = p[2][2] - p[0][2];
        let det = ux * vy - uy * vx;
        let a = (uz * vy - uy * vz) / det;
        let b = (ux * vz - uz * vx) / det;
        let c = p[0][2] - a * p[0][0] - b * p[0][1];
        let min_x = p[0][0].min(p[1][0]).min(p[2][0]);
        let min_y = p[0][1].min(p[1][1]).min(p[2][1]);
        let max_x = p[0][0].max(p[1][0]).max(p[2][0]);
        let max_y = p[0][1].max(p[1][1]).max(p[2][1]);
        out.push(Tri25D {
            xy: [[p[0][0], p[0][1]], [p[1][0], p[1][1]], [p[2][0], p[2][1]]],
            aabb: AABB::from_corners([min_x, min_y], [max_x, max_y]),
            area: cross.abs() / 2.0,
            plane: [a, b, c],
        });
    }
    out
}

/// Sutherland-Hodgman clip of a convex 2D polygon against a CCW half-plane (edge a -> b).
pub(crate) fn clip_poly_edge(
    poly: &[[f64; 2]],
    a: [f64; 2],
    b: [f64; 2],
    tolerance: f64,
) -> Vec<[f64; 2]> {
    let mut out = Vec::new();
    let n = poly.len();
    if n == 0 {
        return out;
    }
    let ex = b[0] - a[0];
    let ey = b[1] - a[1];
    let side = |p: [f64; 2]| -> f64 { ex * (p[1] - a[1]) - ey * (p[0] - a[0]) };

    for i in 0..n {
        let cur = poly[i];
        let nxt = poly[(i + 1) % n];
        let sc = side(cur);
        let sn = side(nxt);
        let in_c = sc >= -tolerance;
        let in_n = sn >= -tolerance;
        if in_c {
            out.push(cur);
        }
        if in_c != in_n {
            let denom = sc - sn;
            if denom.abs() > tolerance * 1e-6 {
                let t = (sc / denom).clamp(0.0, 1.0);
                out.push([cur[0] + t * (nxt[0] - cur[0]), cur[1] + t * (nxt[1] - cur[1])]);
            }
        }
    }
    out
}

fn clip_convex_by_val(poly: &[[f64; 2]], vals: &[f64]) -> Vec<[f64; 2]> {
    let mut out = Vec::new();
    let n = poly.len();
    for i in 0..n {
        let j = (i + 1) % n;
        if vals[i] >= 0.0 {
            out.push(poly[i]);
        }
        if (vals[i] >= 0.0) != (vals[j] >= 0.0) {
            let t = vals[i] / (vals[i] - vals[j]);
            out.push([
                poly[i][0] + t * (poly[j][0] - poly[i][0]),
                poly[i][1] + t * (poly[j][1] - poly[i][1]),
            ]);
        }
    }
    out
}

fn poly_area_and_centroid(poly: &[[f64; 2]]) -> (f64, [f64; 2]) {
    let n = poly.len();
    if n < 3 {
        return (0.0, [0.0, 0.0]);
    }
    let mut a2 = 0.0;
    let mut cx = 0.0;
    let mut cy = 0.0;
    for i in 0..n {
        let p = poly[i];
        let q = poly[(i + 1) % n];
        let cross = p[0] * q[1] - q[0] * p[1];
        a2 += cross;
        cx += (p[0] + q[0]) * cross;
        cy += (p[1] + q[1]) * cross;
    }
    let area = 0.5 * a2.abs();
    if area <= 1e-14 {
        return (0.0, [0.0, 0.0]);
    }
    (area, [cx / (3.0 * a2), cy / (3.0 * a2)])
}

fn xy_key([x, y]: [f64; 2]) -> [i64; 2] {
    [(x * 1e5).round() as i64, (y * 1e5).round() as i64]
}

fn zero_segment(poly: &[[f64; 2]], values: &[f64]) -> Option<[[f64; 2]; 2]> {
    let mut points = Vec::new();
    for (i, &v) in values.iter().enumerate() {
        let j = (i + 1) % poly.len();
        let next = values[j];
        if v == 0.0 {
            points.push(poly[i]);
        } else if next != 0.0 && (v > 0.0) != (next > 0.0) {
            let t = v / (v - next);
            let [x, y] = poly[i];
            points.push([x + t * (poly[j][0] - x), y + t * (poly[j][1] - y)]);
        }
    }

    let mut longest = 1e-6;
    let mut segment = None;
    for (i, &p) in points.iter().enumerate() {
        for &q in &points[i + 1..] {
            let distance = (q[0] - p[0]).hypot(q[1] - p[1]);
            if distance > longest {
                longest = distance;
                segment = Some([p, q]);
            }
        }
    }
    segment
}

fn trace_equal_rim(
    poly: &[[f64; 2]],
    values: &[f64],
    equal_edges: &RTree<Line<[f64; 2]>>,
    mut add_segment: impl FnMut([[f64; 2]; 2]),
) {
    const EDGE_EPS: f64 = 1e-6;
    for (i, &[x, y]) in poly.iter().enumerate() {
        let j = (i + 1) % poly.len();
        let [end_x, end_y] = poly[j];
        let length = (end_x - x).hypot(end_y - y);
        let (height, end_height) = (values[i], values[j]);
        if length <= EDGE_EPS || (height == 0.0 && end_height == 0.0) {
            // An exact zero edge is already covered by zero_segment.
            continue;
        }

        let dx = (end_x - x) / length;
        let dy = (end_y - y) / length;
        let envelope = AABB::from_corners(
            [x.min(end_x) - EDGE_EPS, y.min(end_y) - EDGE_EPS],
            [x.max(end_x) + EDGE_EPS, y.max(end_y) + EDGE_EPS],
        );
        let project = |[px, py]: [f64; 2]| {
            let (rx, ry) = (px - x, py - y);
            (rx * dx + ry * dy, rx * dy - ry * dx)
        };
        let point_at = |distance| [x + distance * dx, y + distance * dy];

        for edge in equal_edges.locate_in_envelope_intersecting(&envelope) {
            let (start, start_offset) = project(edge.from);
            let (end, end_offset) = project(edge.to);
            // Both polygons are CCW, so neighbors traverse their shared edge
            // in opposite directions. Clip to the interval common to both.
            if start <= end || start_offset.abs() > EDGE_EPS || end_offset.abs() > EDGE_EPS {
                continue;
            }
            let lo = end.max(0.0);
            let hi = start.min(length);
            if hi - lo <= EDGE_EPS {
                continue;
            }

            if (height < 0.0 && end_height > 0.0) || (height > 0.0 && end_height < 0.0) {
                let crossing = length * height / (height - end_height);
                if lo + EDGE_EPS < crossing && crossing < hi - EDGE_EPS {
                    // Give the crossing and the rim a shared endpoint for chaining.
                    add_segment([point_at(lo), point_at(crossing)]);
                    add_segment([point_at(crossing), point_at(hi)]);
                    continue;
                }
            }
            add_segment([point_at(lo), point_at(hi)]);
        }
    }
}

/// Exact non-rasterized overlay of two 2.5D surfaces (A = baseline, B = comparison):
/// computes exact fill/cut volumes, areas, dz range, and zero-lines (zB = zA).
pub fn overlay_volumes_and_intersect(
    surf_a: &Mesh,
    surf_b: &Mesh,
    height_tol: f64,
    require_overlap: bool,
) -> Result<(VolumesIntersectReport, Polylines), ToolError> {
    if surf_a.vertices.is_empty() || surf_b.vertices.is_empty() {
        return Err(ToolError::new(
            "invalid_input",
            "Both surfaces must contain vertices.",
        ));
    }
    let origin = surf_a
        .faces
        .first()
        .map_or(surf_a.vertices[0], |face| surf_a.vertices[face.verts[0]]);
    let tris_a = build_tri25d(surf_a, origin);
    let tris_b = build_tri25d(surf_b, origin);
    let area_a = tris_a.iter().map(|tri| tri.area).sum::<f64>();
    let area_b = tris_b.iter().map(|tri| tri.area).sum::<f64>();
    let index_b = RTree::bulk_load(
        tris_b
            .iter()
            .enumerate()
            .map(|(index, tri)| GeomWithData::new(Rectangle::from_aabb(tri.aabb), index))
            .collect(),
    );

    let mut common_area = 0.0;
    let mut fill_area = 0.0;
    let mut cut_area = 0.0;
    let mut coplanar_area = 0.0;
    let mut fill_vol = 0.0;
    let mut cut_vol = 0.0;
    let mut dz_min = f64::INFINITY;
    let mut dz_max = f64::NEG_INFINITY;
    let mut overlap_pieces = 0usize;
    let eff_tol = height_tol.max(1e-6);
    let mut equal_edges = Vec::new();
    let mut line_candidates = Vec::new();

    // Weld zero-line endpoints at 1e-5 m in local XY
    let mut zpt_map: HashMap<[i64; 2], usize> = HashMap::new();
    let mut zpt_sum: Vec<[f64; 3]> = Vec::new();
    let mut zpt_cnt: Vec<usize> = Vec::new();
    let mut zero_segs: Vec<(usize, usize)> = Vec::new();

    let mut intern_zpt = |pt: [f64; 3]| -> usize {
        let key = xy_key([pt[0], pt[1]]);
        let idx = *zpt_map.entry(key).or_insert_with(|| {
            let id = zpt_sum.len();
            zpt_sum.push([0.0; 3]);
            zpt_cnt.push(0);
            id
        });
        zpt_sum[idx][0] += pt[0];
        zpt_sum[idx][1] += pt[1];
        zpt_sum[idx][2] += pt[2];
        zpt_cnt[idx] += 1;
        idx
    };

    for ta in &tris_a {
        let mut candidates = index_b
            .locate_in_envelope_intersecting(&ta.aabb)
            .map(|entry| entry.data)
            .collect::<Vec<_>>();
        candidates.sort_unstable();
        for candidate in candidates {
            let tb = &tris_b[candidate];
            // Exact triangle-triangle intersection in 2D via Sutherland-Hodgman
            let mut poly = ta.xy.to_vec();
            for e in 0..3 {
                poly = clip_poly_edge(&poly, tb.xy[e], tb.xy[(e + 1) % 3], 1e-12);
                if poly.len() < 3 {
                    break;
                }
            }
            if poly.len() < 3 {
                continue;
            }
            let (area, centroid) = poly_area_and_centroid(&poly);
            if area <= 1e-10 {
                continue;
            }
            overlap_pieces += 1;
            common_area += area;

            let coef = [
                tb.plane[0] - ta.plane[0],
                tb.plane[1] - ta.plane[1],
                tb.plane[2] - ta.plane[2],
            ];
            let vals: Vec<f64> = poly
                .iter()
                .map(|p| {
                    let v = coef[0] * p[0] + coef[1] * p[1] + coef[2];
                    if v.abs() <= 1e-6 { 0.0 } else { v }
                })
                .collect();
            let vmin = vals.iter().copied().fold(f64::INFINITY, f64::min);
            let vmax = vals.iter().copied().fold(f64::NEG_INFINITY, f64::max);
            dz_min = dz_min.min(vmin);
            dz_max = dz_max.max(vmax);

            if (-vmin).max(vmax) <= eff_tol {
                coplanar_area += area;
                for (&from, &to) in poly.iter().zip(poly.iter().cycle().skip(1)) {
                    if from != to {
                        equal_edges.push(Line::new(from, to));
                    }
                }
                continue;
            }

            if vmin >= 0.0 {
                let dc = coef[0] * centroid[0] + coef[1] * centroid[1] + coef[2];
                fill_area += area;
                fill_vol += area * dc;
            } else if vmax <= 0.0 {
                let dc = coef[0] * centroid[0] + coef[1] * centroid[1] + coef[2];
                cut_area += area;
                cut_vol -= area * dc;
            } else {
                // Mixed sign: clip along d = 0 for exact fill & cut sub-polygons
                let pos_poly = clip_convex_by_val(&poly, &vals);
                let neg_vals: Vec<f64> = vals.iter().map(|v| -v).collect();
                let neg_poly = clip_convex_by_val(&poly, &neg_vals);
                let (ap, cp) = poly_area_and_centroid(&pos_poly);
                if ap > 1e-12 {
                    fill_area += ap;
                    fill_vol += ap * (coef[0] * cp[0] + coef[1] * cp[1] + coef[2]);
                }
                let (an, cn) = poly_area_and_centroid(&neg_poly);
                if an > 1e-12 {
                    cut_area += an;
                    cut_vol -= an * (coef[0] * cn[0] + coef[1] * cn[1] + coef[2]);
                }
            }

            line_candidates.push((poly, vals, ta.plane));
        }
    }
    if require_overlap && overlap_pieces == 0 {
        return Err(ToolError::new(
            "invalid_input",
            "Surfaces have no positive-area overlap.",
        ));
    }

    // Trace crossings from the integration values and rims from shared edges.
    let equal_edges = RTree::bulk_load(equal_edges);
    for (poly, values, plane) in line_candidates {
        let mut add_segment = |segment: [[f64; 2]; 2]| {
            let [a, b] =
                segment.map(|[x, y]| intern_zpt([x, y, plane[0] * x + plane[1] * y + plane[2]]));
            if a != b {
                zero_segs.push((a, b));
            }
        };
        if let Some(segment) = zero_segment(&poly, &values) {
            add_segment(segment);
        }
        if equal_edges.size() > 0 {
            trace_equal_rim(&poly, &values, &equal_edges, add_segment);
        }
    }

    let zpts_world: Vec<[f64; 3]> = zpt_sum
        .iter()
        .zip(&zpt_cnt)
        .map(|(s, &c)| {
            [
                s[0] / c as f64 + origin[0],
                s[1] / c as f64 + origin[1],
                s[2] / c as f64 + origin[2],
            ]
        })
        .collect();
    let chains = chain_segments(&zero_segs);
    let mut zero_lines: Vec<(Vec<[f64; 3]>, bool)> = Vec::with_capacity(chains.len());
    let mut zero_len_2d = 0.0;
    for ch in chains {
        let closed = ch.len() > 2 && ch.first() == ch.last();
        let mut pts: Vec<[f64; 3]> = ch.iter().map(|&i| zpts_world[i]).collect();
        for w in pts.windows(2) {
            zero_len_2d += (w[1][0] - w[0][0]).hypot(w[1][1] - w[0][1]);
        }
        if closed {
            pts.pop();
        }
        zero_lines.push((pts, closed));
    }

    let report = VolumesIntersectReport {
        surface_a_area: round3(area_a),
        surface_b_area: round3(area_b),
        exclusive_a_area: round3((area_a - common_area).max(0.0)),
        exclusive_b_area: round3((area_b - common_area).max(0.0)),
        common_area: round3(common_area),
        fill_area: round3(fill_area),
        cut_area: round3(cut_area),
        coplanar_area: round3(coplanar_area),
        fill_volume: round3(fill_vol),
        cut_volume: round3(cut_vol),
        net_volume: round3(fill_vol - cut_vol),
        dz_min: dz_min.is_finite().then_some(round4(dz_min)),
        dz_max: dz_max.is_finite().then_some(round4(dz_max)),
        zero_line_count: zero_lines.len(),
        zero_line_length_2d: round3(zero_len_2d),
        overlap_pieces,
    };
    Ok((report, zero_lines))
}

// ---------- mesh_to_dxf ----------

#[derive(Debug, Clone, Serialize)]
pub struct MeshToDxfReport {
    pub face_count: usize,
    pub layer_count: usize,
    pub boundary_loops: usize,
    pub faces_per_layer: BTreeMap<String, usize>,
}

/// Export a mesh (`.2dm`/`.obj`/`.stl`) to an ASCII DXF file with `3DFACE`
/// entities (one layer per part/material) and optional 3D boundary polylines.
pub fn export_mesh_to_dxf(
    mesh: &Mesh,
    include_boundary: bool,
    output_dxf: &Path,
) -> Result<MeshToDxfReport, ToolError> {
    let mut layers: BTreeSet<String> = BTreeSet::new();
    let mut faces_per_layer: BTreeMap<String, usize> = BTreeMap::new();
    let mut min_pt = [f64::INFINITY; 3];
    let mut max_pt = [f64::NEG_INFINITY; 3];

    for v in &mesh.vertices {
        for k in 0..3 {
            min_pt[k] = min_pt[k].min(v[k]);
            max_pt[k] = max_pt[k].max(v[k]);
        }
    }

    let sanitize_layer = |raw: &str| -> String {
        let s: String = raw
            .chars()
            .map(|c| {
                if c.is_ascii_alphanumeric() || c == '_' || c == '-' {
                    c
                } else {
                    '_'
                }
            })
            .collect();
        if s.is_empty() { "0".to_string() } else { s }
    };

    for f in &mesh.faces {
        let lname = sanitize_layer(&f.part);
        layers.insert(lname.clone());
        *faces_per_layer.entry(lname).or_insert(0) += 1;
    }

    let boundary_chains = if include_boundary {
        let mut edge_counts: HashMap<(usize, usize), usize> = HashMap::new();
        for f in &mesh.faces {
            let nv = f.verts.len();
            for k in 0..nv {
                let a = f.verts[k];
                let b = f.verts[(k + 1) % nv];
                let key = if a <= b { (a, b) } else { (b, a) };
                *edge_counts.entry(key).or_insert(0) += 1;
            }
        }
        let b_segs: Vec<(usize, usize)> = edge_counts
            .into_iter()
            .filter_map(|(e, c)| (c == 1).then_some(e))
            .collect();
        let chains = chain_segments(&b_segs);
        if !chains.is_empty() {
            layers.insert("BOUNDARY".to_string());
        }
        chains
    } else {
        Vec::new()
    };

    let mut out = String::new();
    out.push_str("0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1009\n9\n$INSUNITS\n70\n6\n");
    if min_pt[0].is_finite() {
        out.push_str(&format!(
            "9\n$EXTMIN\n10\n{}\n20\n{}\n30\n{}\n9\n$EXTMAX\n10\n{}\n20\n{}\n30\n{}\n",
            min_pt[0], min_pt[1], min_pt[2], max_pt[0], max_pt[1], max_pt[2]
        ));
    }
    out.push_str("0\nENDSEC\n0\nSECTION\n2\nTABLES\n0\nTABLE\n2\nLAYER\n");
    for layer in &layers {
        out.push_str(&format!("0\nLAYER\n2\n{layer}\n70\n0\n62\n7\n6\nCONTINUOUS\n"));
    }
    out.push_str("0\nENDTAB\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n");

    let mut written_faces = 0usize;
    for f in &mesh.faces {
        if f.verts.len() < 3 {
            continue;
        }
        let lname = sanitize_layer(&f.part);
        let p0 = mesh.vertices[f.verts[0]];
        let p1 = mesh.vertices[f.verts[1]];
        let p2 = mesh.vertices[f.verts[2]];
        let p3 = if f.verts.len() >= 4 {
            mesh.vertices[f.verts[3]]
        } else {
            p2
        };
        out.push_str(&format!(
            "0\n3DFACE\n8\n{lname}\n\
             10\n{}\n20\n{}\n30\n{}\n\
             11\n{}\n21\n{}\n31\n{}\n\
             12\n{}\n22\n{}\n32\n{}\n\
             13\n{}\n23\n{}\n33\n{}\n",
            p0[0], p0[1], p0[2], p1[0], p1[1], p1[2], p2[0], p2[1], p2[2], p3[0], p3[1], p3[2]
        ));
        written_faces += 1;
    }

    for ch in &boundary_chains {
        let closed = ch.len() > 2 && ch.first() == ch.last();
        let slice = if closed { &ch[..ch.len() - 1] } else { ch.as_slice() };
        if slice.len() < 2 {
            continue;
        }
        let flag = 8 | if closed { 1 } else { 0 };
        out.push_str(&format!(
            "0\nPOLYLINE\n8\nBOUNDARY\n66\n1\n10\n0.0\n20\n0.0\n30\n0.0\n70\n{flag}\n"
        ));
        for &vi in slice {
            let p = mesh.vertices[vi];
            out.push_str(&format!(
                "0\nVERTEX\n8\nBOUNDARY\n10\n{}\n20\n{}\n30\n{}\n70\n32\n",
                p[0], p[1], p[2]
            ));
        }
        out.push_str("0\nSEQEND\n8\nBOUNDARY\n");
    }

    out.push_str("0\nENDSEC\n0\nEOF\n");
    std::fs::write(output_dxf, out).map_err(|e| {
        ToolError::new("internal_error", format!("Failed writing DXF output: {e}"))
    })?;

    Ok(MeshToDxfReport {
        face_count: written_faces,
        layer_count: layers.len(),
        boundary_loops: boundary_chains.len(),
        faces_per_layer,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::mesh::{Face, MeshFormat};

    fn surface(vertices: &[[f64; 3]], faces: &[&[usize]]) -> Mesh {
        Mesh {
            format: MeshFormat::Sms2dm,
            vertices: vertices.to_vec(),
            faces: faces
                .iter()
                .enumerate()
                .map(|(index, verts)| Face {
                    id: index as i64 + 1,
                    verts: verts.to_vec(),
                    part: "Terrain".into(),
                })
                .collect(),
        }
    }

    fn assert_segments(lines: &Polylines, expected: &[[[f64; 2]; 2]]) {
        let segment_key = |segment: [[f64; 2]; 2]| {
            let mut segment = segment.map(xy_key);
            segment.sort_unstable();
            segment
        };
        let mut actual = Vec::new();
        for (points, closed) in lines {
            assert!(!closed);
            assert!(points.iter().all(|point| (point[2] - 50.0).abs() < 1e-9));
            for pair in points.windows(2) {
                actual.push(segment_key([
                    [pair[0][0], pair[0][1]],
                    [pair[1][0], pair[1][1]],
                ]));
            }
        }
        actual.sort_unstable();
        let mut expected = expected
            .iter()
            .copied()
            .map(segment_key)
            .collect::<Vec<_>>();
        expected.sort_unstable();
        assert_eq!(actual, expected);
    }

    #[test]
    fn zero_crossing_meets_equal_rim_without_a_diagonal() {
        let a = surface(
            &[
                [-10.0, -100.0, 50.0],
                [10.0, -100.0, 50.0],
                [10.0, 100.0, 50.0],
                [-10.0, 100.0, 50.0],
                [50.0, 0.0, 50.0],
            ],
            &[&[0, 1, 2, 3], &[1, 4, 2]],
        );
        let b = surface(
            &[
                [0.0, 5.0, 50.0],
                [30.0, -25.0, 49.988],
                [30.0, 35.0, 50.012],
            ],
            &[&[0, 1, 2]],
        );
        let (report, lines) = overlay_volumes_and_intersect(&a, &b, 0.005, true).unwrap();
        assert_eq!(
            (report.coplanar_area, report.cut_area, report.fill_area),
            (100.0, 400.0, 400.0)
        );
        assert_eq!(report.zero_line_length_2d, 40.0);
        assert_segments(
            &lines,
            &[
                [[10.0, -5.0], [10.0, 5.0]],
                [[10.0, 5.0], [10.0, 15.0]],
                [[10.0, 5.0], [30.0, 5.0]],
            ],
        );
    }

    #[test]
    fn equal_rim_ends_inside_unequal_edge() {
        let a = surface(
            &[
                [0.0, 0.0, 50.0],
                [5.0, 0.0, 50.0],
                [10.0, 0.0, 50.0],
                [0.0, 20.0, 50.0],
                [5.0, 20.0, 50.0],
                [10.0, 20.0, 50.0],
            ],
            &[&[0, 1, 4, 3], &[1, 2, 5, 4]],
        );
        let b = surface(
            &[
                [0.0, 0.0, 50.004],
                [5.0, 0.0, 50.004],
                [10.0, 0.0, 52.0],
                [0.0, 20.0, 52.0],
                [5.0, 20.0, 50.004],
                [10.0, 20.0, 52.0],
                [0.0, 10.0, 50.004],
                [5.0, 10.0, 50.004],
            ],
            &[&[0, 1, 7, 6], &[6, 7, 3], &[7, 4, 3], &[1, 2, 5, 4]],
        );
        let (report, lines) = overlay_volumes_and_intersect(&a, &b, 0.005, true).unwrap();
        assert_eq!(report.coplanar_area, 50.0);
        assert_eq!(report.zero_line_length_2d, 15.0);
        // The baseline triangulation also splits the horizontal rim at its diagonal.
        assert_segments(
            &lines,
            &[
                [[0.0, 10.0], [2.5, 10.0]],
                [[2.5, 10.0], [5.0, 10.0]],
                [[5.0, 0.0], [5.0, 10.0]],
            ],
        );
    }
}
