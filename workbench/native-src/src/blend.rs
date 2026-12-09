//! All 26 Photoshop straight-alpha RGB8 blend modes, pass-through group blending,
//! and underlying-gray Blend If, matching yuntu-mockup-workbench math and NumPy
//! round-to-even (ties-to-even) semantics, fused per pixel with Rayon.

use rayon::prelude::*;

#[repr(u32)]
#[derive(Debug, Copy, Clone, Eq, PartialEq)]
pub enum BlendMode {
    Normal = 0,
    Multiply = 1,
    Screen = 2,
    SoftLight = 3,
    Darken = 4,
    Lighten = 5,
    Overlay = 6,
    HardLight = 7,
    Difference = 8,
    Exclusion = 9,
    LinearDodge = 10,
    LinearBurn = 11,
    ColorDodge = 12,
    ColorBurn = 13,
    LinearLight = 14,
    VividLight = 15,
    PinLight = 16,
    HardMix = 17,
    Subtract = 18,
    Divide = 19,
    DarkerColor = 20,
    LighterColor = 21,
    Hue = 22,
    Saturation = 23,
    Color = 24,
    Luminosity = 25,
}

impl BlendMode {
    pub fn from_name(name: &str) -> Option<Self> {
        Some(match name {
            "normal" | "pass_through" => Self::Normal,
            "multiply" => Self::Multiply,
            "screen" => Self::Screen,
            "soft_light" => Self::SoftLight,
            "darken" => Self::Darken,
            "lighten" => Self::Lighten,
            "overlay" => Self::Overlay,
            "hard_light" => Self::HardLight,
            "difference" => Self::Difference,
            "exclusion" => Self::Exclusion,
            "linear_dodge" => Self::LinearDodge,
            "linear_burn" => Self::LinearBurn,
            "color_dodge" => Self::ColorDodge,
            "color_burn" => Self::ColorBurn,
            "linear_light" => Self::LinearLight,
            "vivid_light" => Self::VividLight,
            "pin_light" => Self::PinLight,
            "hard_mix" => Self::HardMix,
            "subtract" => Self::Subtract,
            "divide" => Self::Divide,
            "darker_color" => Self::DarkerColor,
            "lighter_color" => Self::LighterColor,
            "hue" => Self::Hue,
            "saturation" => Self::Saturation,
            "color" => Self::Color,
            "luminosity" => Self::Luminosity,
            _ => return None,
        })
    }
}

#[inline(always)]
pub fn to_u8_even(v: f32) -> u8 {
    (v.clamp(0.0, 1.0) * 255.0).round_ties_even() as u8
}

#[inline(always)]
fn lum(c: [f32; 3]) -> f32 {
    0.30 * c[0] + 0.59 * c[1] + 0.11 * c[2]
}

#[inline(always)]
fn sat(c: [f32; 3]) -> f32 {
    c[0].max(c[1]).max(c[2]) - c[0].min(c[1]).min(c[2])
}

#[inline(always)]
fn clip_color(mut c: [f32; 3]) -> [f32; 3] {
    let l = lum(c);
    let low = c[0].min(c[1]).min(c[2]);
    let high = c[0].max(c[1]).max(c[2]);
    if low < 0.0 {
        let denom = l - low;
        let scale = if denom > 0.0 { l / denom } else { 0.0 };
        for ch in &mut c {
            *ch = l + (*ch - l) * scale;
        }
    }
    if high > 1.0 {
        let denom = high - l;
        let scale = if denom > 0.0 { (1.0 - l) / denom } else { 0.0 };
        for ch in &mut c {
            *ch = l + (*ch - l) * scale;
        }
    }
    [c[0].clamp(0.0, 1.0), c[1].clamp(0.0, 1.0), c[2].clamp(0.0, 1.0)]
}

#[inline(always)]
fn set_lum(c: [f32; 3], target_l: f32) -> [f32; 3] {
    let d = target_l - lum(c);
    clip_color([c[0] + d, c[1] + d, c[2] + d])
}

#[inline(always)]
fn set_sat(c: [f32; 3], target_s: f32) -> [f32; 3] {
    let low = c[0].min(c[1]).min(c[2]);
    let span = c[0].max(c[1]).max(c[2]) - low;
    let factor = if span > 0.0 { target_s / span } else { 0.0 };
    [(c[0] - low) * factor, (c[1] - low) * factor, (c[2] - low) * factor]
}

#[inline(always)]
fn blend_channel(mode: BlendMode, cb: f32, cs: f32) -> f32 {
    match mode {
        BlendMode::Darken => cb.min(cs),
        BlendMode::Lighten => cb.max(cs),
        BlendMode::Screen => cb + cs - cb * cs,
        BlendMode::SoftLight => {
            if cs <= 0.5 {
                cb - (1.0 - 2.0 * cs) * cb * (1.0 - cb)
            } else {
                let d = if cb <= 0.25 {
                    ((16.0 * cb - 12.0) * cb + 4.0) * cb
                } else {
                    cb.sqrt()
                };
                cb + (2.0 * cs - 1.0) * (d - cb)
            }
        }
        BlendMode::Overlay => {
            if cb <= 0.5 { 2.0 * cb * cs } else { 1.0 - 2.0 * (1.0 - cb) * (1.0 - cs) }
        }
        BlendMode::HardLight => {
            if cs <= 0.5 { 2.0 * cb * cs } else { 1.0 - 2.0 * (1.0 - cb) * (1.0 - cs) }
        }
        BlendMode::Difference => (cb - cs).abs(),
        BlendMode::Exclusion => cb + cs - 2.0 * cb * cs,
        BlendMode::LinearDodge => (cb + cs).min(1.0),
        BlendMode::LinearBurn => (cb + cs - 1.0).max(0.0),
        BlendMode::ColorDodge => {
            if cb == 0.0 {
                0.0
            } else if cs < 1.0 {
                (cb / (1.0 - cs)).min(1.0)
            } else {
                1.0
            }
        }
        BlendMode::ColorBurn => {
            if cb == 1.0 {
                1.0
            } else if cs > 0.0 {
                1.0 - ((1.0 - cb) / cs).min(1.0)
            } else {
                0.0
            }
        }
        BlendMode::LinearLight => (cb + 2.0 * cs - 1.0).clamp(0.0, 1.0),
        BlendMode::VividLight => {
            if cs == 0.0 {
                0.0
            } else if cs == 1.0 {
                1.0
            } else if cs <= 0.5 {
                1.0 - ((1.0 - cb) / (2.0 * cs)).min(1.0)
            } else {
                (cb / (2.0 * (1.0 - cs))).min(1.0)
            }
        }
        BlendMode::PinLight => {
            if cs <= 0.5 {
                cb.min(2.0 * cs)
            } else {
                cb.max(2.0 * cs - 1.0)
            }
        }
        BlendMode::Subtract => (cb - cs).max(0.0),
        BlendMode::Divide => {
            if cb == 0.0 {
                0.0
            } else if cs > 0.0 {
                (cb / cs).min(1.0)
            } else {
                1.0
            }
        }
        _ => cs,
    }
}

/// Pillow `SHIFTFORDIV255` helper matching `Image.alpha_composite` & `Image.paste`.
#[inline(always)]
pub fn shift_div255(v: u32) -> u8 {
    let t = v + 128;
    ((t + (t >> 8)) >> 8) as u8
}

#[inline(always)]
pub fn alpha_composite_pixel(bp: &mut [u8; 4], sp: [u8; 4]) {
    let sa_u8 = sp[3];
    if sa_u8 == 0 {
        return;
    }
    let ba_u8 = bp[3];
    if sa_u8 == 255 || ba_u8 == 0 {
        *bp = sp;
        return;
    }
    let sa = sa_u8 as u32;
    let ba = ba_u8 as u32;
    let blend = ba * (255 - sa);
    let out_a = sa * 255 + blend;
    let sa255 = sa * 255;
    let half = out_a / 2;
    bp[0] = ((sp[0] as u32 * sa255 + bp[0] as u32 * blend + half) / out_a) as u8;
    bp[1] = ((sp[1] as u32 * sa255 + bp[1] as u32 * blend + half) / out_a) as u8;
    bp[2] = ((sp[2] as u32 * sa255 + bp[2] as u32 * blend + half) / out_a) as u8;
    bp[3] = shift_div255(out_a);
}

#[inline(always)]
fn blend_pixel_inline(bp: &mut [u8; 4], sp: [u8; 4], mode: BlendMode, opaque_backdrop: bool) {
    let sa_u8 = sp[3];
    let ba_u8 = bp[3];

    if mode == BlendMode::Normal {
        alpha_composite_pixel(bp, sp);
        return;
    }

    if sa_u8 == 0 {
        if ba_u8 == 0 {
            *bp = [0, 0, 0, 0];
        }
        return;
    }
    if ba_u8 == 0 {
        *bp = sp;
        return;
    }

    // Fast path for fully opaque backdrop + multiply: matches Pillow ImageChops.multiply + alpha_composite
    if mode == BlendMode::Multiply && opaque_backdrop {
        let mr = (bp[0] as u32 * sp[0] as u32) / 255;
        let mg = (bp[1] as u32 * sp[1] as u32) / 255;
        let mb = (bp[2] as u32 * sp[2] as u32) / 255;
        if sa_u8 == 255 {
            *bp = [mr as u8, mg as u8, mb as u8, 255];
        } else {
            let sa = sa_u8 as u32;
            let inv = 255 - sa;
            bp[0] = shift_div255(mr * sa + bp[0] as u32 * inv);
            bp[1] = shift_div255(mg * sa + bp[1] as u32 * inv);
            bp[2] = shift_div255(mb * sa + bp[2] as u32 * inv);
            bp[3] = 255;
        }
        return;
    }

    const INV255: f32 = 1.0 / 255.0;
    let cb = [bp[0] as f32 * INV255, bp[1] as f32 * INV255, bp[2] as f32 * INV255];
    let ab = ba_u8 as f32 * INV255;
    let cs = [sp[0] as f32 * INV255, sp[1] as f32 * INV255, sp[2] as f32 * INV255];
    let a = sa_u8 as f32 * INV255;
    let alpha = a + ab * (1.0 - a);

    let premult = if mode == BlendMode::Multiply {
        let k1 = ab * (1.0 - a);
        let k2 = a * (1.0 - ab);
        let k3 = a * ab;
        [
            cb[0] * k1 + cs[0] * (k2 + cb[0] * k3),
            cb[1] * k1 + cs[1] * (k2 + cb[1] * k3),
            cb[2] * k1 + cs[2] * (k2 + cb[2] * k3),
        ]
    } else {
        let blended = match mode {
            BlendMode::HardMix => {
                let hm = |b8: u8, s8: u8| -> f32 {
                    let tot = b8 as u16 + s8 as u16;
                    if tot > 255 || (tot == 255 && b8 > 127) { 1.0 } else { 0.0 }
                };
                [hm(bp[0], sp[0]), hm(bp[1], sp[1]), hm(bp[2], sp[2])]
            }
            BlendMode::DarkerColor => if lum(cs) < lum(cb) { cs } else { cb },
            BlendMode::LighterColor => if lum(cs) > lum(cb) { cs } else { cb },
            BlendMode::Hue => set_lum(set_sat(cs, sat(cb)), lum(cb)),
            BlendMode::Saturation => set_lum(set_sat(cb, sat(cs)), lum(cb)),
            BlendMode::Color => set_lum(cs, lum(cb)),
            BlendMode::Luminosity => set_lum(cb, lum(cs)),
            _ => [
                blend_channel(mode, cb[0], cs[0]),
                blend_channel(mode, cb[1], cs[1]),
                blend_channel(mode, cb[2], cs[2]),
            ],
        };
        let k1 = ab * (1.0 - a);
        let k2 = a * (1.0 - ab);
        let k3 = a * ab;
        [
            cb[0] * k1 + cs[0] * k2 + blended[0] * k3,
            cb[1] * k1 + cs[1] * k2 + blended[1] * k3,
            cb[2] * k1 + cs[2] * k2 + blended[2] * k3,
        ]
    };

    if alpha > 0.0 {
        let inv_alpha = 1.0 / alpha;
        bp[0] = to_u8_even(premult[0] * inv_alpha);
        bp[1] = to_u8_even(premult[1] * inv_alpha);
        bp[2] = to_u8_even(premult[2] * inv_alpha);
        bp[3] = to_u8_even(alpha);
    } else {
        *bp = [0, 0, 0, 0];
    }
}

pub fn build_gray_gate_lut(sliders: [u8; 4]) -> [f32; 256] {
    let [bl, br, wl, wr] = sliders;
    let mut lut = [1.0f32; 256];
    for i in 0..256 {
        let g = i as f32;
        let dark = if bl == br {
            if bl == 0 || i >= br as usize { 1.0 } else { 0.0 }
        } else {
            ((g - bl as f32) / (br as f32 - bl as f32)).clamp(0.0, 1.0)
        };
        let light = if wl == wr {
            if wr == 255 || i <= wl as usize { 1.0 } else { 0.0 }
        } else {
            ((wr as f32 - g) / (wr as f32 - wl as f32)).clamp(0.0, 1.0)
        };
        lut[i] = dark.min(light);
    }
    lut
}

#[inline(always)]
fn is_backdrop_all_opaque(backdrop: &[u8]) -> bool {
    backdrop.chunks_exact(4).all(|p| p[3] == 255)
}

/// Composite `source` over `backdrop` in-place (RGBA8888, width*height*4 bytes).
pub fn composite_rgba_in_place(backdrop: &mut [u8], source: &[u8], width: usize, height: usize, mode: BlendMode) {
    composite_rgba_fused(backdrop, source, None, 255, None, width, height, mode);
}

/// Composite `source` over `backdrop` in-place with an optional mask (L8), opacity (0..255),
/// and optional underlying-gray Blend If sliders `[b0, b1, w0, w1]`, all fused in one pass.
pub fn composite_rgba_fused(
    backdrop: &mut [u8],
    source: &[u8],
    mask: Option<&[u8]>,
    opacity: u8,
    blend_if: Option<[u8; 4]>,
    width: usize,
    height: usize,
    mode: BlendMode,
) {
    if width == 0 || height == 0 || opacity == 0 {
        return;
    }
    let npix = match width.checked_mul(height) {
        Some(n) => n,
        None => return,
    };
    let expected = match npix.checked_mul(4) {
        Some(n) => n,
        None => return,
    };
    if backdrop.len() < expected || source.len() < expected {
        return;
    }
    if let Some(m) = mask {
        if m.len() < npix {
            return;
        }
    }

    let opaque_backdrop = mode == BlendMode::Multiply && is_backdrop_all_opaque(&backdrop[..expected]);
    let gate_lut = blend_if.map(build_gray_gate_lut);
    let row_bytes = width * 4;

    let process_row = |y: usize, b_row: &mut [u8]| {
        let s_row = &source[y * row_bytes..(y + 1) * row_bytes];
        let m_row = mask.map(|m| &m[y * width..(y + 1) * width]);
        for x in 0..width {
            let o = x * 4;
            let mut sa = s_row[o + 3] as u32;
            if sa == 0 {
                if mode != BlendMode::Normal && b_row[o + 3] == 0 {
                    b_row[o..o + 4].copy_from_slice(&[0, 0, 0, 0]);
                }
                continue;
            }
            if let Some(mr) = m_row {
                sa = (sa * mr[x] as u32) / 255;
                if sa == 0 {
                    if mode != BlendMode::Normal && b_row[o + 3] == 0 {
                        b_row[o..o + 4].copy_from_slice(&[0, 0, 0, 0]);
                    }
                    continue;
                }
            }
            if opacity != 255 {
                sa = ((sa as f32) * (opacity as f32) / 255.0).round_ties_even() as u32;
                if sa == 0 {
                    if mode != BlendMode::Normal && b_row[o + 3] == 0 {
                        b_row[o..o + 4].copy_from_slice(&[0, 0, 0, 0]);
                    }
                    continue;
                }
            }
            if let Some(ref gate) = gate_lut {
                let ba = b_row[o + 3];
                if ba > 0 {
                    // Exact Pillow RGB->L: (R*19595 + G*38470 + B*7471 + 32768) >> 16
                    let gray = (((b_row[o] as u32 * 19595)
                        + (b_row[o + 1] as u32 * 38470)
                        + (b_row[o + 2] as u32 * 7471)
                        + 32768)
                        >> 16)
                        .min(255) as usize;
                    let g = gate[gray];
                    let eff = if ba == 255 {
                        g
                    } else {
                        let cov = ba as f32 / 255.0;
                        1.0 - cov * (1.0 - g)
                    };
                    sa = (sa as f32 * eff).round_ties_even() as u32;
                    if sa == 0 {
                        continue;
                    }
                }
            }
            let mut b_arr = [b_row[o], b_row[o + 1], b_row[o + 2], b_row[o + 3]];
            let s_arr = [s_row[o], s_row[o + 1], s_row[o + 2], sa as u8];
            blend_pixel_inline(&mut b_arr, s_arr, mode, opaque_backdrop);
            b_row[o..o + 4].copy_from_slice(&b_arr);
        }
    };

    if crate::use_rayon() && npix >= 65_536 {
        backdrop[..expected]
            .par_chunks_exact_mut(row_bytes)
            .enumerate()
            .for_each(|(y, b_row)| process_row(y, b_row));
    } else {
        for (y, b_row) in backdrop[..expected].chunks_exact_mut(row_bytes).enumerate() {
            process_row(y, b_row);
        }
    }
}

/// Composite a rectangular sub-region `(rw x rh)` from `source` (stride `src_w`) at `(sx0, sy0)`
/// directly onto `backdrop` (stride `dst_w`) at `(dx0, dy0)` without any temporary copy.
pub fn composite_rgba_subrect(
    backdrop: &mut [u8],
    dst_w: usize,
    dst_h: usize,
    dx0: usize,
    dy0: usize,
    source: &[u8],
    src_w: usize,
    src_h: usize,
    sx0: usize,
    sy0: usize,
    rw: usize,
    rh: usize,
    opacity: u8,
    blend_if: Option<[u8; 4]>,
    mode: BlendMode,
) {
    if rw == 0 || rh == 0 || opacity == 0 {
        return;
    }
    if dx0.saturating_add(rw) > dst_w
        || dy0.saturating_add(rh) > dst_h
        || sx0.saturating_add(rw) > src_w
        || sy0.saturating_add(rh) > src_h
    {
        return;
    }
    let dst_row_bytes = dst_w * 4;
    let src_row_bytes = src_w * 4;
    if backdrop.len() < dst_h * dst_row_bytes || source.len() < src_h * src_row_bytes {
        return;
    }

    let gate_lut = blend_if.map(build_gray_gate_lut);
    let npix = rw * rh;

    let process_row = |ry: usize, b_row: &mut [u8]| {
        let s_row = &source[(sy0 + ry) * src_row_bytes + sx0 * 4..(sy0 + ry) * src_row_bytes + (sx0 + rw) * 4];
        let b_slice = &mut b_row[dx0 * 4..(dx0 + rw) * 4];
        for x in 0..rw {
            let o = x * 4;
            let mut sa = s_row[o + 3] as u32;
            if sa == 0 {
                continue;
            }
            if opacity != 255 {
                sa = ((sa as f32) * (opacity as f32) / 255.0).round_ties_even() as u32;
                if sa == 0 {
                    continue;
                }
            }
            if let Some(ref gate) = gate_lut {
                let ba = b_slice[o + 3];
                if ba > 0 {
                    let gray = (((b_slice[o] as u32 * 19595)
                        + (b_slice[o + 1] as u32 * 38470)
                        + (b_slice[o + 2] as u32 * 7471)
                        + 32768)
                        >> 16)
                        .min(255) as usize;
                    let g = gate[gray];
                    let eff = if ba == 255 {
                        g
                    } else {
                        let cov = ba as f32 / 255.0;
                        1.0 - cov * (1.0 - g)
                    };
                    sa = (sa as f32 * eff).round_ties_even() as u32;
                    if sa == 0 {
                        continue;
                    }
                }
            }
            let mut b_arr = [b_slice[o], b_slice[o + 1], b_slice[o + 2], b_slice[o + 3]];
            let s_arr = [s_row[o], s_row[o + 1], s_row[o + 2], sa as u8];
            let opaque_b = mode == BlendMode::Multiply && b_arr[3] == 255;
            blend_pixel_inline(&mut b_arr, s_arr, mode, opaque_b);
            b_slice[o..o + 4].copy_from_slice(&b_arr);
        }
    };

    let dst_sub = &mut backdrop[dy0 * dst_row_bytes..(dy0 + rh) * dst_row_bytes];
    if crate::use_rayon() && npix >= 65_536 {
        dst_sub
            .par_chunks_exact_mut(dst_row_bytes)
            .enumerate()
            .for_each(|(ry, b_row)| process_row(ry, b_row));
    } else {
        for (ry, b_row) in dst_sub.chunks_exact_mut(dst_row_bytes).enumerate() {
            process_row(ry, b_row);
        }
    }
}

/// Non-isolated pass-through group interpolation in premultiplied RGBA.
pub fn blend_pass_through_in_place(
    backdrop: &mut [u8],
    after: &[u8],
    mask: Option<&[u8]>,
    opacity: u8,
    width: usize,
    height: usize,
) {
    if width == 0 || height == 0 || opacity == 0 {
        return;
    }
    let npix = match width.checked_mul(height) {
        Some(n) => n,
        None => return,
    };
    let expected = match npix.checked_mul(4) {
        Some(n) => n,
        None => return,
    };
    if backdrop.len() < expected || after.len() < expected {
        return;
    }
    if let Some(m) = mask {
        if m.len() < npix {
            return;
        }
    }
    if mask.is_none() && opacity == 255 {
        backdrop[..expected].copy_from_slice(&after[..expected]);
        return;
    }
    let op_scale = opacity as f32 / 255.0;
    let row_bytes = width * 4;

    let process_row = |y: usize, b_row: &mut [u8]| {
        let a_row = &after[y * row_bytes..(y + 1) * row_bytes];
        let m_row = mask.map(|m| &m[y * width..(y + 1) * width]);
        for x in 0..width {
            let w = match m_row {
                Some(mr) => {
                    let mv = mr[x];
                    if mv == 0 {
                        continue;
                    }
                    (mv as f32 / 255.0) * op_scale
                }
                None => op_scale,
            };
            let o = x * 4;
            const INV255: f32 = 1.0 / 255.0;
            let ab = b_row[o + 3] as f32 * INV255;
            let aa = a_row[o + 3] as f32 * INV255;
            let alpha = (1.0 - w) * ab + w * aa;
            if alpha > 0.0 {
                let inv_a = 1.0 / alpha;
                let wb = (1.0 - w) * ab;
                let wa = w * aa;
                for c in 0..3 {
                    let p = wb * (b_row[o + c] as f32 * INV255) + wa * (a_row[o + c] as f32 * INV255);
                    b_row[o + c] = to_u8_even(p * inv_a);
                }
                b_row[o + 3] = to_u8_even(alpha);
            } else {
                b_row[o..o + 4].copy_from_slice(&[0, 0, 0, 0]);
            }
        }
    };

    if crate::use_rayon() && npix >= 65_536 {
        backdrop[..expected]
            .par_chunks_exact_mut(row_bytes)
            .enumerate()
            .for_each(|(y, b_row)| process_row(y, b_row));
    } else {
        for (y, b_row) in backdrop[..expected].chunks_exact_mut(row_bytes).enumerate() {
            process_row(y, b_row);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_all_26_blend_modes_named_and_valid() {
        let names = [
            "normal", "multiply", "screen", "soft_light", "darken", "lighten",
            "overlay", "hard_light", "difference", "exclusion", "linear_dodge",
            "linear_burn", "color_dodge", "color_burn", "linear_light",
            "vivid_light", "pin_light", "hard_mix", "subtract", "divide",
            "darker_color", "lighter_color", "hue", "saturation", "color", "luminosity",
        ];
        assert_eq!(names.len(), 26);
        for name in names {
            let mode = BlendMode::from_name(name).expect(name);
            let mut b = [100, 150, 200, 255];
            let s = [180, 60, 120, 180];
            composite_rgba_in_place(&mut b, &s, 1, 1, mode);
            assert_eq!(b[3], 255);
        }
    }

    #[test]
    fn test_hard_mix_vivid_light_divide_boundaries() {
        let mut b = [127, 128, 100, 255];
        composite_rgba_in_place(&mut b, &[128, 127, 155, 255], 1, 1, BlendMode::HardMix);
        assert_eq!(b, [0, 255, 0, 255]);

        let mut b2 = [255, 0, 100, 255];
        composite_rgba_in_place(&mut b2, &[0, 255, 155, 255], 1, 1, BlendMode::VividLight);
        assert_eq!(b2, [0, 255, 128, 255]);

        let mut b3 = [0, 10, 100, 255];
        composite_rgba_in_place(&mut b3, &[0, 0, 200, 255], 1, 1, BlendMode::Divide);
        assert_eq!(b3, [0, 255, 128, 255]);
    }

    #[test]
    fn test_pass_through_group_mask_and_opacity() {
        let mut back = [200, 100, 50, 255, 200, 100, 50, 255];
        let after = [100, 50, 25, 255, 100, 50, 25, 255];
        let mask = [255u8, 0u8];
        blend_pass_through_in_place(&mut back, &after, Some(&mask), 255, 2, 1);
        assert_eq!(&back[0..4], &[100, 50, 25, 255]);
        assert_eq!(&back[4..8], &[200, 100, 50, 255]);
    }
}
