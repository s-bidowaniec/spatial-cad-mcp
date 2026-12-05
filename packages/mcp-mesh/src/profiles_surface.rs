//! Reconstruct a conforming 2.5D TIN from explicit station/offset/elevation sections.

use std::ops::Range;

use cad_envelope::ToolError;
use geo::algorithm::kernels::{Kernel, Orientation, RobustKernel};
use geo::line_intersection::{LineIntersection, line_intersection};
use geo::{Coord, Line};
use rmcp::schemars;
use rstar::{RTree, RTreeObject, primitives::GeomWithData};
use serde::Deserialize;

use crate::mesh::{Face, Mesh, MeshFormat};
use crate::profile::{Axis, StationDirection};

#[derive(Debug, Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Section {
    /// Station, in the same units as XY.
    pub station: f64,
    /// [Right-positive offset, absolute Z] pairs in strictly increasing offset order.
    #[schemars(length(min = 2))]
    pub samples: Vec<[f64; 2]>,
}

pub(crate) struct ProfilesSurface {
    pub mesh: Mesh,
    pub sections: Vec<Range<usize>>,
}

pub(crate) fn build(
    axis: &[[f64; 2]],
    station_start: f64,
    direction: StationDirection,
    [min, max]: [f64; 2],
    mut profiles: Vec<Section>,
) -> Result<ProfilesSurface, ToolError> {
    let axis = Axis::new(axis)?;
    let sign = direction.sign();
    let stations: Vec<_> = axis.stations(station_start, sign).collect();
    if stations.iter().any(|station| !station.is_finite())
        || stations.windows(2).any(|p| sign * p[0] >= sign * p[1])
    {
        return Err(invalid("Axis stations must be finite and distinct."));
    }
    let end = stations[stations.len() - 1];
    if !min.is_finite()
        || !max.is_finite()
        || min >= max
        || min < station_start.min(end)
        || max > station_start.max(end)
    {
        return Err(invalid(
            "Use an increasing station_range within the axis station limits.",
        ));
    }
    profiles.sort_by(|a, b| a.station.total_cmp(&b.station));
    if profiles.iter().any(|p| !p.station.is_finite())
        || profiles.windows(2).any(|p| p[0].station >= p[1].station)
        || profiles.first().map(|p| p.station) != Some(min)
        || profiles.last().map(|p| p.station) != Some(max)
    {
        return Err(invalid(
            "Supply distinct profiles within station_range and include both endpoints.",
        ));
    }
    let sections = profiles
        .into_iter()
        .map(|profile| {
            let (origin, normal) = axis.section_frame(&stations, sign, profile.station)?;
            ProfileRow::new(profile.samples, origin, normal)
        })
        .collect::<Result<Vec<_>, _>>()?;
    loft(&sections)
}

struct ProfileRow {
    samples: Vec<[f64; 2]>,
    knots: Vec<f64>,
    origin: [f64; 2],
    normal: [f64; 2],
}

impl ProfileRow {
    fn new(samples: Vec<[f64; 2]>, origin: [f64; 2], normal: [f64; 2]) -> Result<Self, ToolError> {
        if samples.len() < 2
            || samples.iter().flatten().any(|value| !value.is_finite())
            || samples.windows(2).any(|pair| pair[0][0] >= pair[1][0])
        {
            return Err(invalid(
                "Supply at least two finite [offset, z] samples with increasing offsets.",
            ));
        }
        let first = samples[0][0];
        let width = samples[samples.len() - 1][0] - first;
        let knots: Vec<_> = samples
            .iter()
            .map(|[offset, _]| (offset - first) / width)
            .collect();
        if !width.is_finite() || knots.windows(2).any(|pair| pair[0] >= pair[1]) {
            return Err(invalid(
                "Profile offsets cannot be resolved across the section width.",
            ));
        }
        Ok(Self {
            samples,
            knots,
            origin,
            normal,
        })
    }

    fn location(&self, u: f64) -> [f64; 3] {
        let [offset, z] = match self.knots.binary_search_by(|k| k.total_cmp(&u)) {
            Ok(index) => self.samples[index],
            Err(high) => {
                let low = high - 1;
                let weight = (u - self.knots[low]) / (self.knots[high] - self.knots[low]);
                let [offset_a, z_a] = self.samples[low];
                let [offset_b, z_b] = self.samples[high];
                [
                    offset_a + weight * (offset_b - offset_a),
                    (1.0 - weight) * z_a + weight * z_b,
                ]
            }
        };
        let [x, y] = self.origin;
        let [nx, ny] = self.normal;
        [x + nx * offset, y + ny * offset, z]
    }
}

fn union(left: &[f64], right: &[f64]) -> Vec<f64> {
    let mut knots: Vec<_> = left.iter().chain(right).copied().collect();
    knots.sort_by(f64::total_cmp);
    knots.dedup();
    knots
}

fn loft(rows: &[ProfileRow]) -> Result<ProfilesSurface, ToolError> {
    let strips: Vec<_> = rows
        .windows(2)
        .map(|p| union(&p[0].knots, &p[1].knots))
        .collect();
    let mut vertices = Vec::new();
    let mut sections = Vec::with_capacity(rows.len());
    let mut row_knots = Vec::with_capacity(rows.len());
    for (index, row) in rows.iter().enumerate() {
        let upstream = index.checked_sub(1).map_or(&[][..], |i| &strips[i]);
        let downstream = strips.get(index).map_or(&[][..], Vec::as_slice);
        let knots = union(upstream, downstream);
        let start = vertices.len();
        vertices.extend(knots.iter().map(|&u| row.location(u)));
        sections.push(start..vertices.len());
        row_knots.push(knots);
    }
    if vertices.iter().flatten().any(|value| !value.is_finite()) {
        return Err(invalid(
            "Use profile coordinates and elevations within the numeric range.",
        ));
    }

    let mut faces = Vec::new();
    for (index, strip) in strips.iter().enumerate() {
        let a = row_indices(strip, &row_knots[index], sections[index].start);
        let b = row_indices(strip, &row_knots[index + 1], sections[index + 1].start);
        for (a, b) in a.windows(2).zip(b.windows(2)) {
            // Keep each strip's diagonal. Split its two triangles along the seam
            // to include any extra knots required by the neighboring strip.
            for node in a[0]..a[1] {
                add_face(&mut faces, &vertices, [node, node + 1, b[1]])?;
            }
            for node in b[0]..b[1] {
                add_face(&mut faces, &vertices, [a[0], node + 1, node])?;
            }
        }
    }

    validate_boundary(&vertices, &sections)?;
    Ok(ProfilesSurface {
        mesh: Mesh {
            format: MeshFormat::Sms2dm,
            vertices,
            faces,
        },
        sections,
    })
}

fn row_indices(strip: &[f64], row: &[f64], start: usize) -> Vec<usize> {
    let mut position = 0;
    strip
        .iter()
        .map(|&knot| {
            // Every strip knot is present in both of its rows, in the same order.
            while row[position] < knot {
                position += 1;
            }
            start + position
        })
        .collect()
}

fn xy([x, y, _]: [f64; 3]) -> Coord {
    Coord { x, y }
}

fn add_face(
    faces: &mut Vec<Face>,
    vertices: &[[f64; 3]],
    ids: [usize; 3],
) -> Result<(), ToolError> {
    let [a, b, c] = ids.map(|id| xy(vertices[id]));
    let area = (b.x - a.x) * (c.y - a.y) - (b.y - a.y) * (c.x - a.x);
    if !area.is_finite()
        || area <= 0.0
        || RobustKernel::orient2d(a, b, c) != Orientation::CounterClockwise
    {
        return Err(invalid(
            "The loft has a folded or degenerate facet. Check the axis and offsets.",
        ));
    }
    faces.push(Face {
        id: faces.len() as i64 + 1,
        verts: ids.to_vec(),
        part: "material_1".into(),
    });
    Ok(())
}

fn validate_boundary(vertices: &[[f64; 3]], sections: &[Range<usize>]) -> Result<(), ToolError> {
    // The abstract mesh is a disk. With all facets oriented positively, a
    // simple outer boundary guarantees the projected interior is one-to-one.
    let first = &sections[0];
    let last = &sections[sections.len() - 1];
    let interior = &sections[1..sections.len() - 1];
    let boundary: Vec<_> = first
        .clone()
        .chain(interior.iter().map(|row| row.end - 1))
        .chain(last.clone().rev())
        .chain(interior.iter().rev().map(|row| row.start))
        .map(|index| xy(vertices[index]))
        .collect();
    let count = boundary.len();
    let edges: Vec<_> = (0..count)
        .map(|i| GeomWithData::new(Line::new(boundary[i], boundary[(i + 1) % count]), i))
        .collect();
    let tree = RTree::bulk_load(edges);
    for edge in &tree {
        for other in tree.locate_in_envelope_intersecting(&edge.envelope()) {
            if other.data <= edge.data {
                continue;
            }
            let adjacent =
                other.data == edge.data + 1 || (edge.data == 0 && other.data == count - 1);
            if let Some(intersection) = line_intersection(*edge.geom(), *other.geom()) {
                if !adjacent || matches!(intersection, LineIntersection::Collinear { .. }) {
                    return Err(invalid(
                        "The loft boundary crosses or touches itself in XY.",
                    ));
                }
            }
        }
    }
    Ok(())
}

fn invalid(message: &str) -> ToolError {
    ToolError::new("invalid_input", message)
}
