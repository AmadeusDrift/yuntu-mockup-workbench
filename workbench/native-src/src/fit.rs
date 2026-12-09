//! Artwork preprocessing (trim, brightness), orientation & arbitrary rotation,
//! all 5 fit modes (auto / contain / cover / cover_bleed / stretch, fit_policy 1 & 2),
//! placement geometry (scale, offset_x, offset_y, overflow), SIMD resizing,
//! canvas target resizing, and Pillow-exact white-matte RGB flattening.

use crate::blend::shift_div255;
use crate::codec::RgbaBuf;
use crate::transform::transform_affine_rgba;
use fast_image_resize::{
    images::{Image as FirImage, ImageRef},
    FilterType, PixelType, ResizeAlg, ResizeOptions, Resizer,
};
use rayon::prelude::*;

#[derive(Debug, Copy, Clone)]
pub enum ResizeFilter {
    Lanczos3,
    CatmullRom,
    Bilinear,
}

pub fn resize_rgba_simd(
    src: &[u8],
    sw: usize,
    sh: usize,
    dw: usize,
    dh: usize,
    filter: ResizeFilter,
    crop_box: Option<[f64; 4]>,
) -> Result<RgbaBuf, String> {
    if sw == 0 || sh == 0 || dw == 0 || dh == 0 {
        return Err("invalid zero resize dimensions".to_string());
    }
    if sw == dw && sh == dh && crop_box.is_none() {
        return Ok(RgbaBuf { w: dw, h: dh, data: src.to_vec() });
    }
    let src_img = ImageRef::new(sw as u32, sh as u32, src, PixelType::U8x4)
        .map_err(|e| format!("fir src error: {e}"))?;
    let mut dst_img = FirImage::new(dw as u32, dh as u32, PixelType::U8x4);
    let alg = match filter {
        ResizeFilter::Lanczos3 => ResizeAlg::Convolution(FilterType::Lanczos3),
        ResizeFilter::CatmullRom => ResizeAlg::Convolution(FilterType::CatmullRom),
        ResizeFilter::Bilinear => ResizeAlg::Convolution(FilterType::Bilinear),
    };
    let mut opts = ResizeOptions::new().resize_alg(alg);
    if let Some([mut left, mut top, mut cw, mut ch]) = crop_box {
        let swf = sw as f64;
        let shf = sh as f64;
        left = left.clamp(0.0, swf);
        top = top.clamp(0.0, shf);
        cw = cw.clamp(1e-6, (swf - left).max(1e-6));
        ch = ch.clamp(1e-6, (shf - top).max(1e-6));
        if left + cw > swf {
            cw = (swf - left).max(1e-6);
        }
        if top + ch > shf {
            ch = (shf - top).max(1e-6);
        }
        opts = opts.crop(left, top, cw, ch);
    }
    let mut resizer = Resizer::new();
    resizer
        .resize(&src_img, &mut dst_img, &opts)
        .map_err(|e| format!("fir resize error: {e}"))?;
    Ok(RgbaBuf { w: dw, h: dh, data: dst_img.into_vec() })
}

/// Single-pass alpha analysis: non-zero bbox, whether any alpha < 255, and count of alpha >= 250.
#[derive(Copy, Clone, Debug)]
pub struct AlphaStats {
    pub x0: usize,
    pub y0: usize,
    pub x1: usize,
    pub y1: usize,
    pub has_alpha: bool,
    pub opaque_cnt: usize,
}

pub fn analyze_alpha(rgba: &[u8], w: usize, h: usize) -> Option<AlphaStats> {
    let mut x0 = w;
    let mut y0 = h;
    let mut x1 = 0usize;
    let mut y1 = 0usize;
    let mut has_alpha = false;
    let mut opaque_cnt = 0usize;
    for y in 0..h {
        let row = &rgba[y * w * 4..(y + 1) * w * 4];
        let mut row_first = w;
        let mut row_last = 0usize;
        for (x, px) in row.chunks_exact(4).enumerate() {
            let a = px[3];
            if a < 255 {
                has_alpha = true;
            }
            if a != 0 {
                if row_first == w {
                    row_first = x;
                }
                row_last = x + 1;
                if a >= 250 {
                    opaque_cnt += 1;
                }
            }
        }
        if row_first < row_last {
            if row_first < x0 { x0 = row_first; }
            if row_last > x1 { x1 = row_last; }
            if y < y0 { y0 = y; }
            y1 = y + 1;
        }
    }
    if x0 >= x1 || y0 >= y1 {
        None
    } else {
        Some(AlphaStats { x0, y0, x1, y1, has_alpha, opaque_cnt })
    }
}

/// Find non-zero alpha bounding box `(x0, y0, x1, y1, has_alpha)` or `None` if fully transparent.
pub fn alpha_bbox(rgba: &[u8], w: usize, h: usize) -> Option<(usize, usize, usize, usize, bool)> {
    analyze_alpha(rgba, w, h).map(|s| (s.x0, s.y0, s.x1, s.y1, s.has_alpha))
}

pub fn crop_rgba(src: &[u8], sw: usize, x0: usize, y0: usize, x1: usize, y1: usize) -> RgbaBuf {
    let cw = x1 - x0;
    let ch = y1 - y0;
    let mut out = vec![0u8; cw * ch * 4];
    for y in 0..ch {
        let s_off = ((y0 + y) * sw + x0) * 4;
        let d_off = y * cw * 4;
        out[d_off..d_off + cw * 4].copy_from_slice(&src[s_off..s_off + cw * 4]);
    }
    RgbaBuf { w: cw, h: ch, data: out }
}

pub fn trim_alpha_rgba(src: &RgbaBuf) -> RgbaBuf {
    if let Some((x0, y0, x1, y1, _)) = alpha_bbox(&src.data, src.w, src.h) {
        if x0 != 0 || y0 != 0 || x1 != src.w || y1 != src.h {
            return crop_rgba(&src.data, src.w, x0, y0, x1, y1);
        }
    }
    RgbaBuf { w: src.w, h: src.h, data: src.data.clone() }
}

/// Exact match with `engine.adjust_artwork_brightness(artwork, amount)`.
pub fn adjust_brightness_in_place(rgba: &mut [u8], amount: i32) {
    if amount == 0 {
        return;
    }
    let white_edge = 249.0f64;
    let mut lut = [0u8; 256];
    for value in 0..256usize {
        let pos = (value.min(249) as f64) / white_edge;
        let adjusted = (value as f64) + (amount as f64) * 4.0 * pos * (1.0 - pos);
        lut[value] = adjusted.round_ties_even().clamp(0.0, 255.0) as u8;
    }
    if crate::use_rayon() && rgba.len() >= 262_144 {
        rgba.par_chunks_exact_mut(4).for_each(|p| {
            p[0] = lut[p[0] as usize];
            p[1] = lut[p[1] as usize];
            p[2] = lut[p[2] as usize];
        });
    } else {
        for p in rgba.chunks_exact_mut(4) {
            p[0] = lut[p[0] as usize];
            p[1] = lut[p[1] as usize];
            p[2] = lut[p[2] as usize];
        }
    }
}

pub struct AutoFitDecision {
    pub mode: &'static str,
    pub has_alpha: bool,
    pub bounds: (usize, usize, usize, usize),
}

pub fn auto_fit_from_stats(stats: AlphaStats, w: usize, h: usize, tw: usize, th: usize, policy: u8) -> AutoFitDecision {
    let (cw, ch) = if stats.has_alpha {
        (stats.x1 - stats.x0, stats.y1 - stats.y0)
    } else {
        (w, h)
    };
    let ratio = (cw as f64 / ch as f64) / (tw as f64 / th as f64);
    let retained = ratio.min(1.0 / ratio);
    let mode = if policy == 1 {
        if stats.has_alpha || retained < 0.92 { "contain" } else { "cover" }
    } else if !stats.has_alpha {
        "cover"
    } else {
        let rectangular = (stats.opaque_cnt as f64) / ((cw * ch) as f64) >= 0.98;
        if rectangular { "cover" } else { "contain" }
    };
    AutoFitDecision {
        mode,
        has_alpha: stats.has_alpha,
        bounds: (stats.x0, stats.y0, stats.x1, stats.y1),
    }
}

pub fn auto_fit_info(rgba: &[u8], w: usize, h: usize, tw: usize, th: usize, policy: u8) -> Result<AutoFitDecision, String> {
    let Some(stats) = analyze_alpha(rgba, w, h) else {
        return Err("印花图片完全透明，没有可放置的内容".to_string());
    };
    Ok(auto_fit_from_stats(stats, w, h, tw, th, policy))
}

/// V7 semantics: trim transparent margins and near-neutral white outer padding.
pub fn prepare_cover_artwork(rgba: &[u8], w: usize, h: usize) -> Result<RgbaBuf, String> {
    let Some((x0, y0, x1, y1, _)) = alpha_bbox(rgba, w, h) else {
        return Err("印花图片完全透明，没有可放置的内容".to_string());
    };
    let mut cur = if x0 != 0 || y0 != 0 || x1 != w || y1 != h {
        crop_rgba(rgba, w, x0, y0, x1, y1)
    } else {
        RgbaBuf { w, h, data: rgba.to_vec() }
    };
    if cur.w == 0 || cur.h == 0 {
        return Ok(cur);
    }
    let c0 = [cur.data[0], cur.data[1], cur.data[2], cur.data[3]];
    let cmin = c0[0].min(c0[1]).min(c0[2]);
    let cmax = c0[0].max(c0[1]).max(c0[2]);
    if c0[3] < 250 || cmin < 250 || (cmax - cmin) > 2 {
        return Ok(cur);
    }
    let mut left = cur.w;
    let mut top = cur.h;
    let mut right = 0usize;
    let mut bottom = 0usize;
    for y in 0..cur.h {
        let row = &cur.data[y * cur.w * 4..(y + 1) * cur.w * 4];
        let mut row_any = false;
        for x in 0..cur.w {
            let o = x * 4;
            let r = row[o];
            let g = row[o + 1];
            let b = row[o + 2];
            let a = row[o + 3];
            let lo = r.min(g).min(b);
            let hi = r.max(g).max(b);
            if lo < 250 || (hi - lo) > 2 || a < 250 {
                if x < left { left = x; }
                if x + 1 > right { right = x + 1; }
                row_any = true;
            }
        }
        if row_any {
            if y < top { top = y; }
            if y + 1 > bottom { bottom = y + 1; }
        }
    }
    if right > left && bottom > top && (left != 0 || top != 0 || right != cur.w || bottom != cur.h) {
        cur = crop_rgba(&cur.data, cur.w, left, top, right, bottom);
    }
    Ok(cur)
}

pub fn artwork_content_size(rgba: &[u8], w: usize, h: usize) -> Result<(usize, usize), String> {
    let Some((x0, y0, x1, y1, _)) = alpha_bbox(rgba, w, h) else {
        return Err("印花图片完全透明，没有可放置的内容".to_string());
    };
    Ok((x1 - x0, y1 - y0))
}

pub fn rotation_for_size(source: (usize, usize), target: (usize, usize), orientation: &str) -> Result<f64, String> {
    match orientation {
        "original" => Ok(0.0),
        "cw90" => Ok(90.0),
        "ccw90" => Ok(270.0),
        "rotate180" => Ok(180.0),
        "auto" => {
            let sr = source.0 as f64 / source.1 as f64;
            let tr = target.0 as f64 / target.1 as f64;
            let opposite = (sr > 1.1 && tr < 1.0 / 1.1) || (sr < 1.0 / 1.1 && tr > 1.1);
            Ok(if opposite { 90.0 } else { 0.0 })
        }
        _ => Err("印花方向设置无效".to_string()),
    }
}

pub fn combined_rotation(base: f64, rotation: f64) -> Result<f64, String> {
    if !rotation.is_finite() || !(-180.0..=180.0).contains(&rotation) {
        return Err("印花角度请填写 -180～180 度的数字".to_string());
    }
    Ok((base + rotation).rem_euclid(360.0))
}

fn exact_quarter_angle(angle: f64) -> Option<u32> {
    for q in [0u32, 90, 180, 270] {
        if (angle - q as f64).abs() < 1e-9 || (q == 0 && (angle - 360.0).abs() < 1e-9) {
            return Some(q);
        }
    }
    None
}

pub fn rotate_quarter(src: &[u8], w: usize, h: usize, angle: u32) -> RgbaBuf {
    match angle {
        0 => RgbaBuf { w, h, data: src.to_vec() },
        90 => {
            // Clockwise 90° (matches Pillow Image.Transpose.ROTATE_270)
            let nw = h;
            let nh = w;
            let mut out = vec![0u8; nw * nh * 4];
            for y in 0..h {
                let dst_x = h - 1 - y;
                for x in 0..w {
                    let s = (y * w + x) * 4;
                    let d = (x * nw + dst_x) * 4;
                    out[d..d + 4].copy_from_slice(&src[s..s + 4]);
                }
            }
            RgbaBuf { w: nw, h: nh, data: out }
        }
        180 => {
            let mut out = vec![0u8; w * h * 4];
            for y in 0..h {
                let dst_y = h - 1 - y;
                for x in 0..w {
                    let s = (y * w + x) * 4;
                    let d = (dst_y * w + (w - 1 - x)) * 4;
                    out[d..d + 4].copy_from_slice(&src[s..s + 4]);
                }
            }
            RgbaBuf { w, h, data: out }
        }
        270 => {
            // Counter-clockwise 90° (matches Pillow Image.Transpose.ROTATE_90)
            let nw = h;
            let nh = w;
            let mut out = vec![0u8; nw * nh * 4];
            for y in 0..h {
                for x in 0..w {
                    let dst_y = w - 1 - x;
                    let s = (y * w + x) * 4;
                    let d = (dst_y * nw + y) * 4;
                    out[d..d + 4].copy_from_slice(&src[s..s + 4]);
                }
            }
            RgbaBuf { w: nw, h: nh, data: out }
        }
        _ => RgbaBuf { w, h, data: src.to_vec() },
    }
}

pub fn cover_with_bleed(src: &[u8], sw: usize, sh: usize, tw: usize, th: usize) -> Result<RgbaBuf, String> {
    let scale = (tw as f64 / sw as f64).max(th as f64 / sh as f64) * 1.01;
    let width = tw.max((sw as f64 * scale).ceil() as usize);
    let height = th.max((sh as f64 * scale).ceil() as usize);
    let left = (width - tw) / 2;
    let top = (height - th) / 2;
    let crop_left = (left as f64) * (sw as f64) / (width as f64);
    let crop_top = (top as f64) * (sh as f64) / (height as f64);
    let crop_w = (tw as f64) * (sw as f64) / (width as f64);
    let crop_h = (th as f64) * (sh as f64) / (height as f64);
    resize_rgba_simd(src, sw, sh, tw, th, ResizeFilter::CatmullRom, Some([crop_left, crop_top, crop_w, crop_h]))
}

pub fn fit_rotated_artwork(
    src: &[u8],
    sw: usize,
    sh: usize,
    tw: usize,
    th: usize,
    mode: &str,
    angle: f64,
    mut preserve_alpha: bool,
    policy: u8,
) -> Result<RgbaBuf, String> {
    let cropped_holder;
    let (work, w, h, eff_mode) = if mode == "auto" {
        let info = auto_fit_info(src, sw, sh, tw, th, policy)?;
        preserve_alpha = true;
        if info.has_alpha {
            let (x0, y0, x1, y1) = info.bounds;
            cropped_holder = crop_rgba(src, sw, x0, y0, x1, y1);
            (cropped_holder.data.as_slice(), cropped_holder.w, cropped_holder.h, info.mode)
        } else {
            (src, sw, sh, info.mode)
        }
    } else {
        (src, sw, sh, mode)
    };

    let rad = angle.to_radians();
    let c = rad.cos();
    let s = rad.sin();
    let wf = w as f64;
    let hf = h as f64;
    let twf = tw as f64;
    let thf = th as f64;
    let (sx, sy) = match eff_mode {
        "cover" | "cover_bleed" => {
            let mut sc = ((c.abs() * twf + s.abs() * thf) / wf)
                .max((s.abs() * twf + c.abs() * thf) / hf);
            if eff_mode == "cover_bleed" {
                sc *= 1.01;
            }
            (sc, sc)
        }
        "contain" => {
            let sc = (twf / (c.abs() * wf + s.abs() * hf))
                .min(thf / (s.abs() * wf + c.abs() * hf));
            (sc, sc)
        }
        "stretch" => (
            twf / (c.abs() * wf + s.abs() * hf),
            thf / (s.abs() * wf + c.abs() * hf),
        ),
        _ => return Err("适配方式无效".to_string()),
    };
    let a = c / sx;
    let b = s / sy;
    let d = -s / sx;
    let e = c / sy;
    let mut matrix = [
        a,
        b,
        wf / 2.0 - a * twf / 2.0 - b * thf / 2.0,
        d,
        e,
        hf / 2.0 - d * twf / 2.0 - e * thf / 2.0,
    ];
    let reduction_x = (1.0 / a.hypot(b)).min(1.0);
    let reduction_y = (1.0 / d.hypot(e)).min(1.0);
    let reduced_holder;
    let (sample_data, rw, rh) = if reduction_x < 1.0 || reduction_y < 1.0 {
        let new_w = ((wf * reduction_x).ceil() as usize).max(1);
        let new_h = ((hf * reduction_y).ceil() as usize).max(1);
        reduced_holder = resize_rgba_simd(work, w, h, new_w, new_h, ResizeFilter::Lanczos3, None)?;
        let rx = new_w as f64 / wf;
        let ry = new_h as f64 / hf;
        matrix[0] *= rx;
        matrix[1] *= rx;
        matrix[2] *= rx;
        matrix[3] *= ry;
        matrix[4] *= ry;
        matrix[5] *= ry;
        (reduced_holder.data.as_slice(), reduced_holder.w, reduced_holder.h)
    } else {
        (work, w, h)
    };
    let fill = if eff_mode == "contain" && !preserve_alpha {
        [255, 255, 255, 255]
    } else {
        [0, 0, 0, 0]
    };
    let data = transform_affine_rgba(sample_data, rw, rh, tw, th, matrix, fill);
    Ok(RgbaBuf { w: tw, h: th, data })
}

/// Full port of `engine.fit_image` with optional precomputed `AlphaStats` & cover artwork
/// and zero-copy crop directly into `fast_image_resize` for maximum speed on 5000x5000 artworks.
pub fn fit_image_with_cache(
    src: &[u8],
    sw: usize,
    sh: usize,
    tw: usize,
    th: usize,
    mode: &str,
    mut preserve_alpha: bool,
    policy: u8,
    orientation: &str,
    rotation: f64,
    precomputed_stats: Option<Option<AlphaStats>>,
    precomputed_cover: Option<&RgbaBuf>,
) -> Result<RgbaBuf, String> {
    let cover_holder;
    let (base_data, bw, bh, base_stats) = if mode == "cover_bleed" {
        if let Some(cov) = precomputed_cover {
            (cov.data.as_slice(), cov.w, cov.h, None)
        } else {
            cover_holder = prepare_cover_artwork(src, sw, sh)?;
            (cover_holder.data.as_slice(), cover_holder.w, cover_holder.h, None)
        }
    } else {
        (src, sw, sh, precomputed_stats)
    };

    let angle = if orientation != "original" || rotation.abs() > 0.0 {
        let content_sz = if orientation == "auto" {
            match base_stats {
                Some(Some(st)) => (st.x1 - st.x0, st.y1 - st.y0),
                Some(None) => return Err("印花图片完全透明，没有可放置的内容".to_string()),
                None => artwork_content_size(base_data, bw, bh)?,
            }
        } else {
            (bw, bh)
        };
        let base_rot = rotation_for_size(content_sz, (tw, th), orientation)?;
        combined_rotation(base_rot, rotation)?
    } else {
        0.0
    };

    let Some(quarter) = exact_quarter_angle(angle) else {
        return fit_rotated_artwork(base_data, bw, bh, tw, th, mode, angle, preserve_alpha, policy);
    };

    let rot_holder;
    let (work_data, ww, wh, work_stats) = if quarter != 0 {
        rot_holder = rotate_quarter(base_data, bw, bh, quarter);
        (rot_holder.data.as_slice(), rot_holder.w, rot_holder.h, None)
    } else {
        (base_data, bw, bh, base_stats)
    };

    if mode == "cover_bleed" {
        return cover_with_bleed(work_data, ww, wh, tw, th);
    }

    // Use zero-copy sub-rectangle view `(sub_x, sub_y, fw, fh)` inside `work_data (ww x wh)`
    // so we never allocate an extra 100 MB cropped buffer before SIMD resampling.
    let (sub_x, sub_y, fw, fh, eff_mode) = if mode == "auto" {
        let info = match work_stats {
            Some(Some(st)) => auto_fit_from_stats(st, ww, wh, tw, th, policy),
            Some(None) => return Err("印花图片完全透明，没有可放置的内容".to_string()),
            None => auto_fit_info(work_data, ww, wh, tw, th, policy)?,
        };
        preserve_alpha = true;
        if info.has_alpha {
            let (x0, y0, x1, y1) = info.bounds;
            (x0, y0, x1 - x0, y1 - y0, info.mode)
        } else {
            (0, 0, ww, wh, info.mode)
        }
    } else {
        (0, 0, ww, wh, mode)
    };

    let base_crop = if sub_x == 0 && sub_y == 0 && fw == ww && fh == wh {
        None
    } else {
        Some([sub_x as f64, sub_y as f64, fw as f64, fh as f64])
    };

    match eff_mode {
        "stretch" => resize_rgba_simd(work_data, ww, wh, tw, th, ResizeFilter::Lanczos3, base_crop),
        "cover" => {
            // Exact Pillow ImageOps.fit(im, (tw, th), LANCZOS, centering=(0.5, 0.5))
            let fwf = fw as f64;
            let fhf = fh as f64;
            let live_ratio = fwf / fhf;
            let out_ratio = tw as f64 / th as f64;
            let crop = if (live_ratio - out_ratio).abs() < 1e-12 {
                base_crop
            } else if live_ratio >= out_ratio {
                let cw = out_ratio * fhf;
                let left = (fwf - cw) * 0.5;
                Some([sub_x as f64 + left, sub_y as f64, cw, fhf])
            } else {
                let ch = fwf / out_ratio;
                let top = (fhf - ch) * 0.5;
                Some([sub_x as f64, sub_y as f64 + top, fwf, ch])
            };
            resize_rgba_simd(work_data, ww, wh, tw, th, ResizeFilter::Lanczos3, crop)
        }
        "contain" => {
            let (rw, rh) = if (fw as u128) * (th as u128) == (fh as u128) * (tw as u128) {
                (tw, th)
            } else if (fw as f64 / fh as f64) > (tw as f64 / th as f64) {
                (tw, ((fh as f64 / fw as f64 * tw as f64).round_ties_even() as usize).clamp(1, th))
            } else {
                (((fw as f64 / fh as f64 * th as f64).round_ties_even() as usize).clamp(1, tw), th)
            };
            let placed = resize_rgba_simd(work_data, ww, wh, rw, rh, ResizeFilter::Lanczos3, base_crop)?;
            if rw == tw && rh == th {
                return Ok(placed);
            }
            let bg: [u8; 4] = if preserve_alpha { [0, 0, 0, 0] } else { [255, 255, 255, 255] };
            let mut canvas = vec![0u8; tw * th * 4];
            if !preserve_alpha {
                for p in canvas.chunks_exact_mut(4) {
                    p.copy_from_slice(&bg);
                }
            }
            let ox = (tw - rw) / 2;
            let oy = (th - rh) / 2;
            for y in 0..rh {
                let s_off = y * rw * 4;
                let d_off = ((oy + y) * tw + ox) * 4;
                canvas[d_off..d_off + rw * 4].copy_from_slice(&placed.data[s_off..s_off + rw * 4]);
            }
            Ok(RgbaBuf { w: tw, h: th, data: canvas })
        }
        _ => Err("适配方式无效".to_string()),
    }
}

/// Full port of `engine.fit_image`.
pub fn fit_image(
    src: &[u8],
    sw: usize,
    sh: usize,
    tw: usize,
    th: usize,
    mode: &str,
    preserve_alpha: bool,
    policy: u8,
    orientation: &str,
    rotation: f64,
) -> Result<RgbaBuf, String> {
    fit_image_with_cache(src, sw, sh, tw, th, mode, preserve_alpha, policy, orientation, rotation, None, None)
}

pub struct PlacedSample {
    pub image: RgbaBuf,
    pub matrix: [f64; 6],
    pub mode: &'static str,
    pub preserve_alpha: bool,
    pub overflow: bool,
}

/// Full port of `engine.prepare_placement_artwork` + `engine.placed_artwork_sample`.
pub fn placed_artwork_sample(
    artwork: &[u8],
    aw: usize,
    ah: usize,
    stage_size: (usize, usize),
    mode: &str,
    placement: (f64, f64, f64),
    fit_policy: u8,
    orientation: &str,
    rotation: f64,
    reference_size: (usize, usize),
) -> Result<PlacedSample, String> {
    let (scale_pct, dx, dy) = placement;
    let scale = scale_pct / 100.0;
    let (tw, th) = reference_size;
    let twf = tw as f64;
    let thf = th as f64;

    let mut cur = if mode == "cover_bleed" {
        prepare_cover_artwork(artwork, aw, ah)?
    } else {
        RgbaBuf { w: aw, h: ah, data: artwork.to_vec() }
    };

    let mut angle = if orientation != "original" || rotation.abs() > 0.0 {
        let content_sz = if orientation == "auto" {
            artwork_content_size(&cur.data, cur.w, cur.h)?
        } else {
            (cur.w, cur.h)
        };
        let base_rot = rotation_for_size(content_sz, reference_size, orientation)?;
        combined_rotation(base_rot, rotation)?
    } else {
        0.0
    };

    if let Some(q) = exact_quarter_angle(angle) {
        if q != 0 {
            cur = rotate_quarter(&cur.data, cur.w, cur.h, q);
        }
        angle = 0.0;
    }

    let preserve_alpha = mode == "auto";
    let eff_mode: &'static str = if mode == "auto" {
        let info = auto_fit_info(&cur.data, cur.w, cur.h, tw, th, fit_policy)?;
        if info.has_alpha {
            let (x0, y0, x1, y1) = info.bounds;
            cur = crop_rgba(&cur.data, cur.w, x0, y0, x1, y1);
        }
        info.mode
    } else {
        match mode {
            "cover" => "cover",
            "cover_bleed" => "cover_bleed",
            "contain" => "contain",
            "stretch" => "stretch",
            _ => return Err("适配方式无效".to_string()),
        }
    };

    let w = cur.w as f64;
    let h = cur.h as f64;
    let c = angle.to_radians().cos();
    let s = angle.to_radians().sin();

    let (mut a, mut b, mut cc, mut d, mut x, mut y) = if angle.abs() > 1e-9 {
        let (sx, sy) = match eff_mode {
            "cover" | "cover_bleed" => {
                let sc = ((c.abs() * twf + s.abs() * thf) / w)
                    .max((s.abs() * twf + c.abs() * thf) / h)
                    * if eff_mode == "cover_bleed" { 1.01 } else { 1.0 };
                (sc, sc)
            }
            "contain" => {
                let sc = (twf / (c.abs() * w + s.abs() * h))
                    .min(thf / (s.abs() * w + c.abs() * h));
                (sc, sc)
            }
            "stretch" => (
                twf / (c.abs() * w + s.abs() * h),
                thf / (s.abs() * w + c.abs() * h),
            ),
            _ => return Err("适配方式无效".to_string()),
        };
        let a = sx * c;
        let b = sy * s;
        let cc = -sx * s;
        let d = sy * c;
        let x = twf / 2.0 - a * w / 2.0 - cc * h / 2.0;
        let y = thf / 2.0 - b * w / 2.0 - d * h / 2.0;
        (a, b, cc, d, x, y)
    } else {
        let (rw, rh, x0, y0) = match eff_mode {
            "cover_bleed" => {
                let sc = (twf / w).max(thf / h) * 1.01;
                let rw = tw.max((w * sc).ceil() as usize);
                let rh = th.max((h * sc).ceil() as usize);
                (rw as f64, rh as f64, -(((rw - tw) / 2) as f64), -(((rh - th) / 2) as f64))
            }
            "cover" => {
                let sc = (twf / w).max(thf / h);
                let rw = w * sc;
                let rh = h * sc;
                (rw, rh, (twf - rw) / 2.0, (thf - rh) / 2.0)
            }
            "contain" => {
                let (rw, rh) = if (cur.w as u128) * (th as u128) == (cur.h as u128) * (tw as u128) {
                    (tw, th)
                } else if (w / h) > (twf / thf) {
                    (tw, ((h / w * twf).round_ties_even() as usize).clamp(1, th))
                } else {
                    (((w / h * thf).round_ties_even() as usize).clamp(1, tw), th)
                };
                (rw as f64, rh as f64, ((tw - rw) / 2) as f64, ((th - rh) / 2) as f64)
            }
            "stretch" => (twf, thf, 0.0, 0.0),
            _ => return Err("适配方式无效".to_string()),
        };
        (rw / w, 0.0, 0.0, rh / h, x0, y0)
    };

    let corners = [
        (x, y),
        (a * w + x, b * w + y),
        (a * w + cc * h + x, b * w + d * h + y),
        (cc * h + x, d * h + y),
    ];
    let mut layout_x = f64::INFINITY;
    let mut layout_y = f64::INFINITY;
    let mut layout_rx = f64::NEG_INFINITY;
    let mut layout_ry = f64::NEG_INFINITY;
    for (px, py) in corners {
        layout_x = layout_x.min(px);
        layout_y = layout_y.min(py);
        layout_rx = layout_rx.max(px);
        layout_ry = layout_ry.max(py);
    }
    let layout_w = layout_rx - layout_x;
    let layout_h = layout_ry - layout_y;

    a *= scale;
    b *= scale;
    cc *= scale;
    d *= scale;
    x = twf / 2.0 + (x - twf / 2.0) * scale + twf * dx / 100.0;
    y = thf / 2.0 + (y - thf / 2.0) * scale + thf * dy / 100.0;

    let left = twf / 2.0 + (layout_x - twf / 2.0) * scale + twf * dx / 100.0;
    let top = thf / 2.0 + (layout_y - thf / 2.0) * scale + thf * dy / 100.0;
    let overflow = left < -1e-6
        || top < -1e-6
        || left + layout_w * scale > twf + 1e-6
        || top + layout_h * scale > thf + 1e-6;

    let det = a * d - b * cc;
    if !det.is_finite() || det.abs() < 1e-14 {
        return Err("印花构图变换无效".to_string());
    }
    let mut matrix = [
        d / det,
        -cc / det,
        (cc * y - d * x) / det,
        -b / det,
        a / det,
        (b * x - a * y) / det,
    ];
    if reference_size != stage_size {
        let rx = twf / stage_size.0 as f64;
        let ry = thf / stage_size.1 as f64;
        matrix[0] *= rx;
        matrix[1] *= ry;
        matrix[3] *= rx;
        matrix[4] *= ry;
    }

    let rx = (1.0 / matrix[0].hypot(matrix[1])).min(1.0);
    let ry = (1.0 / matrix[3].hypot(matrix[4])).min(1.0);
    if rx < 1.0 || ry < 1.0 {
        let new_w = ((cur.w as f64 * rx).ceil() as usize).max(1);
        let new_h = ((cur.h as f64 * ry).ceil() as usize).max(1);
        let orig_w = cur.w as f64;
        let orig_h = cur.h as f64;
        cur = resize_rgba_simd(&cur.data, cur.w, cur.h, new_w, new_h, ResizeFilter::Lanczos3, None)?;
        let sx = new_w as f64 / orig_w;
        let sy = new_h as f64 / orig_h;
        matrix[0] *= sx;
        matrix[1] *= sx;
        matrix[2] *= sx;
        matrix[3] *= sy;
        matrix[4] *= sy;
        matrix[5] *= sy;
    }

    Ok(PlacedSample { image: cur, matrix, mode: eff_mode, preserve_alpha, overflow })
}

/// Exact port of `image_export.resize_canvas(im, target, fit='contain', format=...)`.
pub fn resize_canvas_contain_rgba(
    src: &[u8],
    sw: usize,
    sh: usize,
    tw: usize,
    th: usize,
    jpg_background: bool,
) -> Result<RgbaBuf, String> {
    if sw == tw && sh == th {
        return Ok(RgbaBuf { w: tw, h: th, data: src.to_vec() });
    }
    let (rw, rh) = if (sw as f64 / sh as f64) > (tw as f64 / th as f64) {
        (tw, ((sh as f64 / sw as f64 * tw as f64).round_ties_even() as usize).clamp(1, th))
    } else {
        (((sw as f64 / sh as f64 * th as f64).round_ties_even() as usize).clamp(1, tw), th)
    };
    let fitted = resize_rgba_simd(src, sw, sh, rw, rh, ResizeFilter::CatmullRom, None)?;
    if rw == tw && rh == th {
        return Ok(fitted);
    }
    let mut output = vec![0u8; tw * th * 4];
    if jpg_background {
        output.fill(255);
    }
    let ox = (tw - rw) / 2;
    let oy = (th - rh) / 2;
    for y in 0..rh {
        let s_off = y * rw * 4;
        let d_off = ((oy + y) * tw + ox) * 4;
        output[d_off..d_off + rw * 4].copy_from_slice(&fitted.data[s_off..s_off + rw * 4]);
    }
    Ok(RgbaBuf { w: tw, h: th, data: output })
}

/// Flatten RGBA8888 onto solid white RGB888 using Pillow's exact `white.paste(im, mask=alpha)` math.
pub fn flatten_rgba_to_rgb_white(rgba: &[u8], w: usize, h: usize) -> Vec<u8> {
    let npix = w * h;
    let mut rgb = vec![0u8; npix * 3];
    let process_row = |y: usize, dst_row: &mut [u8]| {
        let src_row = &rgba[y * w * 4..(y + 1) * w * 4];
        for x in 0..w {
            let s = x * 4;
            let d = x * 3;
            let a = src_row[s + 3] as u32;
            if a == 255 {
                dst_row[d] = src_row[s];
                dst_row[d + 1] = src_row[s + 1];
                dst_row[d + 2] = src_row[s + 2];
            } else if a == 0 {
                dst_row[d] = 255;
                dst_row[d + 1] = 255;
                dst_row[d + 2] = 255;
            } else {
                let inv = 255 - a;
                let bg = 255 * inv;
                dst_row[d] = shift_div255(src_row[s] as u32 * a + bg);
                dst_row[d + 1] = shift_div255(src_row[s + 1] as u32 * a + bg);
                dst_row[d + 2] = shift_div255(src_row[s + 2] as u32 * a + bg);
            }
        }
    };
    if crate::use_rayon() && npix >= 65_536 {
        rgb.par_chunks_exact_mut(w * 3)
            .enumerate()
            .for_each(|(y, r)| process_row(y, r));
    } else {
        for (y, r) in rgb.chunks_exact_mut(w * 3).enumerate() {
            process_row(y, r);
        }
    }
    rgb
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_trim_and_brightness_curve() {
        let mut img = vec![0u8; 8 * 8 * 4];
        for y in 2..6 {
            for x in 2..6 {
                let o = (y * 8 + x) * 4;
                img[o..o + 4].copy_from_slice(&[120, 120, 255, 255]);
            }
        }
        let buf = RgbaBuf { w: 8, h: 8, data: img };
        let trimmed = trim_alpha_rgba(&buf);
        assert_eq!((trimmed.w, trimmed.h), (4, 4));
        let mut bright = trimmed.data.clone();
        adjust_brightness_in_place(&mut bright, 20);
        // Midtone lifted, white (255) preserved
        assert!(bright[0] > 120);
        assert_eq!(bright[2], 255);
        assert_eq!(bright[3], 255);
    }

    #[test]
    fn test_rotate_quarter_cw90() {
        // 4x2: left half red, right half blue
        let mut img = vec![0u8; 4 * 2 * 4];
        for y in 0..2 {
            for x in 0..4 {
                let o = (y * 4 + x) * 4;
                let c = if x < 2 { [255, 0, 0, 255] } else { [0, 0, 255, 255] };
                img[o..o + 4].copy_from_slice(&c);
            }
        }
        let rot = rotate_quarter(&img, 4, 2, 90);
        assert_eq!((rot.w, rot.h), (2, 4));
        // Top rows should be red, bottom rows blue
        assert_eq!(&rot.data[0..4], &[255, 0, 0, 255]);
        assert_eq!(&rot.data[(3 * 2) * 4..(3 * 2) * 4 + 4], &[0, 0, 255, 255]);
    }

    #[test]
    fn test_white_matte_exact() {
        let rgba = [255, 0, 0, 128, 0, 0, 0, 0, 10, 20, 30, 255];
        let rgb = flatten_rgba_to_rgb_white(&rgba, 3, 1);
        assert_eq!(&rgb[0..3], &[255, 127, 127]);
        assert_eq!(&rgb[3..6], &[255, 255, 255]);
        assert_eq!(&rgb[6..9], &[10, 20, 30]);
    }
}
