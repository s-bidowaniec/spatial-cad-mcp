//! Trace the first cut or fill contact across each straight segment of a 3D polyline.

mod facet;
mod sweep;

use crate::{cad3d::mesh_triangles, mesh::Mesh};
use cad_envelope::ToolError;
use facet::{Facet, Point};
use rmcp::schemars;
use serde::{Deserialize, Serialize};
use sweep::{Hit, Ray, Sweep};

#[derive(Clone, Copy, Debug, Default, Deserialize, schemars::JsonSchema)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Direction {
    Left,
    Right,
    #[default]
    Both,
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize, schemars::JsonSchema)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Side {
    Left,
    Right,
}

#[derive(Clone, Copy)]
struct Slopes {
    cut: f64,
    fill: f64,
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize, schemars::JsonSchema)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Miss {
    TerrainGap,
    TerrainStep,
    SearchLimit,
}

#[derive(Clone, Copy, Debug, Serialize, schemars::JsonSchema)]
pub(crate) struct Vertex {
    pub(crate) station: f64,
    pub(crate) distance: f64,
    pub(crate) point: Point,
}

#[derive(Clone, Debug, Serialize, schemars::JsonSchema)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub(crate) enum PieceGeometry {
    Span {
        vertices: [Vertex; 2],
        start_inclusive: bool,
        end_inclusive: bool,
    },
    Point {
        vertices: [Vertex; 1],
    },
    NoContact {
        from_station: f64,
        to_station: f64,
        status: Miss,
    },
}

#[derive(Clone, Debug, Serialize, schemars::JsonSchema)]
pub(crate) struct Piece {
    pub(crate) segment_index: usize,
    pub(crate) side: Side,
    #[serde(flatten)]
    pub(crate) geometry: PieceGeometry,
}

pub(crate) struct Daylight {
    segments: Vec<Segment>,
    slopes: Slopes,
    reach: f64,
    direction: Direction,
}

struct Segment {
    origin: Point,
    tangent: [f64; 2],
    grade: f64,
    length: f64,
}

struct Strip<'a> {
    segment: &'a Segment,
    normal: [f64; 2],
    reach: f64,
}

fn invalid(message: &str) -> ToolError {
    ToolError::new("invalid_input", message)
}

impl Daylight {
    /// Validate input and construct local frames for the start segments.
    pub(crate) fn new(
        start: &[Point],
        cut_ratio: f64,
        fill_ratio: f64,
        reach: f64,
        direction: Direction,
    ) -> Result<Self, ToolError> {
        let slopes = Slopes {
            cut: cut_ratio.recip(),
            fill: -fill_ratio.recip(),
        };
        if [cut_ratio, fill_ratio, reach, slopes.cut, -slopes.fill]
            .into_iter()
            .any(|value| !value.is_finite() || value <= 0.0)
            || ![reach * slopes.cut, reach * slopes.fill]
                .into_iter()
                .all(f64::is_finite)
        {
            return Err(invalid(
                "Use positive finite slope ratios and max_distance with a finite vertical reach.",
            ));
        }
        if start.len() < 2 || start.iter().flatten().any(|value| !value.is_finite()) {
            return Err(invalid(
                "Supply at least two finite XYZ points in start_polyline.",
            ));
        }
        let segments = start
            .windows(2)
            .map(|points| Segment::new(points[0], points[1]))
            .collect::<Result<_, _>>()?;
        Ok(Self {
            segments,
            slopes,
            reach,
            direction,
        })
    }

    /// Compute contacts and uncovered station intervals on a 2.5D terrain mesh.
    pub(crate) fn trace(&self, mesh: &Mesh) -> Result<Vec<Piece>, ToolError> {
        if mesh
            .vertices
            .iter()
            .flatten()
            .any(|value| !value.is_finite())
        {
            return Err(invalid("Use a terrain mesh with finite XYZ coordinates."));
        }
        let mut triangles = mesh_triangles(mesh);
        // Remove vertical faces before rotating into the strip's local frame.
        // The two terrain banks of a step still bound the search independently.
        triangles.retain(|tri| {
            let [a, b, c] = tri.map(|index| mesh.vertices[index]);
            (b[0] - a[0]) * (c[1] - a[1]) != (b[1] - a[1]) * (c[0] - a[0])
        });
        if triangles.is_empty() {
            return Err(invalid(
                "Use a terrain mesh with facets of nonzero XY area.",
            ));
        }
        let sides: &[Side] = match self.direction {
            Direction::Left => &[Side::Left],
            Direction::Right => &[Side::Right],
            Direction::Both => &[Side::Left, Side::Right],
        };
        let mut pieces = Vec::new();
        for (segment_index, segment) in self.segments.iter().enumerate() {
            for &side in sides {
                let [tx, ty] = segment.tangent;
                let normal = match side {
                    Side::Left => [-ty, tx],
                    Side::Right => [ty, -tx],
                };
                let strip = Strip {
                    segment,
                    normal,
                    reach: self.reach,
                };
                let facets = strip.facets(mesh, &triangles)?;
                pieces.extend(
                    strip
                        .trace(&facets, self.slopes)?
                        .into_iter()
                        .map(|geometry| Piece {
                            segment_index,
                            side,
                            geometry,
                        }),
                );
            }
        }
        Ok(pieces)
    }
}

impl Segment {
    fn new(a: Point, b: Point) -> Result<Self, ToolError> {
        let dx = b[0] - a[0];
        let dy = b[1] - a[1];
        let length = dx.hypot(dy);
        let grade = (b[2] - a[2]) / length;
        if length == 0.0 || !length.is_finite() || !grade.is_finite() {
            return Err(invalid(
                "Every start segment must have positive finite XY length and finite grade.",
            ));
        }
        Ok(Self {
            origin: a,
            tangent: [dx / length, dy / length],
            grade,
            length,
        })
    }
}

impl Strip<'_> {
    fn local(&self, point: Point) -> Point {
        let segment = self.segment;
        let x = point[0] - segment.origin[0];
        let y = point[1] - segment.origin[1];
        let station = x.mul_add(segment.tangent[0], y * segment.tangent[1]);
        let distance = x.mul_add(self.normal[0], y * self.normal[1]);
        let height = (-segment.grade).mul_add(station, point[2] - segment.origin[2]);
        [station, distance, height]
    }

    fn vertex(&self, station: f64, distance: f64, slope: f64) -> Vertex {
        let segment = self.segment;
        let [x, y, z] = segment.origin;
        Vertex {
            station,
            distance,
            point: [
                distance.mul_add(self.normal[0], station.mul_add(segment.tangent[0], x)),
                distance.mul_add(self.normal[1], station.mul_add(segment.tangent[1], y)),
                distance.mul_add(slope, station.mul_add(segment.grade, z)),
            ],
        }
    }

    fn facets(&self, mesh: &Mesh, triangles: &[[usize; 3]]) -> Result<Vec<Facet>, ToolError> {
        let vertices: Vec<_> = mesh
            .vertices
            .iter()
            .map(|&point| self.local(point))
            .collect();
        if vertices.iter().flatten().any(|value| !value.is_finite()) {
            return Err(invalid(
                "The terrain and start coordinates exceed the supported numeric range.",
            ));
        }
        let mut facets: Vec<_> = triangles
            .iter()
            .filter_map(|indices| {
                Facet::new(
                    indices.map(|idx| vertices[idx]),
                    self.segment.length,
                    self.reach,
                )
            })
            .collect();
        if facets
            .iter()
            .any(|facet| facet.gradient.iter().any(|value| !value.is_finite()))
        {
            return Err(invalid(
                "The terrain facet slopes exceed the supported numeric range.",
            ));
        }
        facets.sort_by(|a, b| a.start.total_cmp(&b.start));
        Ok(facets)
    }

    fn trace(&self, facets: &[Facet], slopes: Slopes) -> Result<Vec<PieceGeometry>, ToolError> {
        let length = self.segment.length;
        let mut events = vec![0.0, length];
        for facet in facets {
            facet.add_events(slopes, &mut events);
        }
        events.sort_by(f64::total_cmp);
        events.dedup_by(|a, b| {
            if !close(*a, *b) || (*a == length && *b == 0.0) {
                return false;
            }
            if *a == length {
                *b = length;
            }
            true
        });

        let mut sweep = Sweep::new(facets, slopes, self.reach);
        let mut left = sweep.cast(0.0);
        let mut represented_on_left = false;
        let mut pieces = Vec::new();
        for event in events.windows(2) {
            let [from, to] = [event[0], event[1]];
            // Between events the first crossing follows one facet or a coplanar edge.
            // Cast separately at the event itself to retain isolated contacts and jumps.
            let middle = from.midpoint(to);
            let interior = sweep.cast(middle);
            let right = sweep.cast(to);
            let (piece, includes_start, includes_end) = match interior {
                Ok(hit) => {
                    let (a, includes_start) = self.endpoint(from, hit, left);
                    let (b, includes_end) = self.endpoint(to, hit, right);
                    (
                        PieceGeometry::Span {
                            vertices: [a, b],
                            start_inclusive: includes_start,
                            end_inclusive: includes_end,
                        },
                        includes_start,
                        includes_end,
                    )
                }
                Err(status) => (
                    PieceGeometry::NoContact {
                        from_station: from,
                        to_station: to,
                        status,
                    },
                    false,
                    false,
                ),
            };
            if !represented_on_left && !includes_start {
                self.add_event_point(&mut pieces, from, left);
            }
            pieces.push(piece);
            represented_on_left = includes_end;
            left = right;
        }
        if !represented_on_left {
            self.add_event_point(&mut pieces, length, left);
        }
        if pieces.iter().any(|piece| match piece {
            PieceGeometry::Span { vertices, .. } => vertices.iter().any(nonfinite),
            PieceGeometry::Point { vertices } => nonfinite(&vertices[0]),
            PieceGeometry::NoContact { .. } => false,
        }) {
            return Err(invalid(
                "The daylight coordinates exceed the supported numeric range.",
            ));
        }
        Ok(pieces)
    }

    fn endpoint(&self, station: f64, hit: Hit, event: Ray) -> (Vertex, bool) {
        let distance = hit.at(station, self.reach);
        if let Ok(exact) = event
            && close(exact.distance, distance)
            && close(exact.slope * exact.distance, hit.slope * distance)
        {
            (self.vertex(station, exact.distance, exact.slope), true)
        } else {
            (self.vertex(station, distance, hit.slope), false)
        }
    }

    fn add_event_point(&self, pieces: &mut Vec<PieceGeometry>, station: f64, result: Ray) {
        if let Ok(hit) = result {
            pieces.push(PieceGeometry::Point {
                vertices: [self.vertex(station, hit.distance, hit.slope)],
            });
        }
    }
}

fn nonfinite(vertex: &Vertex) -> bool {
    !vertex.distance.is_finite() || vertex.point.iter().any(|value| !value.is_finite())
}

fn close(a: f64, b: f64) -> bool {
    (a - b).abs() <= 32.0 * f64::EPSILON * a.abs().max(b.abs()).max(1.0)
}
