use cad_envelope::ToolError;
use gdal::{
    spatial_ref::{AxisMappingStrategy, CoordTransform, SpatialRef},
    vector::{Geometry, OGRwkbGeometryType, geometry_type_flatten, geometry_type_has_z},
};
use serde_json::Value;

use super::{LookupResult, external, invalid, resource_limit};

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Dimension {
    Point,
    Line,
    Area,
}

pub(super) struct Input {
    geometry: Geometry,
    crs: SpatialRef,
    pub dimension: Dimension,
}

impl Input {
    pub fn parse(value: &Value, epsg: u32) -> LookupResult<Self> {
        if !gdal::version::VersionInfo::has_geos() {
            return Err(ToolError::new(
                "E_CONFIG",
                "Install GDAL with GEOS support for spatial lookups.",
            ));
        }
        let dimension = match value.get("type").and_then(Value::as_str) {
            Some("Point") => Dimension::Point,
            Some("LineString" | "MultiLineString") => Dimension::Line,
            Some("Polygon" | "MultiPolygon") => Dimension::Area,
            _ => {
                return Err(invalid(
                    "Use a GeoJSON Point, LineString, Polygon, MultiLineString or MultiPolygon geometry.",
                ));
            }
        };
        let coordinates = value
            .get("coordinates")
            .filter(|value| value.is_array())
            .ok_or_else(|| invalid("Supply a GeoJSON coordinates array."))?;
        let source =
            serde_json::json!({"type": value["type"], "coordinates": coordinates}).to_string();
        if source.len() > 256 * 1024 {
            return Err(resource_limit("The input geometry exceeds 256 KiB."));
        }
        let geometry = Geometry::from_geojson(&source)
            .map_err(|_| invalid("Supply a valid GeoJSON geometry."))?;
        if geometry.is_empty() || !geometry.is_valid() {
            return Err(invalid(
                "Supply a non-empty, valid geometry with finite coordinates.",
            ));
        }
        let crs = spatial_ref(epsg, AxisMappingStrategy::TraditionalGisOrder)
            .map_err(|_| invalid("Use an EPSG code supported by the installed PROJ database."))?;
        if crs.is_geocentric() && !geometry_type_has_z(geometry.geometry_type()) {
            return Err(invalid("Geocentric coordinates require X, Y and Z."));
        }
        Ok(Self {
            geometry,
            crs,
            dimension,
        })
    }

    pub fn project(&self, epsg: u32, order: AxisMappingStrategy) -> LookupResult<Geometry> {
        let target = spatial_ref(epsg, order)
            .map_err(|_| ToolError::new("E_CONFIG", "A lookup CRS is unavailable in PROJ."))?;
        let transformer = CoordTransform::new(&self.crs, &target)
            .map_err(|_| invalid("Cannot transform the input CRS to the lookup CRS."))?;
        let mut projected = self.geometry.transform(&transformer).map_err(|_| {
            invalid("Cannot project the coordinates. Check their order, CRS and extent.")
        })?;
        projected.flatten_to_2d();
        let bounds = bounds(&projected);
        if !bounds.iter().all(|coordinate| coordinate.is_finite())
            || !projected.is_valid()
            || self.dimension.measure(&projected) <= 0.0
        {
            return Err(invalid(
                "The geometry must have finite coordinates and positive length or area after reprojection.",
            ));
        }
        Ok(projected)
    }

    pub fn check_span(&self, maximum: f64, lookup: &str) -> LookupResult<()> {
        let projected = self.project(3035, AxisMappingStrategy::TraditionalGisOrder)?;
        let [x1, y1, x2, y2] = bounds(&projected);
        if x2 - x1 > maximum || y2 - y1 > maximum {
            return Err(resource_limit(&format!(
                "The {lookup} bounding box may span at most {} km in each direction.",
                maximum / 1000.0
            )));
        }
        Ok(())
    }
}

impl Dimension {
    fn measure(self, geometry: &Geometry) -> f64 {
        use OGRwkbGeometryType::{
            wkbGeometryCollection as WKB_GEOMETRY_COLLECTION, wkbLineString as WKB_LINE_STRING,
            wkbMultiLineString as WKB_MULTI_LINE_STRING, wkbMultiPolygon as WKB_MULTI_POLYGON,
            wkbPolygon as WKB_POLYGON,
        };
        match (self, geometry_type_flatten(geometry.geometry_type())) {
            (Self::Point, _) => 1.0,
            (Self::Line, WKB_LINE_STRING | WKB_MULTI_LINE_STRING) => geometry.length(),
            (Self::Area, WKB_POLYGON | WKB_MULTI_POLYGON) => geometry.area(),
            (_, WKB_GEOMETRY_COLLECTION) => (0..geometry.geometry_count())
                .map(|index| self.measure(&geometry.get_geometry(index)))
                .sum(),
            _ => 0.0,
        }
    }

    pub fn share(
        self,
        query: &Geometry,
        candidate: &Geometry,
        provider: &str,
    ) -> LookupResult<Option<f64>> {
        if !query.intersects(candidate) {
            return Ok(None);
        }
        if self == Self::Point {
            return Ok(Some(1.0));
        }
        let clipped = query
            .intersection(candidate)
            .ok_or_else(|| external(provider, "intersection failed"))?;
        Ok(Some(
            (self.measure(&clipped) / self.measure(query)).clamp(0.0, 1.0),
        ))
    }
}

fn spatial_ref(epsg: u32, order: AxisMappingStrategy) -> gdal::errors::Result<SpatialRef> {
    let mut crs = SpatialRef::from_epsg(epsg)?;
    crs.set_axis_mapping_strategy(order);
    Ok(crs)
}

pub(super) fn bounds(geometry: &Geometry) -> [f64; 4] {
    let envelope = geometry.envelope();
    [envelope.MinX, envelope.MinY, envelope.MaxX, envelope.MaxY]
}

pub(super) fn boxes_overlap(a: [f64; 4], b: [f64; 4]) -> bool {
    a[0] <= b[2] && a[2] >= b[0] && a[1] <= b[3] && a[3] >= b[1]
}
