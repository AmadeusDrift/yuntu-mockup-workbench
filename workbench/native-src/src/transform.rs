//! High-performance geometry & filter kernels:
//! 1. Perspective matrix solver & perspective+affine composition
//! 2. Premultiplied Catmull-Rom (Pillow BICUBIC) perspective & affine resampling with Rayon
//! 3. Fast bbox-cropped separable DropShadow (max-filter spread + Gaussian blur + bicubic shift)

use crate::blend::{alpha_composite_pixel, shift_div255};
use rayon::prelude::*;

/// Solve Pillow 8-parameter perspective coefficients mapping destination `quad`
/// corners to source `(0,0), (sw,0), (sw,sh), (0,sh)`.
pub fn solve_perspective_coeff(quad: &[[f64; 2]; 4], sw: usize, sh: usize) -> Result<[f64; 8], String> {
    if sw == 0 || sh == 0 {
        return Err("invalid zero native_size".to_string());
    }
    let src = [[0.0, 0.0], [sw as f64, 0.0], [sw as f64, sh as f64], [0.0, sh as f64]];
    let mut a = [[0.0f64; 9]; 8];
    for i in 0..4 {
        let (x, y) = (quad[i][0], quad[i][1]);
        if !x.is_finite() || !y.is_finite() {
            return Err("non-finite quad coordinate".to_string());
        }
        let (u, v) = (src[i][0], src[i][1]);
        let r0 = i * 2;
        a[r0] = [x, y, 1.0, 0.0, 0.0, 0.0, -u * x, -u * y, u];
        a[r0 + 1] = [0.0, 0.0, 0.0, x, y, 1.0, -v * x, -v * y, v];
    }
    for col in 0..8 {
        let mut pivot = col;
        let mut max_v = a[col][col].abs();
        for r in (col + 1)..8 {
            if a[r][col].abs() > max_v {
                max_v = a[r][col].abs();
                pivot = r;
            }
        }
        if !max_v.is_finite() || max_v < 1e-14 {
            return Err("singular perspective quad".to_string());
        }
        a.swap(col, pivot);
        let div = a[col][col];
        for c in col..9 {
            a[col][c] /= div;
        }
        for r in 0..8 {
            if r == col {
                continue;
            }
            let factor = a[r][col];
            if factor.abs() > 1e-18 {
                for c in col..9 {
                    a[r][c] -= factor * a[col][c];
                }
            }
        }
    }
    let mut out = [0.0f64; 8];
    for i in 0..8 {
        if !a[i][8].is_finite() {
            return Err("non-finite perspective coefficient".to_string());
        }
        out[i] = a[i][8];
    }
    Ok(out)
}

/// Compose scene-to-slot perspective homography with slot-to-artwork inverse affine.
/// Matches `engine.project_placed_artwork`.
pub fn compose_perspective_affine(projection: [f64; 8], affine: [f64; 6]) -> [f64; 8] {
    let x = [projection[0], projection[1], projection[2]];
    let y = [projection[3], projection[4], projection[5]];
    let d = [projection[6], projection[7], 1.0];
    let row = |a: f64, b: f64, c: f64| -> [f64; 3] {
        [
            a * x[0] + b * y[0] + c * d[0],
            a * x[1] + b * y[1] + c * d[1],
            a * x[2] + b * y[2] + c * d[2],
        ]
    };
    let r0 = row(affine[0], affine[1], affine[2]);
    let r1 = row(affine[3], affine[4], affine[5]);
    [r0[0], r0[1], r0[2], r1[0], r1[1], r1[2], projection[6], projection[7]]
}

/// Pillow `Geometry.c` bicubic weights (a = -1.0), matching `Image.transform(..., BICUBIC)` bit-for-bit.
#[inline(always)]
fn cubic_weights(t: f64) -> [f64; 4] {
    [
        ((-t + 2.0) * t - 1.0) * t,
        (t - 2.0) * t * t + 1.0,
        ((-t + 1.0) * t + 1.0) * t,
        (t - 1.0) * t * t,
    ]
}

#[inline(always)]
fn clamp_i32(v: i32, lo: i32, hi: i32) -> usize {
    v.clamp(lo, hi) as usize
}

#[inline(always)]
fn premult_pixel(src: &[u8], off: usize) -> [f64; 4] {
    let a_u8 = src[off + 3];
    if a_u8 == 255 {
        [src[off] as f64, src[off + 1] as f64, src[off + 2] as f64, 255.0]
    } else if a_u8 == 0 {
        [0.0, 0.0, 0.0, 0.0]
    } else {
        let a = a_u8 as u32;
        [
            shift_div255(src[off] as u32 * a) as f64,
            shift_div255(src[off + 1] as u32 * a) as f64,
            shift_div255(src[off + 2] as u32 * a) as f64,
            a_u8 as f64,
        ]
    }
}

/// Sample RGBA image matching Pillow `Image.transform(..., BICUBIC)` bit-for-bit:
/// RGBA -> RGBa premultiply, a = -1.0 bicubic in interior with bilinear 1-px border fallback,
/// then RGBa -> RGBA un-premultiply.
#[inline(always)]
pub fn sample_bicubic_rgba_fill(
    src: &[u8],
    sw: usize,
    sh: usize,
    sx: f64,
    sy: f64,
    fillcolor: [u8; 4],
) -> [u8; 4] {
    if sw == 0 || sh == 0 || !sx.is_finite() || !sy.is_finite() {
        return fillcolor;
    }
    if sx < 0.0 || sy < 0.0 || sx >= sw as f64 || sy >= sh as f64 {
        return fillcolor;
    }
    let fx = sx - 0.5;
    let fy = sy - 0.5;
    let ix = fx.floor() as i32;
    let iy = fy.floor() as i32;
    let tx = fx - ix as f64;
    let ty = fy - iy as f64;
    let stride = sw * 4;

    let acc = if ix >= 1 && ix < sw as i32 - 2 && iy >= 1 && iy < sh as i32 - 2 {
        let wx = cubic_weights(tx);
        let wy = cubic_weights(ty);
        let xs = [
            (ix - 1) as usize * 4,
            ix as usize * 4,
            (ix + 1) as usize * 4,
            (ix + 2) as usize * 4,
        ];
        let mut out = [0.0f64; 4];
        for j in 0..4 {
            let row_off = (iy - 1 + j as i32) as usize * stride;
            let wyj = wy[j];
            let mut r_acc = [0.0f64; 4];
            for i in 0..4 {
                let px = premult_pixel(src, row_off + xs[i]);
                let wxi = wx[i];
                r_acc[0] += px[0] * wxi;
                r_acc[1] += px[1] * wxi;
                r_acc[2] += px[2] * wxi;
                r_acc[3] += px[3] * wxi;
            }
            out[0] += r_acc[0] * wyj;
            out[1] += r_acc[1] * wyj;
            out[2] += r_acc[2] * wyj;
            out[3] += r_acc[3] * wyj;
        }
        out
    } else {
        let max_x = sw as i32 - 1;
        let max_y = sh as i32 - 1;
        let x0 = clamp_i32(ix, 0, max_x) * 4;
        let x1 = clamp_i32(ix + 1, 0, max_x) * 4;
        let y0 = clamp_i32(iy, 0, max_y) * stride;
        let y1 = clamp_i32(iy + 1, 0, max_y) * stride;
        let p00 = premult_pixel(src, y0 + x0);
        let p01 = premult_pixel(src, y0 + x1);
        let p10 = premult_pixel(src, y1 + x0);
        let p11 = premult_pixel(src, y1 + x1);
        let wx0 = 1.0 - tx;
        let wy0 = 1.0 - ty;
        let mut out = [0.0f64; 4];
        for c in 0..4 {
            out[c] = (p00[c] * wx0 + p01[c] * tx) * wy0 + (p10[c] * wx0 + p11[c] * tx) * ty;
        }
        out
    };

    let a_u8 = (acc[3] + 1e-6).clamp(0.0, 255.0) as u8;
    if a_u8 == 0 {
        return [0, 0, 0, 0];
    }
    let pr_u8 = (acc[0] + 1e-6).clamp(0.0, 255.0) as u8;
    let pg_u8 = (acc[1] + 1e-6).clamp(0.0, 255.0) as u8;
    let pb_u8 = (acc[2] + 1e-6).clamp(0.0, 255.0) as u8;
    if a_u8 == 255 {
        return [pr_u8, pg_u8, pb_u8, 255];
    }
    let a = a_u8 as u32;
    [
        ((pr_u8 as u32 * 255) / a).min(255) as u8,
        ((pg_u8 as u32 * 255) / a).min(255) as u8,
        ((pb_u8 as u32 * 255) / a).min(255) as u8,
        a_u8,
    ]
}

#[inline(always)]
fn sample_bicubic_l8(src: &[u8], sw: usize, sh: usize, sx: f64, sy: f64) -> f32 {
    if sw == 0 || sh == 0 || sx < 0.0 || sy < 0.0 || sx >= sw as f64 || sy >= sh as f64 {
        return 0.0;
    }
    let fx = sx - 0.5;
    let fy = sy - 0.5;
    let ix = fx.floor() as i32;
    let iy = fy.floor() as i32;
    let tx = fx - ix as f64;
    let ty = fy - iy as f64;
    if ix >= 1 && ix < sw as i32 - 2 && iy >= 1 && iy < sh as i32 - 2 {
        let wx = cubic_weights(tx);
        let wy = cubic_weights(ty);
        let xs = [
            (ix - 1) as usize,
            ix as usize,
            (ix + 1) as usize,
            (ix + 2) as usize,
        ];
        let mut acc = 0.0f64;
        for j in 0..4 {
            let row_off = (iy - 1 + j as i32) as usize * sw;
            let r = src[row_off + xs[0]] as f64 * wx[0]
                + src[row_off + xs[1]] as f64 * wx[1]
                + src[row_off + xs[2]] as f64 * wx[2]
                + src[row_off + xs[3]] as f64 * wx[3];
            acc += r * wy[j];
        }
        ((acc + 1e-6).clamp(0.0, 255.0) as u8) as f32
    } else {
        let max_x = sw as i32 - 1;
        let max_y = sh as i32 - 1;
        let x0 = clamp_i32(ix, 0, max_x);
        let x1 = clamp_i32(ix + 1, 0, max_x);
        let y0 = clamp_i32(iy, 0, max_y) * sw;
        let y1 = clamp_i32(iy + 1, 0, max_y) * sw;
        let v = (src[y0 + x0] as f64 * (1.0 - tx) + src[y0 + x1] as f64 * tx) * (1.0 - ty)
            + (src[y1 + x0] as f64 * (1.0 - tx) + src[y1 + x1] as f64 * tx) * ty;
        ((v + 1e-6).clamp(0.0, 255.0) as u8) as f32
    }
}

/// Parallel affine bicubic transform matching Pillow `Image.Transform.AFFINE` + `BICUBIC`.
pub fn transform_affine_rgba(
    src: &[u8],
    sw: usize,
    sh: usize,
    dw: usize,
    dh: usize,
    matrix: [f64; 6],
    fillcolor: [u8; 4],
) -> Vec<u8> {
    let mut dst = vec![0u8; dw * dh * 4];
    if dw == 0 || dh == 0 {
        return dst;
    }
    let [a, b, c, d, e, f] = matrix;
    let row_bytes = dw * 4;

    let process_row = |y: usize, out_row: &mut [u8]| {
        let py = y as f64 + 0.5;
        let by_c = b * py + c;
        let ey_f = e * py + f;
        for x in 0..dw {
            let px = x as f64 + 0.5;
            let sx = a * px + by_c;
            let sy = d * px + ey_f;
            let rgba = sample_bicubic_rgba_fill(src, sw, sh, sx, sy, fillcolor);
            out_row[x * 4..x * 4 + 4].copy_from_slice(&rgba);
        }
    };

    if crate::use_rayon() && dw * dh >= 16_384 {
        dst.par_chunks_exact_mut(row_bytes)
            .enumerate()
            .for_each(|(y, out_row)| process_row(y, out_row));
    } else {
        for (y, out_row) in dst.chunks_exact_mut(row_bytes).enumerate() {
            process_row(y, out_row);
        }
    }
    dst
}

/// Parallel perspective bicubic projection directly into a tight ROI buffer `dst`
/// of size `(x1 - x0) x (y1 - y0)` representing scene sub-rectangle `roi = [x0, y0, x1, y1]`
/// inside a full scene of `(scene_w, scene_h)`.
/// Bit-for-bit identical to `project_perspective_rgba` inside `roi`, with zero full-canvas allocation.
pub fn project_perspective_rgba_roi(
    src: &[u8],
    sw: usize,
    sh: usize,
    dst: &mut [u8],
    scene_w: usize,
    scene_h: usize,
    roi: [usize; 4],
    coeff: [f64; 8],
    mask: Option<&[u8]>,
    rgb_lut: Option<&[[u8; 256]; 3]>,
    opacity: u8,
) {
    let [x0, y0, x1, y1] = roi;
    let x0 = x0.min(scene_w);
    let x1 = x1.min(scene_w);
    let y0 = y0.min(scene_h);
    let y1 = y1.min(scene_h);
    if x0 >= x1 || y0 >= y1 || scene_w == 0 || scene_h == 0 {
        return;
    }
    let bw = x1 - x0;
    let bh = y1 - y0;
    let row_bytes = bw * 4;
    if dst.len() < bh * row_bytes {
        return;
    }
    let [a, b, c, d, e, f, g, h] = coeff;

    let process_row = |rel_y: usize, out_row: &mut [u8]| {
        let y = y0 + rel_y;
        let py = y as f64 + 0.5;
        let by_c = b * py + c;
        let ey_f = e * py + f;
        let hy_1 = h * py + 1.0;
        let m_row = mask.map(|m| &m[y * scene_w..(y + 1) * scene_w]);

        for rel_x in 0..bw {
            let x = x0 + rel_x;
            let mv = if let Some(mr) = m_row {
                let v = mr[x];
                if v == 0 {
                    out_row[rel_x * 4..rel_x * 4 + 4].fill(0);
                    continue;
                }
                v
            } else {
                255
            };
            let px = x as f64 + 0.5;
            let denom = g * px + hy_1;
            if denom.abs() < 1e-12 {
                out_row[rel_x * 4..rel_x * 4 + 4].fill(0);
                continue;
            }
            let inv_d = 1.0 / denom;
            let sx = (a * px + by_c) * inv_d;
            let sy = (d * px + ey_f) * inv_d;
            let mut rgba = sample_bicubic_rgba_fill(src, sw, sh, sx, sy, [0, 0, 0, 0]);
            if rgba[3] != 0 {
                if let Some(lut) = rgb_lut {
                    rgba[0] = lut[0][rgba[0] as usize];
                    rgba[1] = lut[1][rgba[1] as usize];
                    rgba[2] = lut[2][rgba[2] as usize];
                }
                let mut al = rgba[3] as u32;
                if mv != 255 {
                    al = (al * mv as u32) / 255;
                }
                if opacity != 255 {
                    al = ((al as f32) * (opacity as f32) / 255.0).round_ties_even() as u32;
                }
                rgba[3] = al as u8;
            }
            out_row[rel_x * 4..rel_x * 4 + 4].copy_from_slice(&rgba);
        }
    };

    if crate::use_rayon() && bw * bh >= 16_384 {
        dst[..bh * row_bytes]
            .par_chunks_exact_mut(row_bytes)
            .enumerate()
            .for_each(|(rel_y, out_row)| process_row(rel_y, out_row));
    } else {
        for (rel_y, out_row) in dst[..bh * row_bytes]
            .chunks_exact_mut(row_bytes)
            .enumerate()
        {
            process_row(rel_y, out_row);
        }
    }
}

/// Parallel perspective bicubic projection matching Pillow `Image.Transform.PERSPECTIVE` + `BICUBIC`.
/// Supports optional bounding box, optional mask, and optional fused RGB LUT (`curves_lut` / `color_overlay_lut`).
pub fn project_perspective_rgba(
    src: &[u8],
    sw: usize,
    sh: usize,
    dst: &mut [u8],
    dw: usize,
    dh: usize,
    coeff: [f64; 8],
    bbox: Option<[usize; 4]>,
    mask: Option<&[u8]>,
    rgb_lut: Option<&[[u8; 256]; 3]>,
    opacity: u8,
) {
    if dw == 0 || dh == 0 {
        return;
    }
    let [a, b, c, d, e, f, g, h] = coeff;
    let [x0, y0, x1, y1] = bbox.unwrap_or([0, 0, dw, dh]);
    let x0 = x0.min(dw);
    let x1 = x1.min(dw);
    let y0 = y0.min(dh);
    let y1 = y1.min(dh);

    let row_bytes = dw * 4;
    if y0 > 0 {
        dst[0..y0 * row_bytes].fill(0);
    }
    if y1 < dh {
        dst[y1 * row_bytes..dh * row_bytes].fill(0);
    }
    if x0 >= x1 || y0 >= y1 {
        dst.fill(0);
        return;
    }

    let process_row = |rel_y: usize, out_row: &mut [u8]| {
        let y = y0 + rel_y;
        if x0 > 0 {
            out_row[0..x0 * 4].fill(0);
        }
        if x1 < dw {
            out_row[x1 * 4..dw * 4].fill(0);
        }
        let py = y as f64 + 0.5;
        let by_c = b * py + c;
        let ey_f = e * py + f;
        let hy_1 = h * py + 1.0;
        let m_row = mask.map(|m| &m[y * dw..(y + 1) * dw]);

        for x in x0..x1 {
            let mv = if let Some(mr) = m_row {
                let v = mr[x];
                if v == 0 {
                    out_row[x * 4..x * 4 + 4].fill(0);
                    continue;
                }
                v
            } else {
                255
            };
            let px = x as f64 + 0.5;
            let denom = g * px + hy_1;
            if denom.abs() < 1e-12 {
                out_row[x * 4..x * 4 + 4].fill(0);
                continue;
            }
            let inv_d = 1.0 / denom;
            let sx = (a * px + by_c) * inv_d;
            let sy = (d * px + ey_f) * inv_d;
            let mut rgba = sample_bicubic_rgba_fill(src, sw, sh, sx, sy, [0, 0, 0, 0]);
            if rgba[3] != 0 {
                if let Some(lut) = rgb_lut {
                    rgba[0] = lut[0][rgba[0] as usize];
                    rgba[1] = lut[1][rgba[1] as usize];
                    rgba[2] = lut[2][rgba[2] as usize];
                }
                let mut al = rgba[3] as u32;
                if mv != 255 {
                    al = (al * mv as u32) / 255;
                }
                if opacity != 255 {
                    al = ((al as f32) * (opacity as f32) / 255.0).round_ties_even() as u32;
                }
                rgba[3] = al as u8;
            }
            out_row[x * 4..x * 4 + 4].copy_from_slice(&rgba);
        }
    };

    if crate::use_rayon() && (x1 - x0) * (y1 - y0) >= 16_384 {
        dst[y0 * row_bytes..y1 * row_bytes]
            .par_chunks_exact_mut(row_bytes)
            .enumerate()
            .for_each(|(rel_y, out_row)| process_row(rel_y, out_row));
    } else {
        for (rel_y, out_row) in dst[y0 * row_bytes..y1 * row_bytes]
            .chunks_exact_mut(row_bytes)
            .enumerate()
        {
            process_row(rel_y, out_row);
        }
    }
}

/// Compute tight axis-aligned bounding box of a projected quad clamped to `[0, dw] x [0, dh]`.
pub fn quad_bbox(quad: [[f64; 2]; 4], dw: usize, dh: usize) -> [usize; 4] {
    let mut min_x = f64::INFINITY;
    let mut min_y = f64::INFINITY;
    let mut max_x = f64::NEG_INFINITY;
    let mut max_y = f64::NEG_INFINITY;
    for [qx, qy] in quad {
        min_x = min_x.min(qx);
        min_y = min_y.min(qy);
        max_x = max_x.max(qx);
        max_y = max_y.max(qy);
    }
    let x0 = (min_x.floor() as i64 - 2).clamp(0, dw as i64) as usize;
    let y0 = (min_y.floor() as i64 - 2).clamp(0, dh as i64) as usize;
    let x1 = (max_x.ceil() as i64 + 2).clamp(0, dw as i64) as usize;
    let y1 = (max_y.ceil() as i64 + 2).clamp(0, dh as i64) as usize;
    [x0, y0, x1, y1]
}

fn box_blur_h(src: &[f32], dst: &mut [f32], w: usize, h: usize, radius: usize) {
    if radius == 0 {
        dst.copy_from_slice(src);
        return;
    }
    let inv = 1.0 / (2 * radius + 1) as f32;
    let run = |y: usize, out_row: &mut [f32]| {
        let in_row = &src[y * w..(y + 1) * w];
        let mut acc = in_row[0] * (radius as f32 + 1.0);
        for k in 1..=radius {
            acc += in_row[k.min(w - 1)];
        }
        out_row[0] = acc * inv;
        for x in 1..w {
            let add_idx = (x + radius).min(w - 1);
            let sub_idx = x.saturating_sub(radius + 1);
            acc += in_row[add_idx] - in_row[sub_idx];
            out_row[x] = acc * inv;
        }
    };
    if crate::use_rayon() && w * h >= 32_768 {
        dst.par_chunks_exact_mut(w).enumerate().for_each(|(y, r)| run(y, r));
    } else {
        for (y, r) in dst.chunks_exact_mut(w).enumerate() {
            run(y, r);
        }
    }
}

fn box_blur_v(src: &[f32], dst: &mut [f32], w: usize, h: usize, radius: usize) {
    if radius == 0 {
        dst.copy_from_slice(src);
        return;
    }
    let inv = 1.0 / (2 * radius + 1) as f32;
    let strip = 64usize;
    let n_strips = (w + strip - 1) / strip;
    let run_strip = |s: usize| {
        let x0 = s * strip;
        let x1 = (x0 + strip).min(w);
        let sw = x1 - x0;
        let mut buf = vec![0.0f32; sw * h];
        let mut acc = vec![0.0f32; sw];
        for i in 0..sw {
            acc[i] = src[x0 + i] * (radius as f32 + 1.0);
        }
        for k in 1..=radius {
            let ry = k.min(h - 1) * w + x0;
            for i in 0..sw {
                acc[i] += src[ry + i];
            }
        }
        for i in 0..sw {
            buf[i] = acc[i] * inv;
        }
        for y in 1..h {
            let add_y = y.saturating_add(radius).min(h - 1) * w + x0;
            let sub_y = y.saturating_sub(radius + 1) * w + x0;
            let dst_y = y * sw;
            for i in 0..sw {
                acc[i] += src[add_y + i] - src[sub_y + i];
                buf[dst_y + i] = acc[i] * inv;
            }
        }
        buf
    };
    let cols: Vec<Vec<f32>> = if crate::use_rayon() && w * h >= 32_768 {
        (0..n_strips).into_par_iter().map(run_strip).collect()
    } else {
        (0..n_strips).map(run_strip).collect()
    };
    for (s, buf) in cols.into_iter().enumerate() {
        let x0 = s * strip;
        let x1 = (x0 + strip).min(w);
        let sw = x1 - x0;
        for y in 0..h {
            dst[y * w + x0..y * w + x1].copy_from_slice(&buf[y * sw..(y + 1) * sw]);
        }
    }
}

/// True separable 1D Gaussian blur for small/medium sigma (<= 16), falling back to
/// 3-pass box blur for large sigma so cost stays bounded.
fn gaussian_blur_1ch(src: &[f32], w: usize, h: usize, sigma: f32) -> Vec<f32> {
    if sigma <= 0.05 || w == 0 || h == 0 {
        return src.to_vec();
    }
    if sigma <= 16.0 {
        let r = ((sigma * 3.0).ceil() as usize).max(1);
        let mut kernel = vec![0.0f32; r * 2 + 1];
        let inv2s2 = -0.5 / (sigma * sigma);
        let mut sum = 0.0f32;
        for i in 0..=r * 2 {
            let d = i as f32 - r as f32;
            let v = (d * d * inv2s2).exp();
            kernel[i] = v;
            sum += v;
        }
        for v in &mut kernel {
            *v /= sum;
        }
        let mut tmp = vec![0.0f32; w * h];
        let max_x = w as isize - 1;
        let run_h = |y: usize, out_row: &mut [f32]| {
            let in_row = &src[y * w..(y + 1) * w];
            for x in 0..w {
                let mut acc = 0.0f32;
                for k in 0..kernel.len() {
                    let sx = (x as isize + k as isize - r as isize).clamp(0, max_x) as usize;
                    acc += in_row[sx] * kernel[k];
                }
                out_row[x] = acc;
            }
        };
        if crate::use_rayon() && w * h >= 32_768 {
            tmp.par_chunks_exact_mut(w).enumerate().for_each(|(y, out_row)| run_h(y, out_row));
        } else {
            for (y, out_row) in tmp.chunks_exact_mut(w).enumerate() {
                run_h(y, out_row);
            }
        }
        let mut out = vec![0.0f32; w * h];
        let max_y = h as isize - 1;
        let run_v = |y: usize, out_row: &mut [f32]| {
            out_row.fill(0.0);
            for k in 0..kernel.len() {
                let sy = (y as isize + k as isize - r as isize).clamp(0, max_y) as usize;
                let s_row = &tmp[sy * w..(sy + 1) * w];
                let kw = kernel[k];
                for x in 0..w {
                    out_row[x] += s_row[x] * kw;
                }
            }
        };
        if crate::use_rayon() && w * h >= 32_768 {
            out.par_chunks_exact_mut(w).enumerate().for_each(|(y, out_row)| run_v(y, out_row));
        } else {
            for (y, out_row) in out.chunks_exact_mut(w).enumerate() {
                run_v(y, out_row);
            }
        }
        return out;
    }

    let w_ideal = ((12.0 * sigma * sigma / 3.0) + 1.0).sqrt();
    let mut wl = w_ideal.floor() as usize;
    if wl % 2 == 0 && wl > 0 {
        wl -= 1;
    }
    let wu = wl + 2;
    let m_ideal = (12.0 * sigma * sigma - 3.0 * (wl * wl) as f32 - 12.0 * wl as f32 - 9.0)
        / (-4.0 * wl as f32 - 4.0);
    let m = m_ideal.round().clamp(0.0, 3.0) as usize;
    let mut cur = src.to_vec();
    let mut tmp = vec![0.0f32; w * h];
    for pass in 0..3 {
        let box_w = if pass < m { wl } else { wu };
        let r = box_w / 2;
        box_blur_h(&cur, &mut tmp, w, h, r);
        box_blur_v(&tmp, &mut cur, w, h, r);
    }
    cur
}

fn max_filter_1ch(src: &[u8], w: usize, h: usize, radius: usize) -> Vec<u8> {
    if radius == 0 || w == 0 || h == 0 {
        return src.to_vec();
    }
    let mut tmp = vec![0u8; w * h];
    let run_h = |y: usize, out_row: &mut [u8]| {
        let in_row = &src[y * w..(y + 1) * w];
        for x in 0..w {
            let lo = x.saturating_sub(radius);
            let hi = x.saturating_add(radius).saturating_add(1).min(w);
            let mut m = 0u8;
            for &v in &in_row[lo..hi] {
                if v > m {
                    m = v;
                }
            }
            out_row[x] = m;
        }
    };
    if crate::use_rayon() && w * h >= 32_768 {
        tmp.par_chunks_exact_mut(w).enumerate().for_each(|(y, out_row)| run_h(y, out_row));
    } else {
        for (y, out_row) in tmp.chunks_exact_mut(w).enumerate() {
            run_h(y, out_row);
        }
    }
    let mut out = vec![0u8; w * h];
    let run_v = |y: usize, out_row: &mut [u8]| {
        let lo = y.saturating_sub(radius);
        let hi = y.saturating_add(radius).saturating_add(1).min(h);
        out_row.fill(0);
        for sy in lo..hi {
            let s_row = &tmp[sy * w..(sy + 1) * w];
            for x in 0..w {
                if s_row[x] > out_row[x] {
                    out_row[x] = s_row[x];
                }
            }
        }
    };
    if crate::use_rayon() && w * h >= 32_768 {
        out.par_chunks_exact_mut(w).enumerate().for_each(|(y, out_row)| run_v(y, out_row));
    } else {
        for (y, out_row) in out.chunks_exact_mut(w).enumerate() {
            run_v(y, out_row);
        }
    }
    out
}

/// Fast DropShadow directly composited onto `canvas` in-place!
pub fn add_drop_shadow_in_place(
    canvas: &mut [u8],
    layer_rgba: &[u8],
    w: usize,
    h: usize,
    dx: f64,
    dy: f64,
    blur: f64,
    spread: f64,
    opacity_pct: f64,
    color: [u8; 3],
) {
    if w == 0 || h == 0 || opacity_pct <= 0.0 {
        return;
    }
    let mut x0 = w;
    let mut y0 = h;
    let mut x1 = 0usize;
    let mut y1 = 0usize;
    for y in 0..h {
        let row = &layer_rgba[y * w * 4..(y + 1) * w * 4];
        let mut row_any = false;
        for x in 0..w {
            if row[x * 4 + 3] != 0 {
                if x < x0 { x0 = x; }
                if x + 1 > x1 { x1 = x + 1; }
                row_any = true;
            }
        }
        if row_any {
            if y < y0 { y0 = y; }
            if y + 1 > y1 { y1 = y + 1; }
        }
    }
    if x0 >= x1 || y0 >= y1 {
        return;
    }

    let spread_r = if spread > 0.0 { (spread.ceil() as usize).min(128) } else { 0 };
    let sigma = ((blur - spread).max(0.0) / 2.0).min(256.0) as f32;
    let blur_pad = ((sigma * 3.0).ceil() as usize).min(768);
    let pad = spread_r.saturating_add(blur_pad).saturating_add(3);

    let rx0 = x0.saturating_sub(pad);
    let ry0 = y0.saturating_sub(pad);
    let rx1 = x1.saturating_add(pad).min(w);
    let ry1 = y1.saturating_add(pad).min(h);
    let rw = rx1 - rx0;
    let rh = ry1 - ry0;

    let mut alpha_roi = vec![0u8; rw * rh];
    for y in 0..rh {
        let sy = ry0 + y;
        let src_row = &layer_rgba[sy * w * 4..(sy + 1) * w * 4];
        let dst_row = &mut alpha_roi[y * rw..(y + 1) * rw];
        for x in 0..rw {
            dst_row[x] = src_row[(rx0 + x) * 4 + 3];
        }
    }
    if spread_r > 0 {
        alpha_roi = max_filter_1ch(&alpha_roi, rw, rh, spread_r);
    }
    let blurred_u8: Vec<u8> = if sigma > 0.05 {
        let alpha_f: Vec<f32> = alpha_roi.iter().map(|&v| v as f32).collect();
        let blurred = gaussian_blur_1ch(&alpha_f, rw, rh, sigma);
        blurred.into_iter().map(|v| v.clamp(0.0, 255.0).round() as u8).collect()
    } else {
        alpha_roi
    };

    let tx0 = ((rx0 as f64 + dx).floor() as isize - 2).clamp(0, w as isize) as usize;
    let ty0 = ((ry0 as f64 + dy).floor() as isize - 2).clamp(0, h as isize) as usize;
    let tx1 = ((rx1 as f64 + dx).ceil() as isize + 2).clamp(0, w as isize) as usize;
    let ty1 = ((ry1 as f64 + dy).ceil() as isize + 2).clamp(0, h as isize) as usize;
    if tx0 >= tx1 || ty0 >= ty1 {
        return;
    }

    let op_mul = (opacity_pct / 100.0) as f32;
    let row_bytes = w * 4;
    let is_int_shift = (dx - dx.round()).abs() < 1e-9 && (dy - dy.round()).abs() < 1e-9;
    let dx_i = dx.round() as isize;
    let dy_i = dy.round() as isize;

    let process_row = |rel_y: usize, c_row: &mut [u8]| {
        let cy = ty0 + rel_y;
        let full_sy = cy as f64 + 0.5 - dy;
        if full_sy < 0.0 || full_sy >= h as f64 {
            return;
        }
        for cx in tx0..tx1 {
            let full_sx = cx as f64 + 0.5 - dx;
            if full_sx < 0.0 || full_sx >= w as f64 {
                continue;
            }
            let a_val = if is_int_shift {
                let isx = cx as isize - dx_i - rx0 as isize;
                let isy = cy as isize - dy_i - ry0 as isize;
                if isx < 0 || isy < 0 || isx >= rw as isize || isy >= rh as isize {
                    0.0
                } else {
                    blurred_u8[isy as usize * rw + isx as usize] as f32
                }
            } else {
                sample_bicubic_l8(
                    &blurred_u8,
                    rw,
                    rh,
                    full_sx - rx0 as f64,
                    full_sy - ry0 as f64,
                )
                .round()
            };
            let sa = (a_val * op_mul).round_ties_even().clamp(0.0, 255.0) as u8;
            if sa == 0 {
                continue;
            }
            let o = cx * 4;
            let mut bp = [c_row[o], c_row[o + 1], c_row[o + 2], c_row[o + 3]];
            alpha_composite_pixel(&mut bp, [color[0], color[1], color[2], sa]);
            c_row[o..o + 4].copy_from_slice(&bp);
        }
    };

    if crate::use_rayon() && (tx1 - tx0) * (ty1 - ty0) >= 16_384 {
        canvas[ty0 * row_bytes..ty1 * row_bytes]
            .par_chunks_exact_mut(row_bytes)
            .enumerate()
            .for_each(|(rel_y, c_row)| process_row(rel_y, c_row));
    } else {
        for (rel_y, c_row) in canvas[ty0 * row_bytes..ty1 * row_bytes]
            .chunks_exact_mut(row_bytes)
            .enumerate()
        {
            process_row(rel_y, c_row);
        }
    }
}

/// Compute a standalone DropShadow RGBA buffer (used for precomputing static layer shadows once).
pub fn shadow_image_rgba(
    layer_rgba: &[u8],
    w: usize,
    h: usize,
    dx: f64,
    dy: f64,
    blur: f64,
    spread: f64,
    opacity_pct: f64,
    color: [u8; 3],
) -> Option<Vec<u8>> {
    if w == 0 || h == 0 || opacity_pct <= 0.0 {
        return None;
    }
    let mut canvas = vec![0u8; w * h * 4];
    add_drop_shadow_in_place(&mut canvas, layer_rgba, w, h, dx, dy, blur, spread, opacity_pct, color);
    if canvas.chunks_exact(4).any(|p| p[3] != 0) {
        Some(canvas)
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_solve_perspective_identity_and_singular() {
        let quad = [[0.0, 0.0], [40.0, 0.0], [40.0, 20.0], [0.0, 20.0]];
        let c = solve_perspective_coeff(&quad, 40, 20).unwrap();
        assert!((c[0] - 1.0).abs() < 1e-9);
        assert!((c[4] - 1.0).abs() < 1e-9);
        assert!(c[6].abs() < 1e-9 && c[7].abs() < 1e-9);

        let degenerate = [[0.0, 0.0], [0.0, 0.0], [0.0, 0.0], [0.0, 0.0]];
        assert!(solve_perspective_coeff(&degenerate, 40, 20).is_err());
    }

    #[test]
    fn test_perspective_project_exact_copy() {
        let mut src = vec![0u8; 4 * 4 * 4];
        for i in 0..16 {
            src[i * 4..i * 4 + 4].copy_from_slice(&[200, 100, 50, 255]);
        }
        let quad = [[2.0, 2.0], [6.0, 2.0], [6.0, 6.0], [2.0, 6.0]];
        let coeff = solve_perspective_coeff(&quad, 4, 4).unwrap();
        let mut dst = vec![0u8; 8 * 8 * 4];
        project_perspective_rgba(&src, 4, 4, &mut dst, 8, 8, coeff, Some(quad_bbox(quad, 8, 8)), None, None, 255);
        assert_eq!(&dst[(3 * 8 + 3) * 4..(3 * 8 + 3) * 4 + 4], &[200, 100, 50, 255]);
        assert_eq!(&dst[0..4], &[0, 0, 0, 0]);
    }
}
