//! Per-product reusable Rust `ArtworkSession`:
//! - Direct standard sRGB PNG decode in Rust (`fdeflate` SIMD, zero Pillow decode / zero `tobytes()`),
//!   with automatic `FallbackPython` signaling for non-PNG, ICC-embedded (`iCCP`), or EXIF (`eXIf`) files.
//! - Single-pass `AlphaStats` & `prepare_cover_artwork` caching.
//! - Cross-scene fitted slot image & placed-artwork caching keyed identically to Python's `prepared` cache,
//!   eliminating 7x redundant 5000x5000 scans and Lanczos resamples across multi-scene templates.

use crate::codec::RgbaBuf;
use crate::fit::{
    adjust_brightness_in_place, analyze_alpha, fit_image_with_cache, placed_artwork_sample,
    prepare_cover_artwork, trim_alpha_rgba, AlphaStats, PlacedSample,
};
use crate::transform::transform_affine_rgba;
use std::collections::HashMap;
use std::fs::File;
use std::io::{BufReader, Read, Seek, SeekFrom};
use std::path::Path;
use std::sync::{Arc, Mutex};

pub const MAX_ARTWORK_DIM: usize = 16_384;
pub const MAX_ARTWORK_PIXELS: usize = 150_000_000;

pub enum LoadArtworkError {
    FallbackPython(String),
    Fatal(String),
}

#[derive(Hash, Eq, PartialEq, Clone, Debug)]
struct FitCacheKey {
    tw: usize,
    th: usize,
    mode: String,
    preserve_alpha: bool,
    fit_policy: u8,
    orientation: String,
    rotation_bits: u64,
}

#[derive(Hash, Eq, PartialEq, Clone, Debug)]
struct PlacedCacheKey {
    stage_w: usize,
    stage_h: usize,
    ref_w: usize,
    ref_h: usize,
    mode: String,
    fit_policy: u8,
    orientation: String,
    rotation_bits: u64,
    scale_bits: u64,
    ox_bits: u64,
    oy_bits: u64,
}

#[derive(Hash, Eq, PartialEq, Clone, Debug)]
struct PlacedStageKey {
    placed: PlacedCacheKey,
    white_bg: bool,
}

struct ArtworkCache {
    alpha_stats: Option<Option<AlphaStats>>,
    cover_source: Option<Arc<RgbaBuf>>,
    fitted: HashMap<FitCacheKey, Arc<RgbaBuf>>,
    placed: HashMap<PlacedCacheKey, Arc<PlacedSample>>,
    placed_stage: HashMap<PlacedStageKey, Arc<RgbaBuf>>,
}

impl ArtworkCache {
    fn new() -> Self {
        Self {
            alpha_stats: None,
            cover_source: None,
            fitted: HashMap::new(),
            placed: HashMap::new(),
            placed_stage: HashMap::new(),
        }
    }
}

pub struct ArtworkSession {
    source: RgbaBuf,
    cache: Mutex<ArtworkCache>,
}

/// Exact port of `engine.load_image` border-antialiasing alpha cleanup:
/// `if not preserve_alpha and min(w,h)>2 and 224<=min_a<255 and inner_min_a==255: alpha = 255`.
fn strip_border_antialias_alpha(rgba: &mut [u8], w: usize, h: usize) {
    if w <= 2 || h <= 2 {
        return;
    }
    let mut min_a = 255u8;
    let mut inner_min_a = 255u8;
    for y in 0..h {
        let row = &rgba[y * w * 4..(y + 1) * w * 4];
        let is_border_y = y == 0 || y == h - 1;
        for (x, px) in row.chunks_exact(4).enumerate() {
            let a = px[3];
            if a < min_a {
                min_a = a;
                if min_a < 224 {
                    return;
                }
            }
            if !is_border_y && x > 0 && x + 1 < w && a < inner_min_a {
                inner_min_a = a;
                if inner_min_a < 255 {
                    return;
                }
            }
        }
    }
    if (224..255).contains(&min_a) && inner_min_a == 255 {
        for px in rgba.chunks_exact_mut(4) {
            px[3] = 255;
        }
    }
}

/// Fast PNG header + chunk pre-scan (seeks over IDAT without decompressing).
/// Rejects non-PNG files or PNGs containing `iCCP` (ICC profile) or `eXIf` (EXIF orientation)
/// so Pillow handles color-managed or EXIF-rotated assets identically.
fn scan_png_chunks_safe(file: &mut File) -> Result<(), LoadArtworkError> {
    let mut sig = [0u8; 8];
    file.read_exact(&mut sig)
        .map_err(|e| LoadArtworkError::FallbackPython(format!("read png sig: {e}")))?;
    if &sig != b"\x89PNG\r\n\x1a\n" {
        return Err(LoadArtworkError::FallbackPython("not a PNG file".to_string()));
    }
    let mut hdr = [0u8; 8];
    let mut saw_ihdr = false;
    loop {
        if file.read_exact(&mut hdr).is_err() {
            return Err(LoadArtworkError::FallbackPython("truncated PNG chunk stream".to_string()));
        }
        let len = u32::from_be_bytes([hdr[0], hdr[1], hdr[2], hdr[3]]) as i64;
        let ctype = &hdr[4..8];
        if ctype == b"IHDR" {
            saw_ihdr = true;
        } else if ctype == b"iCCP" || ctype == b"eXIf" {
            return Err(LoadArtworkError::FallbackPython(format!(
                "PNG contains {} chunk requiring Pillow",
                std::str::from_utf8(ctype).unwrap_or("meta")
            )));
        } else if ctype == b"IEND" {
            break;
        }
        // Skip chunk payload + 4-byte CRC
        file.seek(SeekFrom::Current(len + 4))
            .map_err(|e| LoadArtworkError::FallbackPython(format!("seek png chunk: {e}")))?;
    }
    if !saw_ihdr {
        return Err(LoadArtworkError::FallbackPython("PNG missing IHDR".to_string()));
    }
    file.seek(SeekFrom::Start(0))
        .map_err(|e| LoadArtworkError::FallbackPython(format!("rewind png: {e}")))?;
    Ok(())
}

fn decode_artwork_png_rgba(path: &Path) -> Result<RgbaBuf, LoadArtworkError> {
    let mut file = File::open(path)
        .map_err(|e| LoadArtworkError::FallbackPython(format!("open {}: {e}", path.display())))?;
    scan_png_chunks_safe(&mut file)?;

    let mut decoder = png::Decoder::new(BufReader::new(file));
    decoder.set_transformations(png::Transformations::EXPAND | png::Transformations::STRIP_16);
    let mut reader = decoder
        .read_info()
        .map_err(|e| LoadArtworkError::FallbackPython(format!("png header: {e}")))?;
    if reader.info().icc_profile.is_some() {
        return Err(LoadArtworkError::FallbackPython("PNG has ICC profile".to_string()));
    }
    let w = reader.info().width as usize;
    let h = reader.info().height as usize;
    if w == 0 || h == 0 || w > MAX_ARTWORK_DIM || h > MAX_ARTWORK_DIM {
        return Err(LoadArtworkError::FallbackPython(format!(
            "artwork PNG dimensions out of direct range: {w}x{h}"
        )));
    }
    let npix = w
        .checked_mul(h)
        .ok_or_else(|| LoadArtworkError::FallbackPython("artwork dimensions overflow".to_string()))?;
    if npix > MAX_ARTWORK_PIXELS {
        return Err(LoadArtworkError::FallbackPython(format!(
            "artwork pixel count exceeds direct limit: {w}x{h}"
        )));
    }
    let rgba_bytes = npix
        .checked_mul(4)
        .ok_or_else(|| LoadArtworkError::FallbackPython("artwork byte overflow".to_string()))?;
    let buf_size = reader
        .output_buffer_size()
        .ok_or_else(|| LoadArtworkError::FallbackPython("png buffer size overflow".to_string()))?;
    if buf_size > rgba_bytes {
        return Err(LoadArtworkError::FallbackPython("png buffer exceeds RGBA limit".to_string()));
    }
    let mut raw = vec![0u8; buf_size];
    let info = reader
        .next_frame(&mut raw)
        .map_err(|e| LoadArtworkError::FallbackPython(format!("png decode: {e}")))?;
    raw.truncate(info.buffer_size());

    let data = match info.color_type {
        png::ColorType::Rgba => {
            if raw.len() < rgba_bytes {
                return Err(LoadArtworkError::FallbackPython("truncated RGBA png".to_string()));
            }
            raw
        }
        png::ColorType::Rgb => {
            let need = npix
                .checked_mul(3)
                .ok_or_else(|| LoadArtworkError::FallbackPython("rgb byte overflow".to_string()))?;
            if raw.len() < need {
                return Err(LoadArtworkError::FallbackPython("truncated RGB png".to_string()));
            }
            let mut out = Vec::with_capacity(rgba_bytes);
            for p in raw[..need].chunks_exact(3) {
                out.extend_from_slice(&[p[0], p[1], p[2], 255]);
            }
            out
        }
        png::ColorType::GrayscaleAlpha => {
            let need = npix
                .checked_mul(2)
                .ok_or_else(|| LoadArtworkError::FallbackPython("ga byte overflow".to_string()))?;
            if raw.len() < need {
                return Err(LoadArtworkError::FallbackPython("truncated GA png".to_string()));
            }
            let mut out = Vec::with_capacity(rgba_bytes);
            for p in raw[..need].chunks_exact(2) {
                out.extend_from_slice(&[p[0], p[0], p[0], p[1]]);
            }
            out
        }
        png::ColorType::Grayscale => {
            if raw.len() < npix {
                return Err(LoadArtworkError::FallbackPython("truncated Gray png".to_string()));
            }
            let mut out = Vec::with_capacity(rgba_bytes);
            for &g in &raw[..npix] {
                out.extend_from_slice(&[g, g, g, 255]);
            }
            out
        }
        other => {
            return Err(LoadArtworkError::FallbackPython(format!(
                "unsupported png color type: {other:?}"
            )));
        }
    };
    Ok(RgbaBuf { w, h, data })
}

impl ArtworkSession {
    pub fn from_rgba(
        rgba: &[u8],
        w: usize,
        h: usize,
        trim: bool,
        brightness: i32,
    ) -> Result<Self, String> {
        if w == 0 || h == 0 || w > MAX_ARTWORK_DIM || h > MAX_ARTWORK_DIM {
            return Err(format!("invalid artwork dimensions: {w}x{h}"));
        }
        let npix = w.checked_mul(h).ok_or("artwork dimensions overflow")?;
        if npix > MAX_ARTWORK_PIXELS {
            return Err(format!("artwork pixel count exceeds limit: {w}x{h}"));
        }
        let need = npix.checked_mul(4).ok_or("artwork byte size overflow")?;
        if rgba.len() < need {
            return Err("artwork RGBA buffer truncated".to_string());
        }
        if !(-30..=30).contains(&brightness) {
            return Err("invalid brightness parameter".to_string());
        }
        let mut buf = RgbaBuf { w, h, data: rgba[..need].to_vec() };
        if trim {
            buf = trim_alpha_rgba(&buf);
        }
        if brightness != 0 {
            adjust_brightness_in_place(&mut buf.data, brightness);
        }
        Ok(Self {
            source: buf,
            cache: Mutex::new(ArtworkCache::new()),
        })
    }

    pub fn from_file(
        path: &Path,
        preserve_alpha: bool,
        trim: bool,
        brightness: i32,
    ) -> Result<Self, LoadArtworkError> {
        if !(-30..=30).contains(&brightness) {
            return Err(LoadArtworkError::Fatal("invalid brightness parameter".to_string()));
        }
        let mut buf = decode_artwork_png_rgba(path)?;
        if !preserve_alpha {
            strip_border_antialias_alpha(&mut buf.data, buf.w, buf.h);
        }
        if trim {
            buf = trim_alpha_rgba(&buf);
        }
        if brightness != 0 {
            adjust_brightness_in_place(&mut buf.data, brightness);
        }
        Ok(Self {
            source: buf,
            cache: Mutex::new(ArtworkCache::new()),
        })
    }

    fn get_alpha_stats(&self) -> Option<AlphaStats> {
        {
            let guard = self.cache.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(stats) = guard.alpha_stats {
                return stats;
            }
        }
        let computed = analyze_alpha(&self.source.data, self.source.w, self.source.h);
        let mut guard = self.cache.lock().unwrap_or_else(|e| e.into_inner());
        guard.alpha_stats = Some(computed);
        computed
    }

    fn get_cover_source(&self) -> Result<Arc<RgbaBuf>, String> {
        {
            let guard = self.cache.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(ref cov) = guard.cover_source {
                return Ok(Arc::clone(cov));
            }
        }
        let cov = Arc::new(prepare_cover_artwork(&self.source.data, self.source.w, self.source.h)?);
        let mut guard = self.cache.lock().unwrap_or_else(|e| e.into_inner());
        guard.cover_source = Some(Arc::clone(&cov));
        Ok(cov)
    }

    pub fn get_fitted(
        &self,
        tw: usize,
        th: usize,
        mode: &str,
        preserve_alpha: bool,
        fit_policy: u8,
        orientation: &str,
        rotation: f64,
    ) -> Result<Arc<RgbaBuf>, String> {
        let key = FitCacheKey {
            tw,
            th,
            mode: mode.to_string(),
            preserve_alpha,
            fit_policy,
            orientation: orientation.to_string(),
            rotation_bits: if rotation == 0.0 { 0.0f64.to_bits() } else { rotation.to_bits() },
        };
        {
            let guard = self.cache.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(hit) = guard.fitted.get(&key) {
                return Ok(Arc::clone(hit));
            }
        }

        let cover_arc = if mode == "cover_bleed" {
            Some(self.get_cover_source()?)
        } else {
            None
        };
        let stats_opt = if mode == "auto" || orientation == "auto" {
            Some(self.get_alpha_stats())
        } else {
            None
        };
        let fitted = Arc::new(fit_image_with_cache(
            &self.source.data,
            self.source.w,
            self.source.h,
            tw,
            th,
            mode,
            preserve_alpha,
            fit_policy,
            orientation,
            rotation,
            stats_opt,
            cover_arc.as_deref(),
        )?);
        let mut guard = self.cache.lock().unwrap_or_else(|e| e.into_inner());
        guard.fitted.insert(key, Arc::clone(&fitted));
        Ok(fitted)
    }

    pub fn get_placed_sample(
        &self,
        stage: (usize, usize),
        orig_stage: (usize, usize),
        mode: &str,
        placement: (f64, f64, f64),
        fit_policy: u8,
        orientation: &str,
        rotation: f64,
    ) -> Result<Arc<PlacedSample>, String> {
        let key = PlacedCacheKey {
            stage_w: stage.0,
            stage_h: stage.1,
            ref_w: orig_stage.0,
            ref_h: orig_stage.1,
            mode: mode.to_string(),
            fit_policy,
            orientation: orientation.to_string(),
            rotation_bits: if rotation == 0.0 { 0.0f64.to_bits() } else { rotation.to_bits() },
            scale_bits: placement.0.to_bits(),
            ox_bits: if placement.1 == 0.0 { 0.0f64.to_bits() } else { placement.1.to_bits() },
            oy_bits: if placement.2 == 0.0 { 0.0f64.to_bits() } else { placement.2.to_bits() },
        };
        {
            let guard = self.cache.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(hit) = guard.placed.get(&key) {
                return Ok(Arc::clone(hit));
            }
        }
        let sample = Arc::new(placed_artwork_sample(
            &self.source.data,
            self.source.w,
            self.source.h,
            stage,
            mode,
            placement,
            fit_policy,
            orientation,
            rotation,
            orig_stage,
        )?);
        let mut guard = self.cache.lock().unwrap_or_else(|e| e.into_inner());
        guard.placed.insert(key, Arc::clone(&sample));
        Ok(sample)
    }

    pub fn get_placed_stage(
        &self,
        stage: (usize, usize),
        orig_stage: (usize, usize),
        mode: &str,
        placement: (f64, f64, f64),
        fit_policy: u8,
        orientation: &str,
        rotation: f64,
        white_bg: bool,
        sample: &PlacedSample,
    ) -> Arc<RgbaBuf> {
        let placed_key = PlacedCacheKey {
            stage_w: stage.0,
            stage_h: stage.1,
            ref_w: orig_stage.0,
            ref_h: orig_stage.1,
            mode: mode.to_string(),
            fit_policy,
            orientation: orientation.to_string(),
            rotation_bits: if rotation == 0.0 { 0.0f64.to_bits() } else { rotation.to_bits() },
            scale_bits: placement.0.to_bits(),
            ox_bits: if placement.1 == 0.0 { 0.0f64.to_bits() } else { placement.1.to_bits() },
            oy_bits: if placement.2 == 0.0 { 0.0f64.to_bits() } else { placement.2.to_bits() },
        };
        let key = PlacedStageKey { placed: placed_key, white_bg };
        {
            let guard = self.cache.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(hit) = guard.placed_stage.get(&key) {
                return Arc::clone(hit);
            }
        }
        let fill = if white_bg { [255, 255, 255, 255] } else { [0, 0, 0, 0] };
        let fitted_data = transform_affine_rgba(
            &sample.image.data,
            sample.image.w,
            sample.image.h,
            stage.0,
            stage.1,
            sample.matrix,
            fill,
        );
        let buf = Arc::new(RgbaBuf { w: stage.0, h: stage.1, data: fitted_data });
        let mut guard = self.cache.lock().unwrap_or_else(|e| e.into_inner());
        guard.placed_stage.insert(key, Arc::clone(&buf));
        buf
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::codec::encode_png_fast;
    use std::fs;

    #[test]
    fn test_artwork_session_caches_fitted_across_calls() {
        let mut rgba = vec![0u8; 64 * 64 * 4];
        for y in 8..56 {
            for x in 8..56 {
                let o = (y * 64 + x) * 4;
                rgba[o..o + 4].copy_from_slice(&[200, 100, 50, 255]);
            }
        }
        let session = ArtworkSession::from_rgba(&rgba, 64, 64, false, 0).unwrap();
        let a = session.get_fitted(32, 48, "auto", true, 2, "original", 0.0).unwrap();
        let b = session.get_fitted(32, 48, "auto", true, 2, "original", 0.0).unwrap();
        assert!(Arc::ptr_eq(&a, &b), "second call must return cached Arc without recomputing");
    }

    #[test]
    fn test_load_file_detects_standard_png_and_rejects_iccp() {
        let dir = std::env::temp_dir().join(format!("htc_art_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        let mut rgba = vec![255u8; 16 * 16 * 4];
        rgba[3] = 240; // border-only AA pixel
        let png_bytes = encode_png_fast(&rgba, 16, 16, 4, 72).unwrap();
        let p_ok = dir.join("ok.png");
        fs::write(&p_ok, &png_bytes).unwrap();

        let sess = ArtworkSession::from_file(&p_ok, false, false, 0).ok().unwrap();
        // preserve_alpha=false strips border-only 240 alpha to 255
        assert_eq!(sess.source.data[3], 255);

        // Inject a dummy iCCP chunk before IEND -> must signal FallbackPython
        let iend_pos = png_bytes.len() - 12;
        let mut with_iccp = png_bytes[..iend_pos].to_vec();
        with_iccp.extend_from_slice(&4u32.to_be_bytes());
        with_iccp.extend_from_slice(b"iCCP");
        with_iccp.extend_from_slice(&[0u8; 4]); // payload
        with_iccp.extend_from_slice(&[0u8; 4]); // crc
        with_iccp.extend_from_slice(&png_bytes[iend_pos..]);
        let p_icc = dir.join("icc.png");
        fs::write(&p_icc, &with_iccp).unwrap();
        assert!(matches!(
            ArtworkSession::from_file(&p_icc, true, false, 0),
            Err(LoadArtworkError::FallbackPython(_))
        ));

        let _ = fs::remove_dir_all(&dir);
    }
}
