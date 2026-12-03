//! Follow the terrain along a lateral ray at each station of the sweep.

use super::facet::{self, Boundary, Edge, Facet};
use super::{Miss, Slopes, close};
use std::collections::BTreeSet;

#[derive(Clone, Copy)]
pub(super) struct Hit {
    station: f64,
    pub(super) distance: f64,
    pub(super) slope: f64,
    track: Track,
}

#[derive(Clone, Copy)]
enum Track {
    Edge(Edge),
    Plane(f64),
}

impl Hit {
    pub(super) fn at(self, station: f64, reach: f64) -> f64 {
        let offset = match self.track {
            Track::Edge(edge) => edge.at(station).distance,
            Track::Plane(rate) => rate.mul_add(station - self.station, self.distance),
        };
        offset.clamp(0.0, reach)
    }
}

pub(super) type Ray = Result<Hit, Miss>;

pub(super) struct Sweep<'a> {
    facets: &'a [Facet],
    active: BTreeSet<usize>,
    next: usize,
    slopes: Slopes,
    reach: f64,
}

impl Sweep<'_> {
    pub(super) fn new(facets: &[Facet], slopes: Slopes, reach: f64) -> Sweep<'_> {
        Sweep {
            facets,
            active: BTreeSet::new(),
            next: 0,
            slopes,
            reach,
        }
    }

    pub(super) fn cast(&mut self, station: f64) -> Ray {
        while let Some(facet) = self.facets.get(self.next) {
            if facet.start > station && !close(facet.start, station) {
                break;
            }
            self.active.insert(self.next);
            self.next += 1;
        }
        self.active
            .retain(|&i| facet::active_at(&self.facets[i], station));
        let mut sections: Vec<_> = self
            .active
            .iter()
            .filter_map(|&i| {
                let facet = &self.facets[i];
                Some((facet.section(station)?, facet.gradient))
            })
            .collect();
        sections.sort_by(|(a, _), (b, _)| {
            a[0].distance
                .total_cmp(&b[0].distance)
                .then_with(|| b[1].distance.total_cmp(&a[1].distance))
        });
        first_hit(&sections, station, self.slopes, self.reach)
    }
}

fn first_hit(
    sections: &[([Boundary; 2], [f64; 2])],
    station: f64,
    slopes: Slopes,
    reach: f64,
) -> Ray {
    let mut previous: Option<Boundary> = None;
    let Some((first, _)) = sections.first() else {
        return Err(Miss::TerrainGap);
    };
    if !close(first[0].distance, 0.0) {
        return Err(Miss::TerrainGap);
    }
    let slope = if first[0].height > 0.0 {
        slopes.cut
    } else {
        slopes.fill
    };
    for &([lo, hi], gradient) in sections {
        if let Some(end) = previous {
            if hi.distance <= end.distance {
                continue;
            }
            if !close(lo.distance, end.distance) {
                return Err(Miss::TerrainGap);
            }
            if !close(lo.height, end.height) {
                return Err(Miss::TerrainStep);
            }
        }
        if let Some(hit) = section_hit(lo, hi, gradient, station, slope) {
            return Ok(hit);
        }
        previous = Some(hi);
    }
    if previous.is_some_and(|end| close(end.distance, reach)) {
        Err(Miss::SearchLimit)
    } else {
        Err(Miss::TerrainGap)
    }
}

fn section_hit(
    lo: Boundary,
    hi: Boundary,
    gradient: [f64; 2],
    station: f64,
    slope: f64,
) -> Option<Hit> {
    let low = (-slope).mul_add(lo.distance, lo.height);
    let high = (-slope).mul_add(hi.distance, hi.height);
    let low_zero = close(lo.height, slope * lo.distance);
    let high_zero = close(hi.height, slope * hi.distance);
    if !low_zero && !high_zero && low.is_sign_positive() == high.is_sign_positive() {
        return None;
    }
    if low_zero && high_zero {
        return Some(Hit {
            station,
            distance: lo.distance,
            slope,
            track: Track::Edge(lo.edge),
        });
    }
    let distance = if low_zero {
        lo.distance
    } else if high_zero {
        hi.distance
    } else {
        (hi.distance - lo.distance).mul_add(low / (low - high), lo.distance)
    };
    let rate = -gradient[0] / (gradient[1] - slope);
    Some(Hit {
        station,
        distance,
        slope,
        track: Track::Plane(rate),
    })
}
