//! Clipping and sectioning triangles in local station/offset/elevation coordinates.

use super::{Slopes, close};

pub(super) type Point = [f64; 3];

#[derive(Clone, Copy)]
pub(super) struct Edge(Point, Point);

fn interpolate(a: Point, b: Point, axis: usize, level: f64) -> Point {
    let fraction = (level - a[axis]) / (b[axis] - a[axis]);
    let mut point = std::array::from_fn(|i| (b[i] - a[i]).mul_add(fraction, a[i]));
    point[axis] = level;
    point
}

fn clip(polygon: Vec<Point>, axis: usize, level: f64, sign: f64) -> Vec<Point> {
    let mut result = Vec::new();
    for (a, b) in edges(&polygon) {
        let inside_a = sign * (a[axis] - level) >= 0.0;
        let inside_b = sign * (b[axis] - level) >= 0.0;
        if inside_a {
            result.push(a);
        }
        if inside_a != inside_b {
            // Use the same interpolation order on both sides of a shared edge.
            let (lo, hi) = if a[axis] < b[axis] { (a, b) } else { (b, a) };
            result.push(interpolate(lo, hi, axis, level));
        }
    }
    result
}

fn edges(polygon: &[Point]) -> impl Iterator<Item = (Point, Point)> + '_ {
    polygon
        .iter()
        .copied()
        .zip(polygon.iter().copied().cycle().skip(1))
}

pub(super) struct Facet {
    polygon: Vec<Point>,
    pub(super) start: f64,
    pub(super) end: f64,
    pub(super) gradient: [f64; 2],
}

#[derive(Clone, Copy)]
pub(super) struct Boundary {
    pub(super) distance: f64,
    pub(super) height: f64,
    pub(super) edge: Edge,
}

impl Edge {
    pub(super) fn at(self, station: f64) -> Boundary {
        let point = if self.0[0] == self.1[0] {
            self.0
        } else {
            interpolate(self.0, self.1, 0, station.clamp(self.0[0], self.1[0]))
        };
        Boundary {
            distance: point[1],
            height: point[2],
            edge: self,
        }
    }
}

impl Facet {
    pub(super) fn new(triangle: [Point; 3], length: f64, reach: f64) -> Option<Self> {
        let [a, b, c] = triangle;
        let u: Point = std::array::from_fn(|i| b[i] - a[i]);
        let v: Point = std::array::from_fn(|i| c[i] - a[i]);
        let det = u[0] * v[1] - u[1] * v[0];
        if det == 0.0 {
            return None;
        }
        let mut polygon = triangle.to_vec();
        for (axis, level, sign) in [
            (0, 0.0, 1.0),
            (0, length, -1.0),
            (1, 0.0, 1.0),
            (1, reach, -1.0),
        ] {
            polygon = clip(polygon, axis, level, sign);
            if polygon.is_empty() {
                return None;
            }
        }
        let start = polygon.iter().map(|p| p[0]).fold(length, f64::min);
        let end = polygon.iter().map(|p| p[0]).fold(0.0, f64::max);
        let gradient = [
            (u[2] * v[1] - u[1] * v[2]) / det,
            (u[0] * v[2] - u[2] * v[0]) / det,
        ];
        Some(Self {
            polygon,
            start,
            end,
            gradient,
        })
    }

    pub(super) fn add_events(&self, slopes: Slopes, events: &mut Vec<f64>) {
        for (a, b) in edges(&self.polygon) {
            events.push(a[0]);
            for slope in [slopes.cut, slopes.fill] {
                let ra = (-slope).mul_add(a[1], a[2]);
                let rb = (-slope).mul_add(b[1], b[2]);
                if (ra < 0.0 && rb > 0.0) || (rb < 0.0 && ra > 0.0) {
                    events.push((b[0] - a[0]).mul_add(ra / (ra - rb), a[0]));
                }
            }
        }
    }

    pub(super) fn section(&self, station: f64) -> Option<[Boundary; 2]> {
        let station = station.clamp(self.start, self.end);
        let mut bounds: Option<[Boundary; 2]> = None;
        for (a, b) in edges(&self.polygon) {
            let (a, b) = if a[0] <= b[0] { (a, b) } else { (b, a) };
            if station < a[0] || station > b[0] {
                continue;
            }
            let samples = if a[0] == b[0] {
                [Edge(a, a).at(station), Edge(b, b).at(station)]
            } else {
                [Edge(a, b).at(station); 2]
            };
            for sample in samples {
                let [lo, hi] = bounds.get_or_insert([sample; 2]);
                if sample.distance < lo.distance {
                    *lo = sample;
                }
                if sample.distance > hi.distance {
                    *hi = sample;
                }
            }
        }
        bounds
    }
}

pub(super) fn active_at(facet: &Facet, station: f64) -> bool {
    (facet.start <= station || close(facet.start, station))
        && (facet.end >= station || close(facet.end, station))
}
