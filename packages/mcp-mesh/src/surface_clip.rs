//! Clip TIN facets in plan and lift each fragment onto its parent facet.

use crate::mesh::{Face, Mesh, triangle_weights};
use cad_envelope::ToolError;
use geo::{
    Area, BoundingRect, Intersects, LineString, Polygon, Rect, TriangulateDelaunay, Validation,
};
use i_overlay::core::{
    fill_rule::FillRule,
    overlay::{IntOverlayOptions, Overlay, ShapeType},
    overlay_rule::OverlayRule,
};
use i_overlay::i_float::{
    adapter::FloatPointAdapter, float::rect::FloatRect, int::point::IntPoint,
};
use rmcp::schemars;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;

type Grid = FloatPointAdapter<[f64; 2], f64>;

#[derive(Debug, Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct ClipParams {
    /// Triangulated 2.5D source mesh (.2dm, .obj, .stl) relative to MCP_CAD_WORKSPACE_ROOT.
    pub mesh_path: String,
    /// Exterior polygon ring as [x, y] vertices in the mesh coordinate system.
    /// The closing vertex is optional and either winding is accepted.
    pub polygon: Vec<[f64; 2]>,
    /// Optional interior rings in the same format as polygon.
    pub holes: Option<Vec<Vec<[f64; 2]>>>,
    /// New plain .2dm or .obj filename under <workspace>/outputs.
    pub output_name: String,
}

#[derive(Default, Serialize)]
pub(crate) struct ClipCounts {
    pub before_vertices: usize,
    pub before_faces: usize,
    pub after_vertices: usize,
    pub after_faces: usize,
    pub kept_faces: usize,
    pub cut_faces: usize,
    pub discarded_faces: usize,
}

pub(crate) fn clip_polygon(params: &ClipParams) -> Result<Polygon, ToolError> {
    let exterior = ring(&params.polygon)?;
    let holes = params
        .holes
        .as_deref()
        .unwrap_or_default()
        .iter()
        .map(|points| ring(points))
        .collect::<Result<Vec<_>, _>>()?;
    let polygon = Polygon::new(exterior, holes);
    validate_polygon(&polygon)?;
    Ok(polygon)
}

fn ring(points: &[[f64; 2]]) -> Result<LineString, ToolError> {
    if points.len() < 3 || points.iter().flatten().any(|value| !value.is_finite()) {
        return Err(invalid(
            "Specify polygon rings with at least three finite [x, y] vertices.",
        ));
    }
    Ok(LineString::from(points.to_vec()))
}

fn validate_polygon(polygon: &Polygon) -> Result<(), ToolError> {
    polygon.check_validation().map_err(|error| {
        invalid(format!(
            "Supply a simple polygon with valid interior rings. {error}"
        ))
    })?;
    let area = polygon.unsigned_area();
    if !area.is_finite() || area <= 0.0 {
        return Err(invalid("Supply a polygon with positive, finite XY area."));
    }
    Ok(())
}

pub(crate) fn clip_surface(
    mesh: &Mesh,
    polygon: &Polygon,
) -> Result<(Mesh, ClipCounts), ToolError> {
    let bounds = polygon
        .bounding_rect()
        .ok_or_else(|| invalid("Supply a nonempty clip polygon."))?;
    let facets = candidate_facets(mesh, bounds)?;
    // A single grid gives adjacent source facets the same intersection coordinates.
    let mut extent = FloatRect::new(
        bounds.min().x,
        bounds.max().x,
        bounds.min().y,
        bounds.max().y,
    );
    for point in facets.iter().flat_map(|(_, vertices)| vertices.map(xy)) {
        extent.add_point(&point);
    }
    if !extent.width().is_finite() || !extent.height().is_finite() {
        return Err(invalid(
            "Clip coordinates exceed the supported numeric range.",
        ));
    }
    let grid = Grid::new(extent);
    if !grid.dir_scale.is_finite() || !grid.inv_scale.is_finite() {
        return Err(invalid(
            "Clip coordinates exceed the supported numeric range.",
        ));
    }
    let contours: Vec<Vec<IntPoint>> = std::iter::once(polygon.exterior())
        .chain(polygon.interiors())
        .map(|ring| {
            ring.0[..ring.0.len() - 1]
                .iter()
                .map(|point| grid.float_to_int(&[point.x, point.y]))
                .collect()
        })
        .collect();
    validate_polygon(&grid_polygon(&contours))
        .map_err(|_| invalid("Clip polygon has features smaller than the overlay resolution."))?;
    let capacity = 3 + contours.iter().map(Vec::len).sum::<usize>();
    let options = IntOverlayOptions {
        preserve_input_collinear: true,
        preserve_output_collinear: true,
        ..Default::default()
    };
    let mut overlay = Overlay::new_custom(capacity, options, Default::default());
    let mut result = Mesh {
        format: mesh.format,
        vertices: Vec::new(),
        faces: Vec::new(),
    };
    let mut counts = ClipCounts {
        before_vertices: mesh.vertices.len(),
        before_faces: mesh.faces.len(),
        ..Default::default()
    };
    let mut vertex_indices = HashMap::new();

    for (face, source) in facets {
        let corners = source.map(|point| grid.float_to_int(&xy(point)));
        let source_area = cross(corners[0], corners[1], corners[2]);
        if source_area == 0 {
            return Err(invalid(
                "A source facet is smaller than the overlay resolution. Clip a smaller extent.",
            ));
        }
        overlay.clear();
        overlay.add_contour(&corners, ShapeType::Subject);
        overlay.add_contours(&contours, ShapeType::Clip);
        let pieces = overlay.overlay(OverlayRule::Intersect, FillRule::EvenOdd);
        let kept = matches!(pieces.as_slice(), [piece] if matches!(piece.as_slice(), [ring]
            if ring_area(ring) == source_area.abs()));
        if pieces.is_empty() {
            continue;
        }
        if kept {
            counts.kept_faces += 1;
        } else {
            counts.cut_faces += 1;
        }
        if kept && pieces[0][0].len() == 3 {
            append_triangle(&mut result, &mut vertex_indices, corners, source, face);
            continue;
        }
        for piece in pieces {
            let triangles = grid_polygon(&piece)
                .constrained_triangulation(Default::default())
                .map_err(|error| {
                    invalid(format!(
                        "Could not triangulate a clipped facet. Check the clip geometry. {error}"
                    ))
                })?;
            for triangle in triangles {
                let mut keys = triangle
                    .to_array()
                    .map(|point| IntPoint::new(point.x as i32, point.y as i32));
                if cross(keys[0], keys[1], keys[2]).signum() != source_area.signum() {
                    keys.swap(1, 2);
                }
                let lifted = keys.map(|key| lift(key, corners, source, &grid));
                let (area, _) = triangle_weights(xy(lifted[0]), lifted);
                if !area.is_finite()
                    || area == 0.0
                    || lifted.iter().flatten().any(|v| !v.is_finite())
                {
                    return Err(invalid(
                        "A clipped facet exceeds the supported coordinate precision.",
                    ));
                }
                append_triangle(&mut result, &mut vertex_indices, keys, lifted, face);
            }
        }
    }

    if result.faces.is_empty() {
        return Err(invalid(
            "The polygon does not overlap a positive-area part of the surface.",
        ));
    }
    counts.after_vertices = result.vertices.len();
    counts.after_faces = result.faces.len();
    counts.discarded_faces = counts.before_faces - counts.kept_faces - counts.cut_faces;
    Ok((result, counts))
}

type Facet<'a> = (&'a Face, [[f64; 3]; 3]);

fn candidate_facets(mesh: &Mesh, bounds: Rect) -> Result<Vec<Facet<'_>>, ToolError> {
    let mut facets = Vec::new();
    for face in &mesh.faces {
        let Ok(indices) = <[usize; 3]>::try_from(face.verts.as_slice()) else {
            return Err(invalid(
                "Clip a triangulated surface. Triangulate non-triangular faces first.",
            ));
        };
        let source = indices.map(|index| mesh.vertices[index]);
        let (determinant, _) = triangle_weights(xy(source[0]), source);
        if source.iter().flatten().any(|value| !value.is_finite())
            || !determinant.is_finite()
            || determinant == 0.0
        {
            return Err(invalid(
                "Surface facets must have finite coordinates and nonzero XY area.",
            ));
        }
        let [a, b, c] = source.map(|[x, y, _]| (x, y).into());
        let triangle_bounds = geo::Triangle::new(a, b, c).bounding_rect();
        if bounds.intersects(&triangle_bounds) {
            facets.push((face, source));
        }
    }
    Ok(facets)
}

fn grid_polygon(contours: &[Vec<IntPoint>]) -> Polygon {
    let mut rings = contours.iter().map(|ring| {
        LineString::from_iter(
            ring.iter()
                .map(|point| (f64::from(point.x), f64::from(point.y))),
        )
    });
    let exterior = rings.next().unwrap_or_else(LineString::empty);
    Polygon::new(exterior, rings.collect())
}

fn cross(a: IntPoint, b: IntPoint, c: IntPoint) -> i128 {
    let dx = |p: IntPoint| i128::from(p.x) - i128::from(a.x);
    let dy = |p: IntPoint| i128::from(p.y) - i128::from(a.y);
    dx(b) * dy(c) - dy(b) * dx(c)
}

fn ring_area(ring: &[IntPoint]) -> i128 {
    ring[1..]
        .windows(2)
        .map(|edge| cross(ring[0], edge[0], edge[1]))
        .sum::<i128>()
        .abs()
}

fn xy([x, y, _]: [f64; 3]) -> [f64; 2] {
    [x, y]
}

fn lift(key: IntPoint, corners: [IntPoint; 3], source: [[f64; 3]; 3], grid: &Grid) -> [f64; 3] {
    if let Some(index) = corners.iter().position(|point| *point == key) {
        return source[index];
    }
    let point = grid.int_to_float(&key);
    // Intersections on a quantized source edge are within one grid cell of that edge.
    // Project them back to the original edge before lifting to avoid steps across facets.
    for (first, second) in [(0, 1), (1, 2), (2, 0)] {
        let [a, b] = [corners[first], corners[second]];
        let edge_x = f64::from(b.x) - f64::from(a.x);
        let edge_y = f64::from(b.y) - f64::from(a.y);
        let key_x = f64::from(key.x) - f64::from(a.x);
        let key_y = f64::from(key.y) - f64::from(a.y);
        let dot = key_x * edge_x + key_y * edge_y;
        let length_squared = edge_x * edge_x + edge_y * edge_y;
        if (0.0..=length_squared).contains(&dot)
            && (key_x * edge_y - key_y * edge_x).abs() <= edge_x.abs() + edge_y.abs()
        {
            let ratio = dot / length_squared;
            return std::array::from_fn(|axis| {
                (1.0 - ratio) * source[first][axis] + ratio * source[second][axis]
            });
        }
    }
    let (_, weights) = triangle_weights(point, source);
    [
        point[0],
        point[1],
        (0..3).map(|i| weights[i] * source[i][2]).sum(),
    ]
}

fn append_triangle(
    result: &mut Mesh,
    indices: &mut HashMap<(i32, i32), usize>,
    keys: [IntPoint; 3],
    points: [[f64; 3]; 3],
    face: &Face,
) {
    let verts = keys
        .into_iter()
        .zip(points)
        .map(|(key, point)| {
            *indices.entry((key.x, key.y)).or_insert_with(|| {
                result.vertices.push(point);
                result.vertices.len() - 1
            })
        })
        .collect();
    result.faces.push(Face {
        id: face.id,
        verts,
        part: face.part.clone(),
    });
}

fn invalid(message: impl Into<String>) -> ToolError {
    ToolError::new("invalid_input", message)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::mesh::parse_obj;

    #[test]
    fn refuses_facets_with_zero_plan_area() {
        let mesh = parse_obj("v 0 0 0\nv 0 1 1\nv 0 2 0\nf 1 2 3\n").unwrap();
        let polygon = Polygon::new(
            LineString::from(vec![(-1.0, -1.0), (1.0, -1.0), (0.0, 3.0)]),
            vec![],
        );
        assert!(
            matches!(clip_surface(&mesh, &polygon), Err(error) if error.code == "invalid_input")
        );
    }
}
