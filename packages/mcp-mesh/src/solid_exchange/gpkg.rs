use super::shell::{Shells, TriangleSoup};
use super::{invalid, unreadable};
use cad_envelope::ToolError;
use gdal::errors::GdalError;
use gdal::spatial_ref::SpatialRef;
use gdal::vector::{
    Feature, Geometry, LayerAccess, LayerOptions, OGRFieldType, OGRwkbGeometryType,
    geometry_type_flatten, geometry_type_has_z,
};
use gdal::{Dataset, DatasetOptions, DriverManager, GdalOpenFlags, vsi};
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};

const LAYER: &str = "solids";
const NAME: &str = "name";
static NEXT_DATASET: AtomicU64 = AtomicU64::new(0);

fn write_error(error: GdalError) -> ToolError {
    ToolError::new(
        "internal_error",
        format!("Cannot write solid GeoPackage: {error}"),
    )
}

pub(super) fn write(path: &Path, shells: &Shells, epsg: u32) -> Result<(), ToolError> {
    let srs = SpatialRef::from_epsg(epsg).map_err(|_| invalid("Supply a recognized EPSG CRS."))?;
    let driver = DriverManager::get_driver_by_name("GPKG").map_err(write_error)?;
    let mut dataset = driver.create_vector_only(path).map_err(write_error)?;
    let mut transaction = dataset.start_transaction().map_err(write_error)?;
    let layer = transaction
        .create_layer(LayerOptions {
            name: LAYER,
            srs: Some(&srs),
            ty: OGRwkbGeometryType::wkbPolyhedralSurfaceZ,
            options: Some(&["SPATIAL_INDEX=NO"]),
        })
        .map_err(write_error)?;
    layer
        .create_defn_fields(&[(NAME, OGRFieldType::OFTString)])
        .map_err(write_error)?;
    let name_index = layer.defn().field_index(NAME).map_err(write_error)?;
    for shell in shells.values() {
        let mut surface =
            Geometry::empty(OGRwkbGeometryType::wkbPolyhedralSurfaceZ).map_err(write_error)?;
        for &[a, b, c] in &shell.triangles {
            let mut ring =
                Geometry::empty(OGRwkbGeometryType::wkbLinearRing).map_err(write_error)?;
            for vertex in [a, b, c, a] {
                ring.add_point(shell.vertices[vertex].into());
            }
            let mut polygon =
                Geometry::empty(OGRwkbGeometryType::wkbPolygon25D).map_err(write_error)?;
            polygon.add_geometry(ring).map_err(write_error)?;
            surface.add_geometry(polygon).map_err(write_error)?;
        }
        let mut feature = Feature::new(layer.defn()).map_err(write_error)?;
        feature
            .set_field_string(name_index, &shell.name)
            .map_err(write_error)?;
        feature.set_geometry(surface).map_err(write_error)?;
        feature.create(&layer).map_err(write_error)?;
    }
    transaction.commit().map_err(write_error)?;
    dataset.close().map_err(write_error)
}

fn read_error(error: GdalError) -> ToolError {
    unreadable(format!("Cannot reopen solid GeoPackage: {error}"))
}

pub(super) fn read(mut bytes: Vec<u8>) -> Result<Shells, ToolError> {
    // Limit GDAL to the already-read input bytes. SQLite sidecars cannot resolve
    // adjacent paths in the caller's workspace from this in-memory filename.
    let id = NEXT_DATASET.fetch_add(1, Ordering::Relaxed);
    let path = format!("/vsimem/cadmesh-solid-{}-{id}.gpkg", std::process::id());
    let _memory = vsi::create_mem_file_from_ref(&path, &mut bytes).map_err(read_error)?;
    let dataset = Dataset::open_ex(
        &path,
        DatasetOptions {
            open_flags: GdalOpenFlags::GDAL_OF_VECTOR | GdalOpenFlags::GDAL_OF_VERBOSE_ERROR,
            allowed_drivers: Some(&["GPKG"]),
            ..Default::default()
        },
    )
    .map_err(read_error)?;
    if dataset.layer_count() != 1 {
        return Err(unreadable("Expected exactly one GeoPackage solids layer."));
    }
    let mut layer = dataset.layer_by_name(LAYER).map_err(read_error)?;
    let expected_features = layer.feature_count();
    let name_index = layer.defn().field_index(NAME).map_err(read_error)?;
    let mut names = std::collections::BTreeSet::new();
    let mut soup = TriangleSoup::default();
    for feature in layer.features() {
        let name = feature
            .field_as_string(name_index)
            .map_err(read_error)?
            .ok_or_else(|| unreadable("GeoPackage solid is missing its name."))?;
        if !names.insert(name.clone()) {
            return Err(unreadable("Duplicate solid name in the GeoPackage."));
        }
        let geometry = feature
            .geometry()
            .ok_or_else(|| unreadable("GeoPackage solid has no geometry."))?;
        let kind = geometry.geometry_type();
        if !geometry_type_has_z(kind)
            || !matches!(
                geometry_type_flatten(kind),
                OGRwkbGeometryType::wkbPolyhedralSurface | OGRwkbGeometryType::wkbMultiPolygon
            )
            || geometry.geometry_count() == 0
        {
            return Err(unreadable(
                "Expected a nonempty PolyhedralSurfaceZ or MultiPolygonZ.",
            ));
        }
        for index in 0..geometry.geometry_count() {
            let polygon = geometry.get_geometry(index);
            if polygon.geometry_count() != 1 {
                return Err(unreadable(
                    "Solid triangles must have a single exterior ring.",
                ));
            }
            let ring = polygon.get_geometry(0);
            if !geometry_type_has_z(ring.geometry_type())
                || ring.point_count() != 4
                || ring.get_point(0) != ring.get_point(3)
            {
                return Err(unreadable(
                    "Expected a closed triangle ring with XYZ coordinates.",
                ));
            }
            soup.add(&name, [0, 1, 2].map(|i| ring.get_point(i).into()))?;
        }
    }
    if names.len() as u64 != expected_features {
        return Err(unreadable("GeoPackage feature iteration ended early."));
    }
    soup.finish()
}
