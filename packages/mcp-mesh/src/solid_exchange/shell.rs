use super::{failed, unreadable};
use crate::mesh::{BBox3D, Face, Mesh, MeshFormat};
use cad_envelope::ToolError;
use serde::Serialize;
use std::collections::{BTreeMap, HashMap};

pub(super) const MAX_FACES: usize = 250_000;
pub(super) type Point = [f64; 3];
pub(super) type Shells = BTreeMap<String, Shell>;

pub(super) struct Shell {
    pub name: String,
    pub vertices: Vec<Point>,
    pub triangles: Vec<[usize; 3]>,
}

#[derive(Serialize)]
pub(super) struct Metrics {
    pub vertex_count: usize,
    pub face_count: usize,
    pub unique_edges: usize,
    pub edge_incidence: usize,
    pub watertight: bool,
    pub outward: bool,
    pub bbox: BBox3D,
    pub volume: f64,
}

fn point_key(point: Point) -> [u64; 3] {
    point.map(|axis| if axis == 0.0 { 0 } else { axis.to_bits() })
}

fn subtract(a: Point, b: Point) -> Point {
    std::array::from_fn(|axis| a[axis] - b[axis])
}

fn cross([ax, ay, az]: Point, [bx, by, bz]: Point) -> Point {
    [ay * bz - az * by, az * bx - ax * bz, ax * by - ay * bx]
}

fn canonical(mut face: [usize; 3]) -> [usize; 3] {
    if face[1] < face[0] && face[1] < face[2] {
        face.rotate_left(1);
    } else if face[2] < face[0] {
        face.rotate_left(2);
    }
    face
}

impl Shell {
    pub fn new(name: String) -> Self {
        Self {
            name,
            vertices: Vec::new(),
            triangles: Vec::new(),
        }
    }

    fn fail(&self, problem: &str) -> ToolError {
        failed(format!("Solid {}: {problem}.", self.name))
    }

    pub fn inspect(&self) -> Result<Metrics, ToolError> {
        if self.vertices.len() < 4 || self.triangles.len() < 4 {
            return Err(self.fail("shell has fewer than four vertices or triangles"));
        }
        let origin = self.vertices[0];
        let mut bbox = BBox3D {
            min: origin,
            max: origin,
        };
        let mut unique = HashMap::new();
        for (index, &point) in self.vertices.iter().enumerate() {
            if !point.iter().all(|coordinate| coordinate.is_finite())
                || unique.insert(point_key(point), index).is_some()
            {
                return Err(self.fail("shell has non-finite or coincident indexed vertices"));
            }
            for (axis, coordinate) in point.into_iter().enumerate() {
                bbox.min[axis] = bbox.min[axis].min(coordinate);
                bbox.max[axis] = bbox.max[axis].max(coordinate);
            }
        }

        // A directed edge points to the third vertex of its incident face.
        let mut edges = HashMap::new();
        let mut neighbors = vec![Vec::new(); self.vertices.len()];
        let (mut volume, mut rounding) = (0.0, 0.0);
        for &[a, b, c] in &self.triangles {
            let [Some(&p), Some(&q), Some(&r)] = [a, b, c].map(|i| self.vertices.get(i)) else {
                return Err(self.fail("triangle index is out of range"));
            };
            let normal = cross(subtract(q, p), subtract(r, p));
            if normal == [0.0; 3] || !normal.iter().all(|value| value.is_finite()) {
                return Err(self.fail("shell contains a degenerate triangle"));
            }
            for (from, to, next) in [(a, b, c), (b, c, a), (c, a, b)] {
                if edges.insert((from, to), next).is_some() {
                    return Err(
                        self.fail("edge incidence is non-manifold or adjacent winding disagrees")
                    );
                }
                neighbors[from].push(to);
            }
            let p = subtract(p, origin);
            let term = p.into_iter().zip(normal).map(|(x, n)| x * n).sum::<f64>() / 6.0;
            let adjusted = term - rounding;
            let next = volume + adjusted;
            rounding = (next - volume) - adjusted;
            volume = next;
        }
        if edges.keys().any(|&(a, b)| !edges.contains_key(&(b, a))) {
            return Err(self.fail("shell is open: every edge must have incidence two"));
        }

        for (vertex, adjacent) in neighbors.iter().enumerate() {
            let Some(&first) = adjacent.first() else {
                return Err(self.fail("shell contains an unused vertex"));
            };
            let mut next = first;
            for step in 1..=adjacent.len() {
                next = edges[&(vertex, next)];
                if next == first {
                    if step != adjacent.len() {
                        return Err(self.fail("shell contains a non-manifold vertex"));
                    }
                    break;
                }
            }
        }

        let mut visited = vec![false; self.vertices.len()];
        let mut stack = vec![0];
        visited[0] = true;
        while let Some(vertex) = stack.pop() {
            for &next in &neighbors[vertex] {
                if !visited[next] {
                    visited[next] = true;
                    stack.push(next);
                }
            }
        }
        if visited.contains(&false) {
            return Err(self.fail("one named solid must contain one connected shell"));
        }
        if !volume.is_finite() || volume <= 0.0 {
            return Err(self.fail("shell has no positive finite signed volume"));
        }

        Ok(Metrics {
            vertex_count: self.vertices.len(),
            face_count: self.triangles.len(),
            unique_edges: edges.len() / 2,
            edge_incidence: 2,
            watertight: true,
            outward: true,
            bbox,
            volume,
        })
    }

    pub fn compare(
        &self,
        candidate: &Self,
        reference: &Metrics,
        reopened: &Metrics,
        tolerance: f64,
    ) -> Result<Point, ToolError> {
        if reference.vertex_count != reopened.vertex_count
            || reference.face_count != reopened.face_count
        {
            return Err(self.fail("reopened vertex or face count differs from the source"));
        }
        for (before, after) in [
            (reference.bbox.min, reopened.bbox.min),
            (reference.bbox.max, reopened.bbox.max),
        ] {
            if subtract(before, after)
                .into_iter()
                .any(|d| d.abs() > tolerance)
            {
                return Err(self.fail("reopened XYZ bounds differ from the source"));
            }
        }

        let span = subtract(reference.bbox.max, reference.bbox.min);
        let mut axis = 0;
        for other in 1..3 {
            if span[other] > span[axis] {
                axis = other;
            }
        }
        let mut by_axis: Vec<_> = (0..self.vertices.len()).collect();
        by_axis
            .sort_unstable_by(|&a, &b| self.vertices[a][axis].total_cmp(&self.vertices[b][axis]));
        let exact: HashMap<_, _> = self
            .vertices
            .iter()
            .copied()
            .enumerate()
            .map(|(i, point)| (point_key(point), i))
            .collect();

        let mut max_error = [0.0_f64; 3];
        let mut used = vec![false; self.vertices.len()];
        let mut remap = Vec::with_capacity(candidate.vertices.len());
        for &point in &candidate.vertices {
            let index = if let Some(&index) = exact.get(&point_key(point)) {
                index
            } else {
                let lo =
                    by_axis.partition_point(|&i| self.vertices[i][axis] - point[axis] < -tolerance);
                let mut matches = by_axis[lo..]
                    .iter()
                    .copied()
                    .take_while(|&i| self.vertices[i][axis] - point[axis] <= tolerance)
                    .filter(|&i| {
                        subtract(self.vertices[i], point)
                            .into_iter()
                            .all(|d| d.abs() <= tolerance)
                    });
                let index = matches
                    .next()
                    .ok_or_else(|| self.fail("reopened vertices differ in XY or Z"))?;
                if matches.next().is_some() {
                    return Err(
                        self.fail("reopened vertex match is ambiguous at the coordinate tolerance")
                    );
                }
                index
            };
            if std::mem::replace(&mut used[index], true) {
                return Err(self.fail("reopened vertices do not match one-to-one"));
            }
            for (max_error, delta) in max_error
                .iter_mut()
                .zip(subtract(self.vertices[index], point))
            {
                *max_error = max_error.max(delta.abs());
            }
            remap.push(index);
        }
        let mut reference_faces: Vec<_> = self.triangles.iter().copied().map(canonical).collect();
        let mut candidate_faces: Vec<_> = candidate
            .triangles
            .iter()
            .map(|tri| canonical(tri.map(|i| remap[i])))
            .collect();
        reference_faces.sort_unstable();
        candidate_faces.sort_unstable();
        if reference_faces != candidate_faces {
            return Err(
                self.fail("reopened triangles do not match source connectivity and winding")
            );
        }
        Ok(max_error)
    }
}

#[derive(Default)]
pub(super) struct TriangleSoup {
    shells: Shells,
    vertex_indices: BTreeMap<String, HashMap<[u64; 3], usize>>,
    face_count: usize,
}

impl TriangleSoup {
    pub fn add(&mut self, name: &str, points: [Point; 3]) -> Result<(), ToolError> {
        if self.face_count == MAX_FACES
            || (self.shells.len() == super::MAX_SOLIDS && !self.shells.contains_key(name))
        {
            return Err(unreadable(
                "Reopened geometry exceeds the shell or face limit.",
            ));
        }
        if !super::valid_name(name) {
            return Err(unreadable("Invalid solid name in exchange file."));
        }
        let shell = self
            .shells
            .entry(name.into())
            .or_insert_with(|| Shell::new(name.into()));
        let index = self.vertex_indices.entry(name.into()).or_default();
        shell.triangles.push(points.map(|point| {
            *index.entry(point_key(point)).or_insert_with(|| {
                shell.vertices.push(point);
                shell.vertices.len() - 1
            })
        }));
        self.face_count += 1;
        Ok(())
    }

    pub fn finish(self) -> Result<Shells, ToolError> {
        if self.shells.is_empty() {
            return Err(unreadable("No solid triangles found in the exchange file."));
        }
        Ok(self.shells)
    }
}

pub(super) fn from_obj(mesh: Mesh, name: Option<&str>) -> Result<Shells, ToolError> {
    let mut shells = Shells::new();
    let mut indices = BTreeMap::<String, HashMap<usize, usize>>::new();
    let mut used = vec![false; mesh.vertices.len()];
    if mesh.faces.len() > MAX_FACES {
        return Err(unreadable("OBJ exceeds the 250,000 triangle limit."));
    }
    for face in mesh.faces {
        let [a, b, c] = face.verts[..] else {
            return Err(unreadable("Only triangular OBJ faces are supported."));
        };
        let name = name.map(str::to_owned).unwrap_or(face.part);
        let shell = shells
            .entry(name.clone())
            .or_insert_with(|| Shell::new(name.clone()));
        let index = indices.entry(name).or_default();
        shell.triangles.push([a, b, c].map(|i| {
            used[i] = true;
            *index.entry(i).or_insert_with(|| {
                shell.vertices.push(mesh.vertices[i]);
                shell.vertices.len() - 1
            })
        }));
        if shells.len() > super::MAX_SOLIDS {
            return Err(unreadable("OBJ exceeds the 200-shell limit."));
        }
    }
    if shells.is_empty() {
        return Err(unreadable("OBJ contains no triangle shells."));
    }
    if used.contains(&false) {
        return Err(unreadable("OBJ contains unused vertices."));
    }
    Ok(shells)
}

pub(super) fn joined_mesh<'a>(shells: impl IntoIterator<Item = &'a Shell>) -> Mesh {
    let mut mesh = Mesh {
        format: MeshFormat::Obj,
        vertices: Vec::new(),
        faces: Vec::new(),
    };
    for shell in shells {
        let offset = mesh.vertices.len();
        mesh.vertices.extend_from_slice(&shell.vertices);
        for tri in &shell.triangles {
            mesh.faces.push(Face {
                id: mesh.faces.len() as i64 + 1,
                verts: tri.map(|i| offset + i).into(),
                part: shell.name.clone(),
            });
        }
    }
    mesh
}
