//! Prepare a planar graph from hard 3D polylines.

mod triangulation;

use cad_envelope::ToolError;
use geo::line_intersection::{LineIntersection, line_intersection};
use geo::{Coord, Line};
use rmcp::schemars;
use rstar::{
    AABB, RTree,
    primitives::{GeomWithData, Rectangle},
};
use serde::{Deserialize, Serialize};
use spade::{Point2, validate_vertex};
use std::collections::{BTreeMap, HashMap};

const MAX_VERTICES: usize = 100_000;
const MAX_SEGMENT_PAIRS: usize = 1_000_000;

#[derive(Debug, Deserialize, schemars::JsonSchema)]
pub struct PolylineParams {
    /// Hard polylines, each an ordered list of at least two [x, y, z] vertices.
    pub polylines: Vec<Vec<[f64; 3]>>,
    /// Optional zero-based index of the closed outer ring in polylines. Otherwise use the XY convex hull.
    pub boundary_index: Option<usize>,
    /// Allow a new node at a crossing with compatible linearly interpolated elevations. Default false.
    #[serde(default)]
    pub allow_steiner: bool,
    /// Maximum Z spread at shared XY, in input Z units. Default 0.000001.
    pub z_tolerance: Option<f64>,
    /// Maximum Z residual from the neighboring vertices before reporting a spike. Default 0.05.
    pub spike_z_tolerance: Option<f64>,
    /// Check spikes whose two neighboring segments together are shorter than this XY distance. Default 2.
    pub spike_max_span: Option<f64>,
}

#[derive(Debug, Deserialize, schemars::JsonSchema)]
pub struct TinParams {
    #[serde(flatten)]
    pub lines: PolylineParams,
    /// New plain .2dm file name for the workspace outputs directory.
    pub output_name: String,
}

#[derive(Debug, Serialize)]
pub struct PolylineReport {
    pub polyline_count: usize,
    pub source_segment_count: usize,
    pub source_vertex_count: usize,
    pub steiner_vertex_count: usize,
    pub constraint_edge_count: usize,
}

#[derive(Clone, Copy)]
struct Segment {
    line: usize,
    index: usize,
    xyz: [[f64; 3]; 2],
}

impl Segment {
    fn xy(self) -> Line<f64> {
        Line::new(xy(self.xyz[0]), xy(self.xyz[1]))
    }

    fn fraction(self, p: Coord) -> f64 {
        let line = self.xy();
        let delta = line.delta();
        if delta.x.abs() >= delta.y.abs() {
            (p.x - line.start.x) / delta.x
        } else {
            (p.y - line.start.y) / delta.y
        }
    }

    fn envelope(self) -> AABB<[f64; 2]> {
        let line = self.xy();
        AABB::from_corners([line.start.x, line.start.y], [line.end.x, line.end.y])
    }

    fn elevation(self, p: Coord) -> f64 {
        lerp(
            self.xyz[0][2],
            self.xyz[1][2],
            self.fraction(p).clamp(0.0, 1.0),
        )
    }

    fn location(self, p: Coord) -> String {
        format!(
            "polyline {} segment {} at [{}, {}]",
            self.line, self.index, p.x, p.y
        )
    }
}

fn xy([x, y, _]: [f64; 3]) -> Coord {
    Coord { x, y }
}

fn xy_key(p: Coord) -> [u64; 2] {
    [p.x, p.y].map(|v| if v == 0.0 { 0 } else { v.to_bits() })
}

fn lerp(a: f64, b: f64, fraction: f64) -> f64 {
    // The weighted form avoids overflowing the difference of two finite elevations.
    a * (1.0 - fraction) + b * fraction
}

fn distance(a: [f64; 3], b: [f64; 3]) -> f64 {
    (b[0] - a[0]).hypot(b[1] - a[1])
}

fn check_spike(
    line: usize,
    vertex: usize,
    [a, b, c]: [[f64; 3]; 3],
    max_span: f64,
    tolerance: f64,
) -> Result<(), ToolError> {
    let before = distance(a, b);
    let span = before + distance(b, c);
    if span > 0.0 && span < max_span {
        let residual = b[2] - lerp(a[2], c[2], before / span);
        if residual.abs() > tolerance {
            return Err(ToolError::new(
                "E_POLYLINE_SPIKE",
                format!(
                    "Polyline {line} vertex {vertex} at [{}, {}] has Z residual {residual} over XY span {span}.",
                    b[0], b[1]
                ),
            ));
        }
    }
    Ok(())
}

#[derive(Clone, Copy)]
struct Node {
    xyz: [f64; 3],
    z_min: f64,
    z_max: f64,
}

impl Node {
    fn check_elevation(&mut self, z: f64, tolerance: f64, location: &str) -> Result<(), ToolError> {
        self.z_min = self.z_min.min(z);
        self.z_max = self.z_max.max(z);
        if self.z_max - self.z_min > tolerance {
            return Err(ToolError::new(
                "E_Z_CONFLICT",
                format!(
                    "Conflicting elevations {} and {} at {location}.",
                    self.z_min, self.z_max
                ),
            ));
        }
        Ok(())
    }
}

#[derive(Default)]
struct Nodes {
    by_xy: HashMap<[u64; 2], usize>,
    entries: Vec<Node>,
}

impl Nodes {
    fn record(
        &mut self,
        p: Coord,
        z: f64,
        tolerance: f64,
        location: &str,
    ) -> Result<usize, ToolError> {
        if !z.is_finite() || validate_vertex(&Point2::new(p.x, p.y)).is_err() {
            return Err(ToolError::new(
                "invalid_input",
                format!("Non-finite or unsupported coordinate at {location}."),
            ));
        }
        let key = xy_key(p);
        if let Some(&id) = self.by_xy.get(&key) {
            self.entries[id].check_elevation(z, tolerance, location)?;
            return Ok(id);
        }
        if self.entries.len() >= MAX_VERTICES {
            return Err(ToolError::new(
                "E_RESOURCE_LIMIT",
                format!("The planar graph exceeds {MAX_VERTICES} vertices at {location}."),
            ));
        }
        let id = self.entries.len();
        self.by_xy.insert(key, id);
        self.entries.push(Node {
            xyz: [p.x, p.y, z],
            z_min: z,
            z_max: z,
        });
        Ok(id)
    }

    fn junction(
        &mut self,
        a: Segment,
        b: Segment,
        p: Coord,
        proper: bool,
        tolerance: f64,
        allow_steiner: bool,
    ) -> Result<usize, ToolError> {
        let location = format!("{} and {}", a.location(p), b.location(p));
        if proper && [a.xy().start, a.xy().end, b.xy().start, b.xy().end].contains(&p) {
            return Err(ToolError::new(
                "invalid_input",
                format!("Crossing cannot be located at floating-point precision near {location}."),
            ));
        }
        let za = a.elevation(p);
        let zb = b.elevation(p);
        if (za - zb).abs() > tolerance {
            return Err(ToolError::new(
                "E_Z_CONFLICT",
                format!("Conflicting elevations {za} and {zb} at {location}."),
            ));
        }
        if !allow_steiner && !self.by_xy.contains_key(&xy_key(p)) {
            return Err(ToolError::new(
                "E_STEINER_REQUIRED",
                format!(
                    "Crossing needs a new node at {location}. Supply a junction vertex or enable allow_steiner."
                ),
            ));
        }
        let id = self.record(p, za, tolerance, &location)?;
        self.record(p, zb, tolerance, &location)?;
        Ok(id)
    }
}

#[derive(Clone, Copy)]
struct Constraint {
    source: Segment,
    boundary: bool,
}

pub struct PreparedPolylines {
    pub report: PolylineReport,
    vertices: Vec<[f64; 3]>,
    constraints: BTreeMap<[usize; 2], Constraint>,
}

fn edge(a: usize, b: usize) -> [usize; 2] {
    [a.min(b), a.max(b)]
}

fn check_boundary(params: &PolylineParams) -> Result<usize, ToolError> {
    let Some(index) = params.boundary_index else {
        return Ok(0);
    };
    let ring = params.polylines.get(index).ok_or_else(|| {
        ToolError::new(
            "invalid_input",
            format!("Boundary polyline index {index} is out of range."),
        )
    })?;
    if ring.len() < 4 || xy(ring[0]) != xy(ring[ring.len() - 1]) {
        return Err(ToolError::new(
            "invalid_input",
            format!(
                "Boundary polyline {index} must be a closed ring with at least three vertices; first XYZ {:?}.",
                ring.first()
            ),
        ));
    }
    Ok(ring.len() - 1)
}

fn source_graph(
    params: &PolylineParams,
    z_tolerance: f64,
    spike_z_tolerance: f64,
    spike_max_span: f64,
) -> Result<(Nodes, Vec<Segment>), ToolError> {
    let mut nodes = Nodes::default();
    let mut segments = Vec::new();
    for (line, vertices) in params.polylines.iter().enumerate() {
        if vertices.len() < 2 {
            return Err(ToolError::new(
                "invalid_input",
                format!(
                    "Polyline {line} needs at least two vertices; first XYZ {:?}.",
                    vertices.first()
                ),
            ));
        }
        for (index, &xyz) in vertices.iter().enumerate() {
            let [x, y, z] = xyz;
            let location = format!("polyline {line} vertex {index} at [{x}, {y}]");
            nodes.record(xy(xyz), z, z_tolerance, &location)?;
        }
        for (index, pair) in vertices.windows(2).enumerate() {
            let segment = Segment {
                line,
                index,
                xyz: [pair[0], pair[1]],
            };
            if xy(pair[0]) == xy(pair[1]) {
                return Err(ToolError::new(
                    "invalid_input",
                    format!("Zero XY length at {}.", segment.location(xy(pair[0]))),
                ));
            }
            segments.push(segment);
        }
        for (index, triple) in vertices.windows(3).enumerate() {
            check_spike(
                line,
                index + 1,
                [triple[0], triple[1], triple[2]],
                spike_max_span,
                spike_z_tolerance,
            )?;
        }
        let last = vertices.len() - 1;
        if last >= 3 && xy(vertices[0]) == xy(vertices[last]) {
            check_spike(
                line,
                0,
                [vertices[last - 1], vertices[0], vertices[1]],
                spike_max_span,
                spike_z_tolerance,
            )?;
        }
    }
    Ok((nodes, segments))
}

pub fn prepare(params: &PolylineParams) -> Result<PreparedPolylines, ToolError> {
    if params.polylines.is_empty() {
        return Err(ToolError::new(
            "invalid_input",
            "Provide at least one hard polyline.",
        ));
    }
    if params.polylines.len() > MAX_VERTICES
        || params.polylines.iter().map(Vec::len).sum::<usize>() > MAX_VERTICES
    {
        return Err(ToolError::new(
            "E_RESOURCE_LIMIT",
            format!("Provide at most {MAX_VERTICES} input vertices."),
        ));
    }
    let z_tolerance = params.z_tolerance.unwrap_or(1e-6);
    let spike_z_tolerance = params.spike_z_tolerance.unwrap_or(0.05);
    let spike_max_span = params.spike_max_span.unwrap_or(2.0);
    if [z_tolerance, spike_z_tolerance]
        .iter()
        .any(|v| !v.is_finite() || *v < 0.0)
        || !spike_max_span.is_finite()
        || spike_max_span <= 0.0
    {
        return Err(ToolError::new(
            "invalid_input",
            "Z tolerances must be finite and nonnegative; spike_max_span must be finite and positive.",
        ));
    }
    let ring_segments = check_boundary(params)?;
    let (mut nodes, segments) =
        source_graph(params, z_tolerance, spike_z_tolerance, spike_max_span)?;
    let source_vertex_count = nodes.entries.len();
    let tree = RTree::bulk_load(
        segments
            .iter()
            .enumerate()
            .map(|(i, segment)| GeomWithData::new(Rectangle::from_aabb(segment.envelope()), i))
            .collect(),
    );
    let mut splits: Vec<Vec<usize>> = segments
        .iter()
        .map(|segment| {
            segment
                .xyz
                .iter()
                .map(|&xyz| nodes.by_xy[&xy_key(xy(xyz))])
                .collect()
        })
        .collect();
    let mut pair_count = 0;
    for (i, a) in segments.iter().copied().enumerate() {
        let line = a.xy();
        for candidate in tree.locate_in_envelope_intersecting(&a.envelope()) {
            let j = candidate.data;
            if j <= i {
                continue;
            }
            pair_count += 1;
            if pair_count > MAX_SEGMENT_PAIRS {
                return Err(ToolError::new(
                    "E_RESOURCE_LIMIT",
                    format!(
                        "Too many overlapping segment bounds near {}.",
                        a.location(line.start)
                    ),
                ));
            }
            let b = segments[j];
            let Some(intersection) = line_intersection(line, b.xy()) else {
                continue;
            };
            let (points, proper) = match intersection {
                LineIntersection::SinglePoint {
                    intersection,
                    is_proper,
                } => ([Some(intersection), None], is_proper),
                LineIntersection::Collinear { intersection } => {
                    ([Some(intersection.start), Some(intersection.end)], false)
                }
            };
            if Some(a.line) == params.boundary_index
                && a.line == b.line
                && (proper
                    || points[1].is_some()
                    || (b.index != a.index + 1 && !(a.index == 0 && b.index + 1 == ring_segments)))
            {
                return Err(ToolError::new(
                    "invalid_input",
                    format!(
                        "Outer ring intersects itself at {} (also segment {}).",
                        a.location(points[0].unwrap()),
                        b.index
                    ),
                ));
            }
            for p in points.into_iter().flatten() {
                let id = nodes.junction(a, b, p, proper, z_tolerance, params.allow_steiner)?;
                splits[i].push(id);
                splits[j].push(id);
            }
        }
    }

    let vertices: Vec<_> = nodes.entries.into_iter().map(|node| node.xyz).collect();
    let mut constraints = BTreeMap::<_, Constraint>::new();
    for (source, mut ids) in segments.iter().copied().zip(splits) {
        ids.sort_unstable_by(|&a, &b| {
            source
                .fraction(xy(vertices[a]))
                .total_cmp(&source.fraction(xy(vertices[b])))
                .then(a.cmp(&b))
        });
        ids.dedup();
        let boundary = Some(source.line) == params.boundary_index;
        for pair in ids.windows(2) {
            constraints
                .entry(edge(pair[0], pair[1]))
                .and_modify(|constraint| constraint.boundary |= boundary)
                .or_insert(Constraint { source, boundary });
        }
    }
    Ok(PreparedPolylines {
        report: PolylineReport {
            polyline_count: params.polylines.len(),
            source_segment_count: segments.len(),
            source_vertex_count,
            steiner_vertex_count: vertices.len() - source_vertex_count,
            constraint_edge_count: constraints.len(),
        },
        vertices,
        constraints,
    })
}
