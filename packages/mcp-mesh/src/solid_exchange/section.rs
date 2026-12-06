use super::shell::{Point, Shell, joined_mesh};
use super::{MAX_SECTION_POINTS, invalid};
use crate::cad3d::{CutPolyline, Plane3D, plane_polylines};
use cad_envelope::ToolError;
use serde::Serialize;

pub(super) enum Section {
    Plane(Plane3D),
    Polyline(Vec<SectionLeg>),
}

pub(super) struct SectionLeg {
    plane: Plane3D,
    xy_unit: [f64; 2],
    length: f64,
}

#[derive(Serialize)]
pub(super) struct SectionReport {
    polylines: Vec<SectionLine>,
    coplanar_triangles: usize,
}

#[derive(Serialize)]
struct SectionLine {
    #[serde(flatten)]
    polyline: CutPolyline,
    #[serde(skip_serializing_if = "Option::is_none")]
    segment_index: Option<usize>,
}

impl Section {
    pub fn from_input(
        plane: Option<[[f64; 2]; 2]>,
        polyline: Option<Vec<[f64; 2]>>,
    ) -> Result<Option<Self>, ToolError> {
        match (plane, polyline) {
            (Some(points), None) => Ok(Some(Self::Plane(SectionLeg::new(points)?.plane))),
            (None, Some(points)) if (2..=33).contains(&points.len()) => {
                let segments = points
                    .windows(2)
                    .map(|p| SectionLeg::new([p[0], p[1]]))
                    .collect::<Result<Vec<_>, _>>()?;
                Ok(Some(Self::Polyline(segments)))
            }
            (None, None) => Ok(None),
            _ => Err(invalid(
                "Supply either section_plane or a section_polyline with 2 to 33 XY points.",
            )),
        }
    }

    pub fn cut(&self, shell: &Shell, points: &mut usize) -> Result<SectionReport, ToolError> {
        let mesh = joined_mesh(std::iter::once(shell));
        let mut result = SectionReport {
            polylines: Vec::new(),
            coplanar_triangles: 0,
        };
        let mut append = |lines: Vec<CutPolyline>, segment_index| -> Result<(), ToolError> {
            for polyline in lines {
                *points += polyline.points.len();
                if *points > MAX_SECTION_POINTS {
                    return Err(invalid("Section exceeds the 20,000-point response limit."));
                }
                result.polylines.push(SectionLine {
                    polyline,
                    segment_index,
                });
            }
            Ok(())
        };
        match self {
            Self::Plane(plane) => {
                let (lines, report) = plane_polylines(&mesh, *plane);
                append(lines, None)?;
                result.coplanar_triangles = report.coplanar_triangles;
            }
            Self::Polyline(legs) => {
                for (i, leg) in legs.iter().enumerate() {
                    let (lines, report) = plane_polylines(&mesh, leg.plane);
                    for line in lines {
                        append(leg.clip(line), Some(i))?;
                    }
                    result.coplanar_triangles += report.coplanar_triangles;
                }
            }
        }
        Ok(result)
    }
}

impl SectionLeg {
    fn new([[x, y], [end_x, end_y]]: [[f64; 2]; 2]) -> Result<Self, ToolError> {
        let dx = end_x - x;
        let dy = end_y - y;
        let length = dx.hypot(dy);
        if !length.is_finite() || length <= 1e-12 {
            return Err(invalid(
                "Section XY endpoints must form a finite, nonzero segment.",
            ));
        }
        let xy_unit = [dx / length, dy / length];
        let plane = Plane3D::from_point_normal([x, y, 0.0], [-xy_unit[1], xy_unit[0], 0.0])?;
        Ok(Self {
            plane,
            xy_unit,
            length,
        })
    }

    fn station(&self, p: Point) -> f64 {
        (p[0] - self.plane.origin[0]) * self.xy_unit[0]
            + (p[1] - self.plane.origin[1]) * self.xy_unit[1]
    }

    fn clip_edge(&self, a: Point, b: Point) -> Option<[Point; 2]> {
        let s0 = self.station(a);
        let s1 = self.station(b);
        if s0.max(s1) < 0.0 || s0.min(s1) > self.length {
            return None;
        }
        let adjust = |point, station: f64| {
            let clipped = station.clamp(0.0, self.length);
            if clipped == station {
                point
            } else {
                let fraction = (clipped - s0) / (s1 - s0);
                std::array::from_fn(|axis| a[axis] + fraction * (b[axis] - a[axis]))
            }
        };
        let start = adjust(a, s0);
        let end = adjust(b, s1);
        (start != end).then_some([start, end])
    }

    fn clip(&self, mut line: CutPolyline) -> Vec<CutPolyline> {
        if line.closed {
            // Start clipped loops at an outside vertex to avoid splitting a retained
            // span across the original loop seam.
            if let Some(index) = line
                .points
                .iter()
                .position(|&point| !(0.0..=self.length).contains(&self.station(point)))
            {
                line.points.rotate_left(index);
                line.points.push(line.points[0]);
            } else {
                return vec![line];
            }
        }
        let mut paths: Vec<CutPolyline> = Vec::new();
        for edge in line.points.windows(2) {
            let Some([a, b]) = self.clip_edge(edge[0], edge[1]) else {
                continue;
            };
            if let Some(last) = paths
                .last_mut()
                .filter(|path| path.points.last() == Some(&a))
            {
                last.points.push(b);
            } else {
                paths.push(CutPolyline {
                    points: vec![a, b],
                    closed: false,
                });
            }
        }
        paths
    }
}
