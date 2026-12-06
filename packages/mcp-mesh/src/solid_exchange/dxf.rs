use super::shell::{Shells, TriangleSoup};
use super::unreadable;
use cad_envelope::ToolError;

type Pair<'a> = (u16, &'a str);

fn malformed() -> ToolError {
    unreadable("Expected an ASCII DXF with named, triangular 3DFACE entities.")
}

fn pair<'a>(lines: &mut impl Iterator<Item = &'a str>) -> Result<Option<Pair<'a>>, ToolError> {
    let Some(code) = lines.next() else {
        return Ok(None);
    };
    let code = code.trim().parse().map_err(|_| malformed())?;
    let value = lines.next().ok_or_else(malformed)?.trim();
    Ok(Some((code, value)))
}

pub(super) fn read(bytes: &[u8]) -> Result<Shells, ToolError> {
    let text = std::str::from_utf8(bytes).map_err(|_| malformed())?;
    let mut lines = text.lines();
    let mut group = pair(&mut lines)?;
    let mut section = None;
    let mut saw_entities = false;
    let mut soup = TriangleSoup::default();
    while let Some(record) = group {
        match record {
            (0, "SECTION") if section.is_none() => {
                let Some((2, name)) = pair(&mut lines)? else {
                    return Err(malformed());
                };
                if name == "ENTITIES" && std::mem::replace(&mut saw_entities, true) {
                    return Err(malformed());
                }
                section = Some(name);
            }
            (0, "ENDSEC") if section.is_some() => section = None,
            (0, "EOF") if section.is_none() && saw_entities => {
                if lines.all(|line| line.trim().is_empty()) {
                    return soup.finish();
                }
                return Err(malformed());
            }
            (0, "3DFACE") if section == Some("ENTITIES") => {
                let mut name = None;
                let mut coords = [[None; 3]; 4];
                group = pair(&mut lines)?;
                while let Some((code, value)) = group {
                    if code == 0 {
                        break;
                    }
                    match code {
                        8 if name.is_none() => name = Some(value),
                        8 => return Err(malformed()),
                        10..=13 | 20..=23 | 30..=33 => {
                            let vertex = usize::from(code % 10);
                            let axis = usize::from(code / 10 - 1);
                            let coordinate: f64 = value.parse().map_err(|_| malformed())?;
                            if !coordinate.is_finite()
                                || coords[vertex][axis].replace(coordinate).is_some()
                            {
                                return Err(malformed());
                            }
                        }
                        _ => {}
                    }
                    group = pair(&mut lines)?;
                }
                let [a, b, c, d] = coords.map(|vertex| match vertex {
                    [Some(x), Some(y), Some(z)] => Some([x, y, z]),
                    _ => None,
                });
                let (Some(a), Some(b), Some(c), Some(d)) = (a, b, c, d) else {
                    return Err(malformed());
                };
                if c != d {
                    return Err(malformed());
                }
                soup.add(name.ok_or_else(malformed)?, [a, b, c])?;
                continue;
            }
            _ if section.is_none() || section == Some("ENTITIES") => return Err(malformed()),
            _ => {}
        }
        group = pair(&mut lines)?;
    }
    Err(malformed())
}
