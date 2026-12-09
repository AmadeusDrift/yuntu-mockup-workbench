//! PNG asset decoding and fast PNG encoding (`fdeflate` + `pHYs` DPI chunk).

use std::fs::File;
use std::io::{BufReader, Cursor};
use std::path::Path;

pub struct RgbaBuf {
    pub w: usize,
    pub h: usize,
    pub data: Vec<u8>,
}

pub struct GrayBuf {
    pub w: usize,
    pub h: usize,
    pub data: Vec<u8>,
    pub bbox: Option<[usize; 4]>,
}

pub fn compute_gray_bbox(data: &[u8], w: usize, h: usize) -> Option<[usize; 4]> {
    let mut x0 = w;
    let mut y0 = h;
    let mut x1 = 0usize;
    let mut y1 = 0usize;
    for y in 0..h {
        let row = &data[y * w..(y + 1) * w];
        let mut any = false;
        for x in 0..w {
            if row[x] != 0 {
                if x < x0 { x0 = x; }
                if x + 1 > x1 { x1 = x + 1; }
                any = true;
            }
        }
        if any {
            if y < y0 { y0 = y; }
            if y + 1 > y1 { y1 = y + 1; }
        }
    }
    if x0 >= x1 || y0 >= y1 {
        None
    } else {
        Some([x0, y0, x1, y1])
    }
}

pub const MAX_PNG_DIM: usize = 8192;
pub const MAX_PNG_PIXELS: usize = 32_000_000;

fn decode_png_raw(path: &Path) -> Result<(usize, usize, png::ColorType, Vec<u8>), String> {
    let file = File::open(path).map_err(|e| format!("open {}: {e}", path.display()))?;
    let mut decoder = png::Decoder::new(BufReader::new(file));
    decoder.set_transformations(png::Transformations::EXPAND | png::Transformations::STRIP_16);
    let mut reader = decoder
        .read_info()
        .map_err(|e| format!("png header {}: {e}", path.display()))?;
    let header_w = reader.info().width as usize;
    let header_h = reader.info().height as usize;
    if header_w == 0 || header_h == 0 || header_w > MAX_PNG_DIM || header_h > MAX_PNG_DIM {
        return Err(format!(
            "png dimensions out of bounds ({header_w}x{header_h}): {}",
            path.display()
        ));
    }
    let header_npix = header_w
        .checked_mul(header_h)
        .ok_or_else(|| format!("png dimensions overflow: {}", path.display()))?;
    if header_npix > MAX_PNG_PIXELS {
        return Err(format!(
            "png pixel count exceeds limit ({header_w}x{header_h}): {}",
            path.display()
        ));
    }
    let max_bytes = header_npix
        .checked_mul(4)
        .ok_or_else(|| format!("png byte size overflow: {}", path.display()))?;
    let buf_size = reader
        .output_buffer_size()
        .ok_or_else(|| format!("png buffer size overflow: {}", path.display()))?;
    if buf_size > max_bytes {
        return Err(format!(
            "png buffer size exceeds limit ({buf_size} > {max_bytes}): {}",
            path.display()
        ));
    }
    let mut buf = vec![0u8; buf_size];
    let info = reader
        .next_frame(&mut buf)
        .map_err(|e| format!("png decode {}: {e}", path.display()))?;
    buf.truncate(info.buffer_size());
    Ok((info.width as usize, info.height as usize, info.color_type, buf))
}

pub fn decode_png_rgba(path: &Path) -> Result<RgbaBuf, String> {
    let (w, h, color_type, raw) = decode_png_raw(path)?;
    let npix = w.checked_mul(h).ok_or("png dimensions overflow")?;
    let rgba_bytes = npix.checked_mul(4).ok_or("png rgba byte size overflow")?;
    let data = match color_type {
        png::ColorType::Rgba => {
            if raw.len() < rgba_bytes {
                return Err("truncated RGBA png".to_string());
            }
            raw
        }
        png::ColorType::Rgb => {
            let need = npix.checked_mul(3).ok_or("png rgb byte size overflow")?;
            if raw.len() < need {
                return Err("truncated RGB png".to_string());
            }
            let mut out = Vec::with_capacity(rgba_bytes);
            for p in raw[..need].chunks_exact(3) {
                out.extend_from_slice(&[p[0], p[1], p[2], 255]);
            }
            out
        }
        png::ColorType::GrayscaleAlpha => {
            let need = npix.checked_mul(2).ok_or("png ga byte size overflow")?;
            if raw.len() < need {
                return Err("truncated GrayscaleAlpha png".to_string());
            }
            let mut out = Vec::with_capacity(rgba_bytes);
            for p in raw[..need].chunks_exact(2) {
                out.extend_from_slice(&[p[0], p[0], p[0], p[1]]);
            }
            out
        }
        png::ColorType::Grayscale => {
            if raw.len() < npix {
                return Err("truncated Grayscale png".to_string());
            }
            let mut out = Vec::with_capacity(rgba_bytes);
            for &g in &raw[..npix] {
                out.extend_from_slice(&[g, g, g, 255]);
            }
            out
        }
        other => return Err(format!("unsupported png color type: {other:?}")),
    };
    Ok(RgbaBuf { w, h, data })
}

pub fn decode_png_gray(path: &Path) -> Result<GrayBuf, String> {
    let (w, h, color_type, raw) = decode_png_raw(path)?;
    let npix = w.checked_mul(h).ok_or("png dimensions overflow")?;
    let data = match color_type {
        png::ColorType::Grayscale => {
            if raw.len() < npix {
                return Err("truncated Grayscale png".to_string());
            }
            raw
        }
        png::ColorType::GrayscaleAlpha => {
            let need = npix.checked_mul(2).ok_or("png ga byte size overflow")?;
            if raw.len() < need {
                return Err("truncated GrayscaleAlpha png".to_string());
            }
            let mut out = Vec::with_capacity(npix);
            for p in raw[..need].chunks_exact(2) {
                out.push(p[0]);
            }
            out
        }
        png::ColorType::Rgb => {
            let need = npix.checked_mul(3).ok_or("png rgb byte size overflow")?;
            if raw.len() < need {
                return Err("truncated RGB png".to_string());
            }
            let mut out = Vec::with_capacity(npix);
            for p in raw[..need].chunks_exact(3) {
                let l = ((p[0] as u32 * 19595 + p[1] as u32 * 38470 + p[2] as u32 * 7471 + 32768) >> 16).min(255) as u8;
                out.push(l);
            }
            out
        }
        png::ColorType::Rgba => {
            let need = npix.checked_mul(4).ok_or("png rgba byte size overflow")?;
            if raw.len() < need {
                return Err("truncated RGBA png".to_string());
            }
            let mut out = Vec::with_capacity(npix);
            for p in raw[..need].chunks_exact(4) {
                let l = ((p[0] as u32 * 19595 + p[1] as u32 * 38470 + p[2] as u32 * 7471 + 32768) >> 16).min(255) as u8;
                out.push(l);
            }
            out
        }
        other => return Err(format!("unsupported mask png color type: {other:?}")),
    };
    let bbox = compute_gray_bbox(&data, w, h);
    Ok(GrayBuf { w, h, data, bbox })
}

/// Fast PNG encoding using `fdeflate` (`Compression::Fastest`) + `Filter::Sub` + `pHYs` DPI chunk.
pub fn encode_png_fast(
    pixels: &[u8],
    width: u32,
    height: u32,
    channels: u32,
    dpi: u32,
) -> Result<Vec<u8>, String> {
    if width == 0 || height == 0 {
        return Err("invalid zero PNG dimensions".to_string());
    }
    let color_type = match channels {
        3 => png::ColorType::Rgb,
        4 => png::ColorType::Rgba,
        _ => return Err(format!("unsupported PNG channel count: {channels}")),
    };
    let expected = (width as usize)
        .checked_mul(height as usize)
        .and_then(|n| n.checked_mul(channels as usize))
        .ok_or("PNG buffer size overflow")?;
    if pixels.len() < expected {
        return Err("PNG input buffer smaller than width*height*channels".to_string());
    }

    let mut out = Vec::with_capacity(expected / 2 + 1024);
    {
        let mut encoder = png::Encoder::new(Cursor::new(&mut out), width, height);
        encoder.set_color(color_type);
        encoder.set_depth(png::BitDepth::Eight);
        encoder.set_compression(png::Compression::Fastest);
        encoder.set_filter(png::Filter::Sub);
        if dpi > 0 {
            let ppu = ((dpi as f64) / 0.0254 + 0.5).floor() as u32;
            encoder.set_pixel_dims(Some(png::PixelDimensions {
                xppu: ppu,
                yppu: ppu,
                unit: png::Unit::Meter,
            }));
        }
        let mut writer = encoder.write_header().map_err(|e| format!("png header: {e}"))?;
        writer
            .write_image_data(&pixels[..expected])
            .map_err(|e| format!("png write: {e}"))?;
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_encode_png_fast_roundtrip_and_phys_dpi() {
        let mut rgba = vec![0u8; 16 * 12 * 4];
        for i in 0..(16 * 12) {
            rgba[i * 4] = (i % 256) as u8;
            rgba[i * 4 + 1] = ((i * 3) % 256) as u8;
            rgba[i * 4 + 2] = ((i * 7) % 256) as u8;
            rgba[i * 4 + 3] = 200;
        }
        let encoded = encode_png_fast(&rgba, 16, 12, 4, 300).unwrap();
        let decoder = png::Decoder::new(Cursor::new(&encoded));
        let mut reader = decoder.read_info().unwrap();
        let dims = reader.info().pixel_dims.expect("pHYs missing");
        assert_eq!(dims.xppu, 11811);
        assert_eq!(dims.yppu, 11811);
        assert_eq!(dims.unit, png::Unit::Meter);
        let mut decoded = vec![0u8; reader.output_buffer_size().unwrap()];
        let info = reader.next_frame(&mut decoded).unwrap();
        assert_eq!(&decoded[..info.buffer_size()], &rgba[..]);
    }
}
