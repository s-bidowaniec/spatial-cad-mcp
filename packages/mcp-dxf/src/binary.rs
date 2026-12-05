//! Decode Autodesk binary DXF group pairs into the representation used by the ASCII parser.

use cad_envelope::ToolError;
use std::io::{Cursor, Read};

const SENTINEL: &[u8] = b"AutoCAD Binary DXF\r\n\x1a\0";

fn read<const N: usize>(input: &mut Cursor<&[u8]>) -> Result<[u8; N], ToolError> {
    let mut bytes = [0; N];
    input.read_exact(&mut bytes).map_err(|_| truncated())?;
    Ok(bytes)
}

fn truncated() -> ToolError {
    ToolError::new("cannot_open_dxf", "Binary DXF is truncated or missing EOF.")
}

pub(crate) fn decode(raw: &[u8]) -> Result<Vec<u8>, ToolError> {
    let data = raw.strip_prefix(SENTINEL).ok_or_else(truncated)?;
    // The initial group can be 0 or a leading comment (999).
    // R13 and later store either code as two bytes, without an escape byte.
    let wide_codes = data.starts_with(&[0, 0]) || data.starts_with(&999u16.to_le_bytes());
    let mut input = Cursor::new(data);
    let mut ascii = Vec::new();
    loop {
        let [first] = read(&mut input)?;
        let code = if wide_codes {
            u16::from_le_bytes([first, read::<1>(&mut input)?[0]])
        } else if first == 255 {
            u16::from_le_bytes(read(&mut input)?)
        } else {
            u16::from(first)
        };
        let value = match code {
            10..=59 | 110..=149 | 210..=239 | 460..=469 | 1010..=1059 => {
                f64::from_le_bytes(read(&mut input)?).to_string()
            }
            60..=79 | 170..=179 | 270..=289 | 370..=389 | 400..=409 | 1060..=1070 => {
                i16::from_le_bytes(read(&mut input)?).to_string()
            }
            90..=99 | 420..=429 | 440..=459 | 1071 => {
                i32::from_le_bytes(read(&mut input)?).to_string()
            }
            160..=169 => i64::from_le_bytes(read(&mut input)?).to_string(),
            290..=299 => read::<1>(&mut input)?[0].to_string(),
            310..=319 | 1004 => {
                let count = usize::from(read::<1>(&mut input)?[0]);
                let mut chunk = vec![0; count];
                input.read_exact(&mut chunk).map_err(|_| truncated())?;
                chunk.iter().map(|byte| format!("{byte:02X}")).collect()
            }
            0..=9
            | 100..=102
            | 105
            | 300..=309
            | 320..=369
            | 390..=399
            | 410..=419
            | 430..=439
            | 470..=481
            | 999..=1009 => {
                let start = input.position() as usize;
                let length = data[start..]
                    .iter()
                    .position(|&b| b == 0)
                    .ok_or_else(truncated)?;
                input.set_position((start + length + 1) as u64);
                // Keep literal line breaks inside a text group from becoming new group pairs.
                String::from_utf8_lossy(&data[start..start + length])
                    .replace("\r\n", "\\P")
                    .replace(['\r', '\n'], "\\P")
            }
            _ => {
                return Err(ToolError::new(
                    "cannot_open_dxf",
                    format!("Unknown binary DXF group code {code}."),
                ));
            }
        };
        ascii.extend_from_slice(format!("{code}\n{value}\n").as_bytes());
        if code == 0 && value == "EOF" {
            return Ok(ascii);
        }
    }
}
