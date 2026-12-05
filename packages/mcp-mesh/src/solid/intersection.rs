//! Detect shell contacts beyond shared mesh vertices and edges.

use super::{Point, Triangle, invalid};
use crate::mesh::{Face, cross3, sub3};
use cad_envelope::ToolError;
use geo::line_intersection::{LineIntersection, line_intersection};
use geo::{Coord, Intersects, Line, Point as PlanPoint};
use robust::{Coord3D, orient3d};

fn orientation(a: Point, b: Point, c: Point, d: Point) -> f64 {
    let coord = |[x, y, z]: Point| Coord3D { x, y, z };
    orient3d(coord(a), coord(b), coord(c), coord(d))
}

fn edges([a, b, c]: Triangle) -> [[usize; 2]; 3] {
    [[a, b], [b, c], [c, a]]
}

pub(super) fn bounds_overlap(a: &[Point; 3], b: &[Point; 3], axes: usize) -> bool {
    (0..axes).all(|axis| {
        let range = |points: &[Point; 3]| {
            let [x, y, z] = points.map(|p| p[axis]);
            (x.min(y).min(z), x.max(y).max(z))
        };
        let (amin, amax) = range(a);
        let (bmin, bmax) = range(b);
        amin <= bmax && bmin <= amax
    })
}

fn edge_hits(vertices: &[Point], [p_id, q_id]: [usize; 2], target: Triangle) -> bool {
    let shared_p = target.contains(&p_id);
    let shared_q = target.contains(&q_id);
    if shared_p && shared_q {
        return false;
    }

    let [p, q] = [vertices[p_id], vertices[q_id]];
    let [a, b, c] = target.map(|i| vertices[i]);
    let dp = orientation(a, b, c, p);
    let dq = orientation(a, b, c, q);
    if dp != 0.0 && dq != 0.0 {
        if dp.is_sign_positive() == dq.is_sign_positive() {
            return false;
        }
        // The line meets the triangle when all three oriented edge tests agree.
        // This avoids computing and rounding the plane intersection point.
        let sides = [
            orientation(p, q, a, b),
            orientation(p, q, b, c),
            orientation(p, q, c, a),
        ];
        return sides.iter().all(|&s| s >= 0.0) || sides.iter().all(|&s| s <= 0.0);
    }

    let normal = cross3(sub3(b, a), sub3(c, a));
    let axis = (0..3)
        .max_by(|&i, &j| normal[i].abs().total_cmp(&normal[j].abs()))
        .unwrap();
    let project = |r: Point| Coord::from([r[(axis + 1) % 3], r[(axis + 2) % 3]]);
    let triangle = geo::Triangle::new(project(a), project(b), project(c));
    if (dp == 0.0 && !shared_p && triangle.intersects(&PlanPoint(project(p))))
        || (dq == 0.0 && !shared_q && triangle.intersects(&PlanPoint(project(q))))
    {
        return true;
    }
    // Endpoint and collinear contacts are covered by testing edges of both
    // triangles. A proper coplanar crossing has no endpoint in either triangle.
    dp == 0.0
        && dq == 0.0
        && edges(target).iter().any(|&[u, v]| {
            matches!(
                line_intersection(
                    Line::new(project(p), project(q)),
                    Line::new(project(vertices[u]), project(vertices[v])),
                ),
                Some(LineIntersection::SinglePoint {
                    is_proper: true,
                    ..
                })
            )
        })
}

pub(super) fn check_shell(vertices: &[Point], faces: &[Face]) -> Result<(), ToolError> {
    let triangles: Vec<Triangle> = faces
        .iter()
        .map(|face| [face.verts[0], face.verts[1], face.verts[2]])
        .collect();
    let xyz: Vec<_> = triangles
        .iter()
        .map(|ids| ids.map(|i| vertices[i]))
        .collect();
    for (i, &a) in triangles.iter().enumerate() {
        for (j, &b) in triangles.iter().enumerate().skip(i + 1) {
            if bounds_overlap(&xyz[i], &xyz[j], 3)
                && (edges(a).iter().any(|&e| edge_hits(vertices, e, b))
                    || edges(b).iter().any(|&e| edge_hits(vertices, e, a)))
            {
                return Err(invalid(format!(
                    "Shell triangles {} and {} intersect beyond their shared boundary. Check ring correspondence and contour elevations.",
                    i + 1,
                    j + 1,
                )));
            }
        }
    }
    Ok(())
}
