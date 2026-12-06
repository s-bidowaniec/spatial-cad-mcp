//! Station and lateral-offset sampling along a planar polyline.

use crate::mesh::{Mesh, sample_elevations_raw};
use cad_envelope::{Page, ToolError, paginate_with};
use rmcp::schemars;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, Deserialize, schemars::JsonSchema)]
#[serde(rename_all = "snake_case")]
pub(crate) enum StationDirection {
    Increasing,
    Decreasing,
}

impl StationDirection {
    pub(crate) fn sign(self) -> f64 {
        match self {
            Self::Increasing => 1.0,
            Self::Decreasing => -1.0,
        }
    }
}

#[derive(Debug, Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct ProfileParams {
    /// Surface mesh file (.2dm, .obj, .stl) relative to MCP_CAD_WORKSPACE_ROOT.
    pub mesh_path: String,
    /// Ordered XY polyline with at least two points and no zero-length segments.
    pub axis: Vec<[f64; 2]>,
    /// Station at the first axis vertex, in the same units as XY.
    pub station_start: f64,
    /// Whether stations increase or decrease from the first axis vertex to the last.
    pub station_direction: StationDirection,
    /// Positive along-axis XY distance between samples. Both endpoints are included.
    pub station_spacing: f64,
    /// Positive distances to the left when facing increasing station, in XY units.
    /// Returned offsets are negative on this side.
    pub left_offsets: Option<Vec<f64>>,
    /// Positive distances to the right when facing increasing station, in XY units.
    /// Returned offsets are positive on this side.
    pub right_offsets: Option<Vec<f64>>,
    /// Maximum sample rows per page (default 50, cap 200).
    pub limit: Option<i64>,
    /// Zero-based sample row offset for pagination. Distinct from a lateral offset.
    pub offset: Option<i64>,
}

#[derive(Debug, Clone, Serialize)]
pub(crate) struct ProfileSample {
    station: f64,
    offset: f64,
    x: f64,
    y: f64,
    z: Option<f64>,
}

struct Segment {
    start_distance: f64,
    end_distance: f64,
    length: f64,
    tangent: [f64; 2],
}

pub(crate) struct Axis {
    points: Vec<[f64; 2]>,
    segments: Vec<Segment>,
}

impl Axis {
    pub(crate) fn new(axis: &[[f64; 2]]) -> Result<Self, ToolError> {
        Ok(Self {
            segments: segments(axis)?,
            points: axis.to_vec(),
        })
    }

    pub(crate) fn length(&self) -> f64 {
        self.segments
            .last()
            .map_or(0.0, |segment| segment.end_distance)
    }

    fn location(&self, index: usize, along_segment: f64) -> [f64; 2] {
        let segment = &self.segments[index];
        let [ax, ay] = self.points[index];
        let [bx, by] = self.points[index + 1];
        let fraction = along_segment / segment.length;
        [ax + fraction * (bx - ax), ay + fraction * (by - ay)]
    }

    /// Axis vertex stations in axis order, including both endpoints.
    pub(crate) fn stations(&self, start: f64, sign: f64) -> impl Iterator<Item = f64> + '_ {
        std::iter::once(start).chain(
            self.segments
                .iter()
                .map(move |s| start + sign * s.end_distance),
        )
    }

    /// Evaluate an in-range station with a bisector tangent at interior vertices.
    pub(crate) fn section_frame(
        &self,
        stations: &[f64],
        sign: f64,
        station: f64,
    ) -> Result<([f64; 2], [f64; 2]), ToolError> {
        let preceding = stations.partition_point(|value| sign * *value <= sign * station) - 1;
        let vertex = [preceding, preceding + 1].into_iter().find(|&index| {
            if index == 0 || index >= self.segments.len() {
                return false;
            }
            let value = stations[index];
            let distance = self.segments[index - 1].end_distance;
            let roundoff = 4.0 * f64::EPSILON * value.abs().max(distance);
            let gap = (value - stations[index - 1])
                .abs()
                .min((stations[index + 1] - value).abs());
            // Bound snapping by the local spacing when stations have a large origin.
            (station - value).abs() <= roundoff.min(gap / 4.0)
        });
        let index = vertex.unwrap_or(preceding);
        if index == self.segments.len() {
            let [dx, dy] = self.segments[index - 1].tangent;
            return Ok((self.points[index], [sign * dy, -sign * dx]));
        }
        let segment = &self.segments[index];
        let [mut dx, mut dy] = segment.tangent;
        let origin = if vertex.is_some() {
            let [previous_x, previous_y] = self.segments[index - 1].tangent;
            let length = (dx + previous_x).hypot(dy + previous_y);
            if length <= f64::EPSILON {
                return Err(invalid(
                    "Cannot place a section at a reversing axis vertex.",
                ));
            }
            dx = (dx + previous_x) / length;
            dy = (dy + previous_y) / length;
            self.points[index]
        } else if index == 0 && station == stations[0] {
            self.points[0]
        } else {
            let along = (sign * (station - stations[index])).min(segment.length);
            self.location(index, along)
        };
        Ok((origin, [sign * dy, -sign * dx]))
    }
}

pub(crate) struct Profile {
    axis: Axis,
    start: f64,
    sign: f64,
    spacing: f64,
    offsets: Vec<f64>,
    last_station_index: usize,
    row_count: usize,
}

impl Profile {
    pub(crate) fn new(params: &ProfileParams) -> Result<Self, ToolError> {
        let start = params.station_start;
        let spacing = params.station_spacing;
        let sign = params.station_direction.sign();
        if !start.is_finite() || !spacing.is_finite() || spacing <= 0.0 {
            return Err(invalid(
                "Use a finite station_start and a positive finite station_spacing.",
            ));
        }
        let axis = Axis::new(&params.axis)?;
        let length = axis.length();
        if !(start + sign * length).is_finite() {
            return Err(invalid("The final station must be finite."));
        }
        let mut offsets = vec![0.0];
        for (values, side) in [(&params.left_offsets, -1.0), (&params.right_offsets, 1.0)] {
            for &value in values.as_deref().unwrap_or_default() {
                if !value.is_finite() || value <= 0.0 {
                    return Err(invalid(
                        "Use positive finite distances in left_offsets and right_offsets.",
                    ));
                }
                offsets.push(side * value);
            }
        }
        offsets.sort_by(f64::total_cmp);
        offsets.dedup();

        let intervals = length / spacing;
        let nearest = intervals.round();
        // Suppress a duplicate endpoint when division rounds just past an integer.
        let intervals =
            if nearest >= 1.0 && (intervals - nearest).abs() <= 2.0 * f64::EPSILON * intervals {
                nearest
            } else {
                intervals.ceil().max(1.0)
            };
        if intervals >= (usize::MAX as f64).min(4_503_599_627_370_496.0) {
            return Err(invalid("Too many stations. Increase station_spacing."));
        }
        let last_station_index = intervals as usize;
        let row_count = (last_station_index + 1)
            .checked_mul(offsets.len())
            .ok_or_else(|| {
                invalid("Too many profile rows. Use larger spacing or fewer offsets.")
            })?;
        Ok(Self {
            axis,
            start,
            sign,
            spacing,
            offsets,
            last_station_index,
            row_count,
        })
    }

    pub(crate) fn length(&self) -> f64 {
        self.axis.length()
    }

    fn location(&self, row: usize) -> ProfileSample {
        let station_index = row / self.offsets.len();
        let offset = self.offsets[row % self.offsets.len()];
        let length = self.length();
        let at_end = station_index == self.last_station_index;
        let distance = if at_end {
            length
        } else {
            station_index as f64 * self.spacing
        };
        let index = self
            .axis
            .segments
            .partition_point(|segment| segment.end_distance <= distance)
            .min(self.axis.segments.len() - 1);
        let segment = &self.axis.segments[index];
        let [dx, dy] = segment.tangent;
        let [x, y] = if at_end {
            self.axis.points[index + 1]
        } else {
            self.axis.location(index, distance - segment.start_distance)
        };
        ProfileSample {
            station: self.start + self.sign * distance,
            offset,
            x: x + offset * self.sign * dy,
            y: y - offset * self.sign * dx,
            z: None,
        }
    }

    pub(crate) fn sample(
        &self,
        mesh: &Mesh,
        limit: Option<i64>,
        offset: Option<i64>,
    ) -> Result<Page<ProfileSample>, ToolError> {
        let mut page = paginate_with(self.row_count, limit, offset, |range| {
            range.map(|row| self.location(row)).collect()
        })?;
        let points: Vec<_> = page.items.iter().map(|row| [row.x, row.y]).collect();
        if points.iter().flatten().any(|value| !value.is_finite()) {
            return Err(invalid(
                "Offset coordinates exceed the numeric range. Use smaller offsets.",
            ));
        }
        for (row, elevation) in page
            .items
            .iter_mut()
            .zip(sample_elevations_raw(mesh, &points))
        {
            if elevation.z.is_some_and(|z| !z.is_finite()) {
                return Err(invalid(
                    "Surface elevations exceed the supported numeric range.",
                ));
            }
            row.z = elevation.z;
        }
        Ok(page)
    }
}

fn segments(axis: &[[f64; 2]]) -> Result<Vec<Segment>, ToolError> {
    if axis.len() < 2 || axis.iter().flatten().any(|value| !value.is_finite()) {
        return Err(invalid("Supply at least two finite [x, y] axis vertices."));
    }
    let mut distance = 0.0;
    axis.windows(2)
        .map(|pair| {
            let dx = pair[1][0] - pair[0][0];
            let dy = pair[1][1] - pair[0][1];
            let length = dx.hypot(dy);
            let end_distance = distance + length;
            if !end_distance.is_finite() || end_distance <= distance {
                return Err(invalid(
                    "Axis segments must have positive, representable lengths.",
                ));
            }
            let segment = Segment {
                start_distance: distance,
                end_distance,
                length,
                tangent: [dx / length, dy / length],
            };
            distance = end_distance;
            Ok(segment)
        })
        .collect()
}

fn invalid(message: &str) -> ToolError {
    ToolError::new("invalid_input", message)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn section_frame_uses_the_bisector_on_both_sides_of_a_rounded_vertex_station() {
        let axis = Axis::new(&[[0.0, 0.0], [0.1, 0.0], [0.1, 0.2], [0.4, 0.2]]).unwrap();
        let stations: Vec<_> = axis.stations(0.0, 1.0).collect();
        assert!(stations[2] > 0.3);
        for station in [0.3, stations[2].next_up()] {
            let (origin, [nx, ny]) = axis.section_frame(&stations, 1.0, station).unwrap();
            assert_eq!(origin, [0.1, 0.2]);
            assert!((nx - std::f64::consts::FRAC_1_SQRT_2).abs() <= f64::EPSILON);
            assert!((ny + std::f64::consts::FRAC_1_SQRT_2).abs() <= f64::EPSILON);
        }
        let (_, normal) = axis.section_frame(&stations, 1.0, 0.3 - 1e-12).unwrap();
        assert_eq!(normal, [1.0, 0.0]);
    }

    #[test]
    fn refuses_nonfinite_axis_coordinates() {
        let axis = [[0.0, 0.0], [f64::INFINITY, 0.0]];
        assert!(matches!(segments(&axis), Err(error) if error.code == "invalid_input"));
    }
}
