use super::shell::{MAX_FACES, Point, Shell, Shells};
use super::{invalid, output_error, unreadable, valid_name};
use cad_envelope::ToolError;
use serde_json::{Value, json};
use std::io::Write;
use std::path::Path;

const FLOAT: u16 = 5126;
const UNSIGNED_INT: u16 = 5125;

pub(super) fn write(path: &Path, shells: &Shells) -> Result<(), ToolError> {
    let mut origin = [f64::INFINITY; 3];
    for point in shells.values().flat_map(|shell| &shell.vertices) {
        for (min, coordinate) in origin.iter_mut().zip(point) {
            *min = min.min(*coordinate);
        }
    }
    let mut buffer = Vec::new();
    let mut views = Vec::new();
    let mut accessors = Vec::new();
    let mut meshes = Vec::new();
    let mut nodes = Vec::new();

    for shell in shells.values() {
        let start = buffer.len();
        let mut min = [f32::INFINITY; 3];
        let mut max = [f32::NEG_INFINITY; 3];
        for &[x, y, z] in &shell.vertices {
            // Rotate about X by -90 degrees after subtracting the shared XYZ origin.
            let position = [
                (x - origin[0]) as f32,
                (z - origin[2]) as f32,
                (origin[1] - y) as f32,
            ];
            for (axis, coordinate) in position.into_iter().enumerate() {
                if !coordinate.is_finite() {
                    return Err(invalid("Solid extent exceeds GLB f32 position range."));
                }
                min[axis] = min[axis].min(coordinate);
                max[axis] = max[axis].max(coordinate);
                buffer.extend(coordinate.to_le_bytes());
            }
        }
        let positions = accessors.len();
        views.push(view(start, buffer.len(), 34962));
        accessors.push(json!({"bufferView": positions, "componentType": FLOAT,
            "count": shell.vertices.len(), "type": "VEC3", "min": min, "max": max }));

        let start = buffer.len();
        for triangle in &shell.triangles {
            for &index in triangle {
                buffer.extend((index as u32).to_le_bytes());
            }
        }
        let indices = accessors.len();
        views.push(view(start, buffer.len(), 34963));
        accessors.push(json!({"bufferView": indices, "componentType": UNSIGNED_INT,
            "count": shell.triangles.len() * 3, "type": "SCALAR" }));
        nodes.push(json!({"name": shell.name, "mesh": meshes.len()}));
        meshes.push(json!({"primitives": [{
            "attributes": {"POSITION": positions}, "indices": indices, "mode": 4
        }]}));
    }

    let root_nodes: Vec<_> = (0..nodes.len()).collect();
    let document = json!({
        "asset": {"version": "2.0", "generator": "spatial-cad-mcp"},
        "extras": {"source_origin_xyz": origin},
        "scene": 0, "scenes": [{"nodes": root_nodes}], "nodes": nodes, "meshes": meshes,
        "buffers": [{"byteLength": buffer.len()}], "bufferViews": views, "accessors": accessors
    });
    let mut document = document.to_string().into_bytes();
    document.resize(document.len().next_multiple_of(4), b' ');
    let total_bytes = u32::try_from(28 + document.len() + buffer.len())
        .map_err(|_| invalid("GLB exceeds the 32-bit file size limit."))?;

    let file = std::fs::File::create(path).map_err(output_error)?;
    let mut writer = std::io::BufWriter::new(file);
    writer.write_all(b"glTF").map_err(output_error)?;
    writer
        .write_all(&2_u32.to_le_bytes())
        .map_err(output_error)?;
    writer
        .write_all(&total_bytes.to_le_bytes())
        .map_err(output_error)?;
    for (kind, chunk) in [(b"JSON", document), (b"BIN\0", buffer)] {
        writer
            .write_all(&(chunk.len() as u32).to_le_bytes())
            .map_err(output_error)?;
        writer.write_all(kind).map_err(output_error)?;
        writer.write_all(&chunk).map_err(output_error)?;
    }
    writer.flush().map_err(output_error)
}

fn view(start: usize, end: usize, target: u16) -> Value {
    json!({"buffer": 0, "byteOffset": start, "byteLength": end - start, "target": target})
}

pub(super) fn read(bytes: &[u8]) -> Result<Shells, ToolError> {
    decode(bytes).ok_or_else(|| unreadable("Invalid GLB solid export. Expected embedded indexed triangles, a source XYZ origin, and named scene nodes."))
}

fn word(bytes: &[u8]) -> Option<usize> {
    Some(u32::from_le_bytes(bytes.get(..4)?.try_into().ok()?) as usize)
}

fn chunk<'a>(bytes: &mut &'a [u8], kind: &[u8; 4]) -> Option<&'a [u8]> {
    let length = word(bytes)?;
    if length % 4 != 0 || bytes.get(4..8)? != kind {
        return None;
    }
    let data = bytes.get(8..)?;
    let (chunk, rest) = data.split_at_checked(length)?;
    *bytes = rest;
    Some(chunk)
}

fn xyz(value: &Value) -> Option<Point> {
    let [x, y, z] = value.as_array()?.as_slice() else {
        return None;
    };
    Some([x.as_f64()?, y.as_f64()?, z.as_f64()?])
}

fn integer(value: &Value) -> Option<usize> {
    value.as_u64()?.try_into().ok()
}

fn offset(value: Option<&Value>) -> Option<usize> {
    value.map_or(Some(0), integer)
}

fn accessor<'a>(
    document: &Value,
    buffer: &'a [u8],
    index: &Value,
    kind: &str,
    component: u16,
    width: usize,
) -> Option<(&'a [u8], usize)> {
    let accessor = document["accessors"].get(integer(index)?)?;
    if accessor["type"] != kind
        || accessor["componentType"] != component
        || accessor.get("sparse").is_some()
        || accessor
            .get("normalized")
            .is_some_and(|normalized| normalized != false)
    {
        return None;
    }
    let view = document["bufferViews"].get(integer(&accessor["bufferView"])?)?;
    if view["buffer"] != 0 || view.get("byteStride").is_some() || view.get("extensions").is_some() {
        return None;
    }
    let start = offset(view.get("byteOffset"))?;
    let end = start.checked_add(integer(&view["byteLength"])?)?;
    let data = buffer.get(start..end)?;
    let count = integer(&accessor["count"])?;
    let start = offset(accessor.get("byteOffset"))?;
    let end = start.checked_add(count.checked_mul(width)?)?;
    Some((data.get(start..end)?, count))
}

fn decode(bytes: &[u8]) -> Option<Shells> {
    if bytes.get(..4)? != b"glTF"
        || word(bytes.get(4..)?)? != 2
        || word(bytes.get(8..)?)? != bytes.len()
    {
        return None;
    }
    let mut payload = bytes.get(12..)?;
    let document: Value = serde_json::from_slice(chunk(&mut payload, b"JSON")?).ok()?;
    let buffer = chunk(&mut payload, b"BIN\0")?;
    if !payload.is_empty()
        || document["asset"]["version"] != "2.0"
        || document.get("extensionsRequired").is_some()
    {
        return None;
    }
    let [buffer_spec] = document["buffers"].as_array()?.as_slice() else {
        return None;
    };
    if buffer_spec.get("uri").is_some() || integer(&buffer_spec["byteLength"])? != buffer.len() {
        return None;
    }
    let origin = xyz(&document["extras"]["source_origin_xyz"])?;
    let scene = document["scenes"].get(integer(&document["scene"])?)?;
    let roots = scene["nodes"].as_array()?;
    let nodes = document["nodes"].as_array()?;
    let meshes = document["meshes"].as_array()?;
    if roots.is_empty()
        || roots.len() > super::MAX_SOLIDS
        || roots.len() != nodes.len()
        || nodes.len() != meshes.len()
    {
        return None;
    }

    let mut shells = Shells::new();
    let mut triangle_count = 0;
    for root in roots {
        let node = nodes.get(integer(root)?)?;
        let name = node["name"].as_str()?;
        if !valid_name(name)
            || [
                "matrix",
                "translation",
                "rotation",
                "scale",
                "children",
                "skin",
                "weights",
                "extensions",
            ]
            .iter()
            .any(|key| node.get(key).is_some())
        {
            return None;
        }
        let mesh = meshes.get(integer(&node["mesh"])?)?;
        let [primitive] = mesh["primitives"].as_array()?.as_slice() else {
            return None;
        };
        if primitive.get("mode").is_some_and(|mode| mode != 4)
            || primitive.get("targets").is_some()
            || primitive.get("extensions").is_some()
        {
            return None;
        }

        let (positions, vertex_count) = accessor(
            &document,
            buffer,
            &primitive["attributes"]["POSITION"],
            "VEC3",
            FLOAT,
            12,
        )?;
        let (indices, index_count) = accessor(
            &document,
            buffer,
            &primitive["indices"],
            "SCALAR",
            UNSIGNED_INT,
            4,
        )?;
        triangle_count += index_count / 3;
        if index_count % 3 != 0 || triangle_count > MAX_FACES || vertex_count > index_count {
            return None;
        }
        let mut shell = Shell::new(name.to_owned());
        for point in positions.chunks_exact(12) {
            let coordinate =
                |chunk: &[u8]| Some(f64::from(f32::from_le_bytes(chunk.try_into().ok()?)));
            let [x, y, z] = [
                coordinate(&point[..4])?,
                coordinate(&point[4..8])?,
                coordinate(&point[8..])?,
            ];
            shell
                .vertices
                .push([origin[0] + x, origin[1] - z, origin[2] + y]);
        }
        for triangle in indices.chunks_exact(12) {
            shell.triangles.push([
                word(triangle)?,
                word(&triangle[4..])?,
                word(&triangle[8..])?,
            ]);
        }
        if shells.insert(name.to_owned(), shell).is_some() {
            return None;
        }
    }
    Some(shells)
}
