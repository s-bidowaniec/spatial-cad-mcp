//! Constrained triangulation and footprint verification.

use super::{PreparedPolylines, edge, xy};
use crate::mesh::{Face, Mesh, MeshFormat};
use cad_envelope::ToolError;
use spade::{ConstrainedDelaunayTriangulation, Point2, Triangulation};
use std::collections::{HashMap, HashSet};

impl PreparedPolylines {
    pub fn triangulate(&self) -> Result<Mesh, ToolError> {
        let mut rejected = None;
        let cdt = ConstrainedDelaunayTriangulation::<_>::try_bulk_load_cdt(
            self.vertices
                .iter()
                .map(|&[x, y, _]| Point2::new(x, y))
                .collect(),
            self.constraints.keys().copied().collect(),
            |pair| {
                rejected.get_or_insert(edge(pair[0], pair[1]));
            },
        )
        .map_err(|error| {
            ToolError::new(
                "invalid_input",
                format!("Cannot triangulate XYZ input: {error}"),
            )
        })?;
        if cdt.num_vertices() != self.vertices.len() {
            return Err(ToolError::new(
                "internal_error",
                "Triangulation changed the vertex count.",
            ));
        }
        if let Some(pair) = rejected {
            return Err(self.constraint_error(pair, "Triangulation rejected a hard edge"));
        }
        if cdt.num_inner_faces() == 0 {
            let [x, y, _] = self.vertices[0];
            return Err(ToolError::new(
                "invalid_input",
                format!(
                    "TIN requires at least three non-collinear XY nodes; first node at [{x}, {y}]."
                ),
            ));
        }
        let boundary: HashSet<_> = self
            .constraints
            .iter()
            .filter_map(|(&pair, c)| c.boundary.then_some(pair))
            .collect();
        let mut outside = HashSet::new();
        if !boundary.is_empty() {
            let mut queue: Vec<_> = cdt
                .convex_hull()
                .filter_map(|directed| {
                    (!boundary.contains(&edge(directed.from().index(), directed.to().index())))
                        .then(|| directed.rev().face().as_inner())
                        .flatten()
                })
                .collect();
            // Flood the exterior across edges that do not belong to the outer ring.
            while let Some(face) = queue.pop() {
                if !outside.insert(face.index()) {
                    continue;
                }
                for directed in face.adjacent_edges() {
                    if !boundary.contains(&edge(directed.from().index(), directed.to().index()))
                        && let Some(neighbor) = directed.rev().face().as_inner()
                    {
                        queue.push(neighbor);
                    }
                }
            }
        }

        let mut kept_edges = HashMap::new();
        let faces: Vec<_> = cdt
            .inner_faces()
            .filter(|f| !outside.contains(&f.index()))
            .enumerate()
            .map(|(index, face)| {
                let verts = face.vertices().map(|v| v.index());
                for pair in [
                    edge(verts[0], verts[1]),
                    edge(verts[1], verts[2]),
                    edge(verts[2], verts[0]),
                ] {
                    *kept_edges.entry(pair).or_insert(0_u8) += 1;
                }
                Face {
                    id: index as i64 + 1,
                    verts: verts.to_vec(),
                    part: "material_1".into(),
                }
            })
            .collect();
        for &pair in self.constraints.keys() {
            match kept_edges.get(&pair) {
                None => {
                    return Err(
                        self.constraint_error(pair, "No retained triangle contains this hard edge")
                    );
                }
                Some(2) if boundary.contains(&pair) => {
                    return Err(self.constraint_error(
                        pair,
                        "Outer ring edge does not bound the retained triangles",
                    ));
                }
                _ => {}
            }
        }

        Ok(Mesh {
            format: MeshFormat::Sms2dm,
            vertices: self.vertices.clone(),
            faces,
        })
    }

    fn constraint_error(&self, pair: [usize; 2], reason: &str) -> ToolError {
        let location = self
            .constraints
            .get(&pair)
            .map(|constraint| constraint.source.location(xy(self.vertices[pair[0]])))
            .unwrap_or_else(|| format!("XY {:?}", xy(self.vertices[pair[0]])));
        ToolError::new("invalid_input", format!("{reason} at {location}."))
    }
}
