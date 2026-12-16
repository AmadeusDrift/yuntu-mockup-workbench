//! Full scene compositor executing a preloaded `LoadedTemplate` scene with
//! JSON render parameters into RGBA or white-flattened RGB output.
//! Supports both legacy one-shot raw RGBA (`render_scene`) and cross-scene
//! cached `ArtworkSession` (`render_scene_prepared`), ClipStack tight ROI
//! rendering (including Slot children), and lazy target-size prescale caching.

use crate::artwork::ArtworkSession;
use crate::blend::{
    blend_pass_through_in_place, composite_rgba_fused, composite_rgba_in_place,
    composite_rgba_subrect, BlendMode,
};
use crate::codec::{GrayBuf, RgbaBuf};
use crate::fit::{
    adjust_brightness_in_place, alpha_bbox, crop_rgba, fit_image, flatten_rgba_to_rgb_white,
    placed_artwork_sample, resize_canvas_contain_rgba, trim_alpha_rgba,
};
use crate::template::{
    ClipBase, CompiledOp, CroppedClipBase, CroppedRgba, LoadedTemplate, PreparedStatic,
    ScaledSceneData,
};
use crate::transform::{
    add_drop_shadow_in_place, compose_perspective_affine, project_perspective_rgba,
    project_perspective_rgba_roi, transform_affine_rgba,
};
use serde::Deserialize;
use std::collections::HashMap;
use std::sync::Arc;

#[derive(Deserialize, Debug)]
pub struct RenderParams {
    #[serde(default = "default_fit")]
    pub fit: String,
    #[serde(default = "default_fit_policy")]
    pub fit_policy: u8,
    #[serde(default = "default_orientation")]
    pub orientation: String,
    #[serde(default)]
    pub rotation: f64,
    #[serde(default = "default_scale")]
    pub scale: f64,
    #[serde(default)]
    pub offset_x: f64,
    #[serde(default)]
    pub offset_y: f64,
    #[serde(default)]
    pub trim: bool,
    #[serde(default)]
    pub brightness: i32,
    #[serde(default)]
    pub target_width: usize,
    #[serde(default)]
    pub target_height: usize,
    #[serde(default = "default_format")]
    pub output_format: String,
    #[serde(default = "default_true")]
    pub normal_print_blend: bool,
    pub allow_placement_overflow: Option<bool>,
    #[serde(default = "default_performance_mode")]
    pub performance_mode: String,
    #[serde(default)]
    pub inner_parallel: Option<bool>,
    #[serde(default)]
    pub disable_clip_roi: bool,
    #[serde(default)]
    pub disable_prescale: bool,
}

fn default_fit() -> String { "auto".to_string() }
fn default_fit_policy() -> u8 { 2 }
fn default_orientation() -> String { "original".to_string() }
fn default_scale() -> f64 { 100.0 }
fn default_format() -> String { "rgba".to_string() }
fn default_true() -> bool { true }
fn default_performance_mode() -> String { "balanced".to_string() }

pub struct RenderOutput {
    pub width: usize,
    pub height: usize,
    pub channels: usize,
    pub data: Vec<u8>,
}

#[derive(Copy, Clone)]
enum ArtworkInput<'a> {
    None,
    Raw(&'a RgbaBuf),
    Prepared(&'a ArtworkSession),
}

#[derive(Copy, Clone)]
struct SceneAssets<'a> {
    version: u32,
    workbench: bool,
    rgba_assets: &'a HashMap<String, RgbaBuf>,
    mask_assets: &'a HashMap<String, GrayBuf>,
    prepared_statics: &'a [PreparedStatic],
    clip_bases: &'a [Option<CroppedClipBase>],
}

impl<'a> SceneAssets<'a> {
    fn from_template(tpl: &'a LoadedTemplate) -> Self {
        Self {
            version: tpl.version,
            workbench: tpl.workbench,
            rgba_assets: &tpl.rgba_assets,
            mask_assets: &tpl.mask_assets,
            prepared_statics: &tpl.prepared_statics,
            clip_bases: &tpl.clip_bases,
        }
    }

    fn from_scaled(tpl: &'a LoadedTemplate, scaled: &'a ScaledSceneData) -> Self {
        Self {
            version: tpl.version,
            workbench: tpl.workbench,
            rgba_assets: &scaled.rgba_assets,
            mask_assets: &scaled.mask_assets,
            prepared_statics: &scaled.prepared_statics,
            clip_bases: &scaled.clip_bases,
        }
    }
}

fn crop_gray(src: &[u8], sw: usize, region: [usize; 4]) -> Vec<u8> {
    let [x0, y0, x1, y1] = region;
    let cw = x1 - x0;
    let ch = y1 - y0;
    let mut out = vec![0u8; cw * ch];
    for y in 0..ch {
        let s = (y0 + y) * sw + x0;
        let d = y * cw;
        out[d..d + cw].copy_from_slice(&src[s..s + cw]);
    }
    out
}

#[inline]
fn composite_cropped_onto_canvas(
    canvas: &mut [u8],
    local_w: usize,
    local_h: usize,
    region: Option<[usize; 4]>,
    cropped: &CroppedRgba,
    mode: BlendMode,
    blend_if: Option<[u8; 4]>,
) {
    let [cx0, cy0, cx1, cy1] = region.unwrap_or([0, 0, local_w, local_h]);
    let [sx0, sy0, sx1, sy1] = cropped.bbox;
    let ix0 = cx0.max(sx0);
    let iy0 = cy0.max(sy0);
    let ix1 = cx1.min(sx1);
    let iy1 = cy1.min(sy1);
    if ix0 >= ix1 || iy0 >= iy1 {
        return;
    }
    let src_w = sx1 - sx0;
    let src_h = sy1 - sy0;
    composite_rgba_subrect(
        canvas,
        local_w,
        local_h,
        ix0 - cx0,
        iy0 - cy0,
        &cropped.data,
        src_w,
        src_h,
        ix0 - sx0,
        iy0 - sy0,
        ix1 - ix0,
        iy1 - iy0,
        255,
        blend_if,
        mode,
    );
}

fn apply_mask_roi_in_place(patch: &mut [u8], mask_data: &[u8], scene_w: usize, reg: [usize; 4]) {
    let [rx0, ry0, rx1, ry1] = reg;
    let rw = rx1 - rx0;
    let rh = ry1 - ry0;
    for y in 0..rh {
        let m_row = &mask_data[(ry0 + y) * scene_w + rx0..(ry0 + y) * scene_w + rx1];
        let p_row = &mut patch[y * rw * 4..(y + 1) * rw * 4];
        for x in 0..rw {
            let o = x * 4 + 3;
            p_row[o] = ((p_row[o] as u32 * m_row[x] as u32) / 255) as u8;
        }
    }
}

fn compose_ops(
    assets: SceneAssets<'_>,
    ops: &[CompiledOp],
    scene_w: usize,
    scene_h: usize,
    artwork: ArtworkInput<'_>,
    params: &RenderParams,
    allow_overflow: bool,
    fitted_cache: &mut HashMap<(usize, usize), RgbaBuf>,
    initial: Option<Vec<u8>>,
    region: Option<[usize; 4]>,
) -> Result<Vec<u8>, String> {
    let [cx0, cy0, cx1, cy1] = region.unwrap_or([0, 0, scene_w, scene_h]);
    let local_w = cx1 - cx0;
    let local_h = cy1 - cy0;

    // Fast path: if canvas starts empty and op #0 is a full-canvas Normal static layer
    // with no shadow or blend_if, initialize canvas via direct memcpy instead of zero+blend.
    let mut start_idx = 0usize;
    let mut canvas = match initial {
        Some(v) => v,
        None => {
            if region.is_none() {
                if let Some(CompiledOp::Static {
                    prepared_idx,
                    blend: BlendMode::Normal,
                    blend_if: None,
                    has_shadow: false,
                }) = ops.first()
                {
                    let prep = &assets.prepared_statics[*prepared_idx];
                    if prep.shadow.is_none() {
                        if let Some(ref layer) = prep.layer {
                            if layer.bbox == [0, 0, local_w, local_h] {
                                start_idx = 1;
                                layer.data.clone()
                            } else {
                                vec![0u8; local_w * local_h * 4]
                            }
                        } else {
                            start_idx = 1;
                            vec![0u8; local_w * local_h * 4]
                        }
                    } else {
                        vec![0u8; local_w * local_h * 4]
                    }
                } else {
                    vec![0u8; local_w * local_h * 4]
                }
            } else {
                vec![0u8; local_w * local_h * 4]
            }
        }
    };

    let placed = (params.scale - 100.0).abs() > 1e-9
        || params.offset_x.abs() > 1e-9
        || params.offset_y.abs() > 1e-9;

    for op in &ops[start_idx..] {
        match op {
            CompiledOp::Unsupported(reason) => {
                return Err(format!("unsupported scene op: {reason}"));
            }
            CompiledOp::Static { prepared_idx, blend, blend_if, .. } => {
                let prep = &assets.prepared_statics[*prepared_idx];
                if let Some(ref sh) = prep.shadow {
                    composite_cropped_onto_canvas(
                        &mut canvas,
                        local_w,
                        local_h,
                        region,
                        sh,
                        BlendMode::Normal,
                        None,
                    );
                }
                if let Some(ref layer) = prep.layer {
                    composite_cropped_onto_canvas(
                        &mut canvas,
                        local_w,
                        local_h,
                        region,
                        layer,
                        *blend,
                        *blend_if,
                    );
                }
            }
            CompiledOp::Group { ops: child_ops, mask, shadow, opacity, blend, pass_through, blend_if } => {
                if *pass_through {
                    if *opacity == 0 {
                        continue;
                    }
                    let after = compose_ops(
                        assets,
                        child_ops,
                        scene_w,
                        scene_h,
                        artwork,
                        params,
                        allow_overflow,
                        fitted_cache,
                        Some(canvas.clone()),
                        region,
                    )?;
                    let mask_cropped;
                    let mask_slice = match mask {
                        Some(name) => {
                            let m = assets.mask_assets.get(name).ok_or("group mask missing")?;
                            if let Some(reg) = region {
                                mask_cropped = crop_gray(&m.data, m.w, reg);
                                Some(mask_cropped.as_slice())
                            } else {
                                Some(m.data.as_slice())
                            }
                        }
                        None => None,
                    };
                    blend_pass_through_in_place(&mut canvas, &after, mask_slice, *opacity, local_w, local_h);
                    continue;
                }
                if shadow.is_none() && region.is_some() {
                    let reg = region.unwrap();
                    let mut layer = compose_ops(
                        assets,
                        child_ops,
                        scene_w,
                        scene_h,
                        artwork,
                        params,
                        allow_overflow,
                        fitted_cache,
                        None,
                        Some(reg),
                    )?;
                    if let Some(name) = mask {
                        let m = assets.mask_assets.get(name).ok_or("group mask missing")?;
                        apply_mask_roi_in_place(&mut layer, &m.data, scene_w, reg);
                    }
                    composite_rgba_fused(&mut canvas, &layer, None, *opacity, *blend_if, local_w, local_h, *blend);
                    continue;
                }
                let mut layer = compose_ops(
                    assets,
                    child_ops,
                    scene_w,
                    scene_h,
                    artwork,
                    params,
                    allow_overflow,
                    fitted_cache,
                    None,
                    None,
                )?;
                if let Some(name) = mask {
                    let m = assets.mask_assets.get(name).ok_or("group mask missing")?;
                    for i in 0..(scene_w * scene_h) {
                        let o = i * 4 + 3;
                        layer[o] = ((layer[o] as u32 * m.data[i] as u32) / 255) as u8;
                    }
                }
                if let Some(sh) = shadow {
                    let eff_op = sh.opacity * (*opacity as f64) / 255.0;
                    add_drop_shadow_in_place(&mut canvas, &layer, scene_w, scene_h, sh.dx, sh.dy, sh.blur, sh.spread, eff_op, sh.color);
                }
                composite_rgba_fused(&mut canvas, &layer, None, *opacity, *blend_if, scene_w, scene_h, *blend);
            }
            CompiledOp::ClipStack {
                base,
                ops: child_ops,
                mask,
                shadow,
                opacity,
                blend,
                blend_if,
                is_slot_base,
                local_eligible,
            } => {
                let eff_blend = if params.normal_print_blend && *is_slot_base {
                    BlendMode::Normal
                } else {
                    *blend
                };
                let use_local = assets.version >= 4 && *local_eligible && !params.disable_clip_roi;

                // Fast tight-ROI path for static ClipStack bases (zero full-canvas allocs!).
                if use_local {
                    if let ClipBase::StaticAsset { cropped_idx, .. } = base {
                        let Some(cb) = assets.clip_bases.get(*cropped_idx).and_then(|c| c.as_ref()) else {
                            continue;
                        };
                        let Some(reg) = intersect_bbox(cb.bbox, Some([cx0, cy0, cx1, cy1])) else {
                            continue;
                        };
                        let [rx0, ry0, rx1, ry1] = reg;
                        let rw = rx1 - rx0;
                        let rh = ry1 - ry0;
                        let (plane, base_a_owned);
                        let base_a: &[u8] = if reg == cb.bbox {
                            plane = cb.rgb_opaque.clone();
                            &cb.alpha
                        } else {
                            let [bx0, by0, bx1, _] = cb.bbox;
                            let bw = bx1 - bx0;
                            let mut sub_rgb = vec![0u8; rw * rh * 4];
                            let mut sub_a = vec![0u8; rw * rh];
                            for y in 0..rh {
                                let sy = (ry0 - by0) + y;
                                let sx = rx0 - bx0;
                                sub_rgb[y * rw * 4..(y + 1) * rw * 4].copy_from_slice(
                                    &cb.rgb_opaque[(sy * bw + sx) * 4..(sy * bw + sx + rw) * 4],
                                );
                                sub_a[y * rw..(y + 1) * rw]
                                    .copy_from_slice(&cb.alpha[sy * bw + sx..sy * bw + sx + rw]);
                            }
                            plane = sub_rgb;
                            base_a_owned = sub_a;
                            &base_a_owned
                        };
                        let mut patch = compose_ops(
                            assets,
                            child_ops,
                            scene_w,
                            scene_h,
                            artwork,
                            params,
                            allow_overflow,
                            fitted_cache,
                            Some(plane),
                            Some(reg),
                        )?;
                        for i in 0..(rw * rh) {
                            patch[i * 4 + 3] = base_a[i];
                        }
                        if let Some(name) = mask {
                            let m = assets.mask_assets.get(name).ok_or("clipstack mask missing")?;
                            apply_mask_roi_in_place(&mut patch, &m.data, scene_w, reg);
                        }
                        if let Some(sh) = shadow {
                            let mut full = vec![0u8; scene_w * scene_h * 4];
                            for y in 0..rh {
                                let s = y * rw * 4;
                                let d = ((ry0 + y) * scene_w + rx0) * 4;
                                full[d..d + rw * 4].copy_from_slice(&patch[s..s + rw * 4]);
                            }
                            let eff_op = sh.opacity * (*opacity as f64) / 255.0;
                            add_drop_shadow_in_place(&mut canvas, &full, scene_w, scene_h, sh.dx, sh.dy, sh.blur, sh.spread, eff_op, sh.color);
                        }
                        composite_rgba_subrect(
                            &mut canvas,
                            local_w,
                            local_h,
                            rx0 - cx0,
                            ry0 - cy0,
                            &patch,
                            rw,
                            rh,
                            0,
                            0,
                            rw,
                            rh,
                            *opacity,
                            *blend_if,
                            eff_blend,
                        );
                        continue;
                    }
                }

                let base_rgba = match base {
                    ClipBase::StaticAsset { asset, .. } => {
                        assets.rgba_assets.get(asset).ok_or("clipstack base missing")?.data.clone()
                    }
                    ClipBase::DynamicOp(base_op) => compose_ops(
                        assets,
                        std::slice::from_ref(base_op.as_ref()),
                        scene_w,
                        scene_h,
                        artwork,
                        params,
                        allow_overflow,
                        fitted_cache,
                        None,
                        None,
                    )?,
                };
                let bounds = alpha_bbox(&base_rgba, scene_w, scene_h).map(|(x0, y0, x1, y1, _)| [x0, y0, x1, y1]);
                let Some(b_rect) = bounds else {
                    continue;
                };

                if use_local {
                    let Some(reg) = intersect_bbox(b_rect, Some([cx0, cy0, cx1, cy1])) else {
                        continue;
                    };
                    let [rx0, ry0, rx1, ry1] = reg;
                    let rw = rx1 - rx0;
                    let rh = ry1 - ry0;
                    let mut plane = crop_rgba(&base_rgba, scene_w, rx0, ry0, rx1, ry1).data;
                    let mut base_a = vec![0u8; rw * rh];
                    for i in 0..(rw * rh) {
                        base_a[i] = plane[i * 4 + 3];
                        plane[i * 4 + 3] = 255;
                    }
                    let mut patch = compose_ops(
                        assets,
                        child_ops,
                        scene_w,
                        scene_h,
                        artwork,
                        params,
                        allow_overflow,
                        fitted_cache,
                        Some(plane),
                        Some(reg),
                    )?;
                    for i in 0..(rw * rh) {
                        patch[i * 4 + 3] = base_a[i];
                    }
                    if let Some(name) = mask {
                        let m = assets.mask_assets.get(name).ok_or("clipstack mask missing")?;
                        apply_mask_roi_in_place(&mut patch, &m.data, scene_w, reg);
                    }
                    if let Some(sh) = shadow {
                        let mut full = vec![0u8; scene_w * scene_h * 4];
                        for y in 0..rh {
                            let s = y * rw * 4;
                            let d = ((ry0 + y) * scene_w + rx0) * 4;
                            full[d..d + rw * 4].copy_from_slice(&patch[s..s + rw * 4]);
                        }
                        let eff_op = sh.opacity * (*opacity as f64) / 255.0;
                        add_drop_shadow_in_place(&mut canvas, &full, scene_w, scene_h, sh.dx, sh.dy, sh.blur, sh.spread, eff_op, sh.color);
                    }
                    composite_rgba_subrect(
                        &mut canvas,
                        local_w,
                        local_h,
                        rx0 - cx0,
                        ry0 - cy0,
                        &patch,
                        rw,
                        rh,
                        0,
                        0,
                        rw,
                        rh,
                        *opacity,
                        *blend_if,
                        eff_blend,
                    );
                    continue;
                }

                // Full-canvas fallback (version <= 3, non-local child ops, or disable_clip_roi).
                let npix = scene_w * scene_h;
                let mut plane = base_rgba;
                let mut base_a = vec![0u8; npix];
                for i in 0..npix {
                    base_a[i] = plane[i * 4 + 3];
                    plane[i * 4 + 3] = 255;
                }
                let mut layer = if assets.version <= 3 && matches!(base, ClipBase::StaticAsset { .. }) {
                    let inner = compose_ops(
                        assets,
                        child_ops,
                        scene_w,
                        scene_h,
                        artwork,
                        params,
                        allow_overflow,
                        fitted_cache,
                        None,
                        None,
                    )?;
                    composite_rgba_in_place(&mut plane, &inner, scene_w, scene_h, BlendMode::Normal);
                    plane
                } else {
                    compose_ops(
                        assets,
                        child_ops,
                        scene_w,
                        scene_h,
                        artwork,
                        params,
                        allow_overflow,
                        fitted_cache,
                        Some(plane),
                        None,
                    )?
                };
                for i in 0..npix {
                    layer[i * 4 + 3] = base_a[i];
                }
                if let Some(name) = mask {
                    let m = assets.mask_assets.get(name).ok_or("clipstack mask missing")?;
                    for i in 0..npix {
                        let o = i * 4 + 3;
                        layer[o] = ((layer[o] as u32 * m.data[i] as u32) / 255) as u8;
                    }
                }
                if let Some(sh) = shadow {
                    let eff_op = sh.opacity * (*opacity as f64) / 255.0;
                    add_drop_shadow_in_place(&mut canvas, &layer, scene_w, scene_h, sh.dx, sh.dy, sh.blur, sh.spread, eff_op, sh.color);
                }
                let [bx0, by0, bx1, by1] = b_rect;
                composite_rgba_subrect(
                    &mut canvas,
                    scene_w,
                    scene_h,
                    bx0,
                    by0,
                    &layer,
                    scene_w,
                    scene_h,
                    bx0,
                    by0,
                    bx1 - bx0,
                    by1 - by0,
                    *opacity,
                    *blend_if,
                    eff_blend,
                );
            }
            CompiledOp::Slot {
                native_size,
                fit_reference_size,
                preview_native_size,
                coeff,
                quad_bbox,
                mask,
                shadow,
                opacity,
                blend,
                blend_if,
                rgb_lut,
                ..
            } => {
                let stage = (native_size[0], native_size[1]);
                let mask_ref = match mask {
                    Some(name) => Some(assets.mask_assets.get(name).ok_or("slot mask missing")?),
                    None => None,
                };
                let eff_blend = if params.normal_print_blend {
                    BlendMode::Normal
                } else {
                    *blend
                };

                // Helper data computed before projection
                if placed || preview_native_size.is_some() {
                    let orig_stage = preview_native_size
                        .or(*fit_reference_size)
                        .map(|s| (s[0], s[1]))
                        .unwrap_or(stage);
                    let sample_arc;
                    let sample = match artwork {
                        ArtworkInput::Prepared(sess) => {
                            sample_arc = sess.get_placed_sample(
                                stage,
                                orig_stage,
                                &params.fit,
                                (params.scale, params.offset_x, params.offset_y),
                                params.fit_policy,
                                &params.orientation,
                                params.rotation,
                            )?;
                            sample_arc.as_ref()
                        }
                        ArtworkInput::Raw(art) => {
                            sample_arc = Arc::new(placed_artwork_sample(
                                &art.data,
                                art.w,
                                art.h,
                                stage,
                                &params.fit,
                                (params.scale, params.offset_x, params.offset_y),
                                params.fit_policy,
                                &params.orientation,
                                params.rotation,
                                orig_stage,
                            )?);
                            sample_arc.as_ref()
                        }
                        ArtworkInput::None => return Err("slot requires artwork image".to_string()),
                    };

                    if allow_overflow && placed && sample.overflow && sample.mode == "contain" && mask_ref.is_none() {
                        let composed = compose_perspective_affine(*coeff, sample.matrix);
                        if shadow.is_none() {
                            let mut patch = vec![0u8; local_w * local_h * 4];
                            project_perspective_rgba_roi(
                                &sample.image.data,
                                sample.image.w,
                                sample.image.h,
                                &mut patch,
                                scene_w,
                                scene_h,
                                [cx0, cy0, cx1, cy1],
                                composed,
                                None,
                                rgb_lut.as_ref(),
                                255,
                            );
                            composite_rgba_fused(
                                &mut canvas,
                                &patch,
                                None,
                                *opacity,
                                *blend_if,
                                local_w,
                                local_h,
                                eff_blend,
                            );
                        } else {
                            let mut layer = vec![0u8; scene_w * scene_h * 4];
                            project_perspective_rgba(
                                &sample.image.data,
                                sample.image.w,
                                sample.image.h,
                                &mut layer,
                                scene_w,
                                scene_h,
                                composed,
                                None,
                                None,
                                rgb_lut.as_ref(),
                                255,
                            );
                            if let Some(sh) = shadow {
                                let eff_op = sh.opacity * (*opacity as f64) / 255.0;
                                add_drop_shadow_in_place(&mut canvas, &layer, scene_w, scene_h, sh.dx, sh.dy, sh.blur, sh.spread, eff_op, sh.color);
                            }
                            composite_rgba_fused(&mut canvas, &layer, None, *opacity, *blend_if, scene_w, scene_h, eff_blend);
                        }
                    } else {
                        let slot_bbox = intersect_bbox(*quad_bbox, mask_ref.and_then(|m| m.bbox));
                        let roi_bbox = slot_bbox.and_then(|bb| intersect_bbox(bb, Some([cx0, cy0, cx1, cy1])));
                        let Some([bx0, by0, bx1, by1]) = roi_bbox else {
                            continue;
                        };
                        let white = sample.mode == "contain" && !(assets.workbench || sample.preserve_alpha);
                        let stage_arc;
                        let stage_vec;
                        let fitted_slice: &[u8] = match artwork {
                            ArtworkInput::Prepared(sess) => {
                                stage_arc = sess.get_placed_stage(
                                    stage,
                                    orig_stage,
                                    &params.fit,
                                    (params.scale, params.offset_x, params.offset_y),
                                    params.fit_policy,
                                    &params.orientation,
                                    params.rotation,
                                    white,
                                    sample,
                                );
                                &stage_arc.data
                            }
                            ArtworkInput::Raw(_) => {
                                let fill = if white { [255, 255, 255, 255] } else { [0, 0, 0, 0] };
                                stage_vec = transform_affine_rgba(
                                    &sample.image.data,
                                    sample.image.w,
                                    sample.image.h,
                                    stage.0,
                                    stage.1,
                                    sample.matrix,
                                    fill,
                                );
                                &stage_vec
                            }
                            ArtworkInput::None => return Err("slot requires artwork image".to_string()),
                        };
                        if shadow.is_none() {
                            let bw = bx1 - bx0;
                            let bh = by1 - by0;
                            let mut patch = vec![0u8; bw * bh * 4];
                            project_perspective_rgba_roi(
                                fitted_slice,
                                stage.0,
                                stage.1,
                                &mut patch,
                                scene_w,
                                scene_h,
                                [bx0, by0, bx1, by1],
                                *coeff,
                                mask_ref.map(|m| m.data.as_slice()),
                                rgb_lut.as_ref(),
                                255,
                            );
                            composite_rgba_subrect(
                                &mut canvas,
                                local_w,
                                local_h,
                                bx0 - cx0,
                                by0 - cy0,
                                &patch,
                                bw,
                                bh,
                                0,
                                0,
                                bw,
                                bh,
                                *opacity,
                                *blend_if,
                                eff_blend,
                            );
                        } else {
                            let mut layer = vec![0u8; scene_w * scene_h * 4];
                            project_perspective_rgba(
                                fitted_slice,
                                stage.0,
                                stage.1,
                                &mut layer,
                                scene_w,
                                scene_h,
                                *coeff,
                                Some([bx0, by0, bx1, by1]),
                                mask_ref.map(|m| m.data.as_slice()),
                                rgb_lut.as_ref(),
                                255,
                            );
                            if let Some(sh) = shadow {
                                let eff_op = sh.opacity * (*opacity as f64) / 255.0;
                                add_drop_shadow_in_place(&mut canvas, &layer, scene_w, scene_h, sh.dx, sh.dy, sh.blur, sh.spread, eff_op, sh.color);
                            }
                            composite_rgba_subrect(
                                &mut canvas,
                                scene_w,
                                scene_h,
                                bx0,
                                by0,
                                &layer,
                                scene_w,
                                scene_h,
                                bx0,
                                by0,
                                bx1 - bx0,
                                by1 - by0,
                                *opacity,
                                *blend_if,
                                eff_blend,
                            );
                        }
                    }
                } else {
                    let slot_bbox = intersect_bbox(*quad_bbox, mask_ref.and_then(|m| m.bbox));
                    let roi_bbox = slot_bbox.and_then(|bb| intersect_bbox(bb, Some([cx0, cy0, cx1, cy1])));
                    let Some([bx0, by0, bx1, by1]) = roi_bbox else {
                        continue;
                    };
                    let fitted_arc;
                    let fitted: &RgbaBuf = match artwork {
                        ArtworkInput::Prepared(sess) => {
                            fitted_arc = sess.get_fitted(
                                stage.0,
                                stage.1,
                                &params.fit,
                                assets.workbench,
                                params.fit_policy,
                                &params.orientation,
                                params.rotation,
                            )?;
                            fitted_arc.as_ref()
                        }
                        ArtworkInput::Raw(art) => {
                            if !fitted_cache.contains_key(&stage) {
                                let f = fit_image(
                                    &art.data,
                                    art.w,
                                    art.h,
                                    stage.0,
                                    stage.1,
                                    &params.fit,
                                    assets.workbench,
                                    params.fit_policy,
                                    &params.orientation,
                                    params.rotation,
                                )?;
                                fitted_cache.insert(stage, f);
                            }
                            &fitted_cache[&stage]
                        }
                        ArtworkInput::None => return Err("slot requires artwork image".to_string()),
                    };

                    if shadow.is_none() {
                        let bw = bx1 - bx0;
                        let bh = by1 - by0;
                        let mut patch = vec![0u8; bw * bh * 4];
                        project_perspective_rgba_roi(
                            &fitted.data,
                            fitted.w,
                            fitted.h,
                            &mut patch,
                            scene_w,
                            scene_h,
                            [bx0, by0, bx1, by1],
                            *coeff,
                            mask_ref.map(|m| m.data.as_slice()),
                            rgb_lut.as_ref(),
                            255,
                        );
                        composite_rgba_subrect(
                            &mut canvas,
                            local_w,
                            local_h,
                            bx0 - cx0,
                            by0 - cy0,
                            &patch,
                            bw,
                            bh,
                            0,
                            0,
                            bw,
                            bh,
                            *opacity,
                            *blend_if,
                            eff_blend,
                        );
                    } else {
                        let mut layer = vec![0u8; scene_w * scene_h * 4];
                        project_perspective_rgba(
                            &fitted.data,
                            fitted.w,
                            fitted.h,
                            &mut layer,
                            scene_w,
                            scene_h,
                            *coeff,
                            Some([bx0, by0, bx1, by1]),
                            mask_ref.map(|m| m.data.as_slice()),
                            rgb_lut.as_ref(),
                            255,
                        );
                        if let Some(sh) = shadow {
                            let eff_op = sh.opacity * (*opacity as f64) / 255.0;
                            add_drop_shadow_in_place(&mut canvas, &layer, scene_w, scene_h, sh.dx, sh.dy, sh.blur, sh.spread, eff_op, sh.color);
                        }
                        composite_rgba_subrect(
                            &mut canvas,
                            scene_w,
                            scene_h,
                            bx0,
                            by0,
                            &layer,
                            scene_w,
                            scene_h,
                            bx0,
                            by0,
                            bx1 - bx0,
                            by1 - by0,
                            *opacity,
                            *blend_if,
                            eff_blend,
                        );
                    }
                }
            }
        }
    }

    Ok(canvas)
}

fn intersect_bbox(quad_bb: [usize; 4], mask_bb: Option<[usize; 4]>) -> Option<[usize; 4]> {
    let bb = match mask_bb {
        Some(mb) => [
            quad_bb[0].max(mb[0]),
            quad_bb[1].max(mb[1]),
            quad_bb[2].min(mb[2]),
            quad_bb[3].min(mb[3]),
        ],
        None => quad_bb,
    };
    if bb[0] >= bb[2] || bb[1] >= bb[3] {
        None
    } else {
        Some(bb)
    }
}

fn contain_fitted_size(sw: usize, sh: usize, tw: usize, th: usize) -> (usize, usize) {
    if sw == tw && sh == th {
        return (tw, th);
    }
    if (sw as f64 / sh as f64) > (tw as f64 / th as f64) {
        (tw, ((sh as f64 / sw as f64 * tw as f64).round_ties_even() as usize).clamp(1, th))
    } else {
        (((sw as f64 / sh as f64 * th as f64).round_ties_even() as usize).clamp(1, tw), th)
    }
}

fn pad_rgba_to_canvas(
    src: &[u8],
    rw: usize,
    rh: usize,
    tw: usize,
    th: usize,
    jpg_background: bool,
) -> Vec<u8> {
    let mut output = vec![0u8; tw * th * 4];
    if jpg_background {
        output.fill(255);
    }
    let ox = (tw - rw) / 2;
    let oy = (th - rh) / 2;
    for y in 0..rh {
        let s_off = y * rw * 4;
        let d_off = ((oy + y) * tw + ox) * 4;
        output[d_off..d_off + rw * 4].copy_from_slice(&src[s_off..s_off + rw * 4]);
    }
    output
}

fn render_scene_core(
    tpl: &LoadedTemplate,
    scene_index: usize,
    artwork: ArtworkInput<'_>,
    params: &RenderParams,
) -> Result<RenderOutput, String> {
    let scene = tpl.scenes.get(scene_index).ok_or("scene_index out of range")?;
    if !scene.supported {
        return Err("scene requires Python fallback".to_string());
    }
    if !(10.0..=300.0).contains(&params.scale)
        || !(-100.0..=100.0).contains(&params.offset_x)
        || !(-100.0..=100.0).contains(&params.offset_y)
        || !params.scale.is_finite()
        || !params.offset_x.is_finite()
        || !params.offset_y.is_finite()
    {
        return Err("invalid placement parameters".to_string());
    }
    if !(-30..=30).contains(&params.brightness) {
        return Err("invalid brightness parameter".to_string());
    }
    if params.fit_policy != 1 && params.fit_policy != 2 {
        return Err("invalid fit_policy".to_string());
    }
    let want_rgb = matches!(params.output_format.as_str(), "rgb" | "jpg");
    let want_rgba = matches!(params.output_format.as_str(), "rgba" | "png");
    if !want_rgb && !want_rgba {
        return Err(format!("invalid output_format: {}", params.output_format));
    }
    if !matches!(params.performance_mode.as_str(), "balanced" | "turbo") {
        return Err(format!("invalid performance_mode: {}", params.performance_mode));
    }
    if params.target_width > 0 && params.target_height > 0 {
        if params.target_width > 8192
            || params.target_height > 8192
            || params.target_width * params.target_height > 32_000_000
        {
            return Err("target dimensions exceed limits".to_string());
        }
    }

    let use_inner_rayon = params
        .inner_parallel
        .unwrap_or(params.performance_mode == "turbo");
    let _parallel_guard = crate::ParallelGuard::new(use_inner_rayon);

    let allow_overflow = params.allow_placement_overflow.unwrap_or(tpl.workbench);
    let mut fitted_cache: HashMap<(usize, usize), RgbaBuf> = HashMap::new();

    // Prescale fast path: when exporting smaller than PSD canvas and scene is prescale-eligible,
    // lazily build & cache a prescaled scene variant so we composite directly at target size.
    if params.target_width > 0 && params.target_height > 0 && !params.disable_prescale && scene.prescale_eligible {
        let (rw, rh) = contain_fitted_size(scene.width, scene.height, params.target_width, params.target_height);
        if rw < scene.width && rh < scene.height && rw >= 16 && rh >= 16 && scene.width.max(scene.height) >= 256 {
            let scaled = tpl.get_or_build_scaled_scene(scene_index, rw, rh)?;
            let assets = SceneAssets::from_scaled(tpl, &scaled);
            let mut rgba = compose_ops(
                assets,
                &scaled.scene.ops,
                rw,
                rh,
                artwork,
                params,
                allow_overflow,
                &mut fitted_cache,
                None,
                None,
            )?;
            let (out_w, out_h) = if rw == params.target_width && rh == params.target_height {
                (rw, rh)
            } else {
                rgba = pad_rgba_to_canvas(&rgba, rw, rh, params.target_width, params.target_height, want_rgb);
                (params.target_width, params.target_height)
            };
            if want_rgb {
                let rgb = flatten_rgba_to_rgb_white(&rgba, out_w, out_h);
                return Ok(RenderOutput { width: out_w, height: out_h, channels: 3, data: rgb });
            }
            return Ok(RenderOutput { width: out_w, height: out_h, channels: 4, data: rgba });
        }
    }

    let assets = SceneAssets::from_template(tpl);
    let mut rgba = compose_ops(
        assets,
        &scene.ops,
        scene.width,
        scene.height,
        artwork,
        params,
        allow_overflow,
        &mut fitted_cache,
        None,
        None,
    )?;

    let mut out_w = scene.width;
    let mut out_h = scene.height;
    if params.target_width > 0 && params.target_height > 0 {
        let resized = resize_canvas_contain_rgba(
            &rgba,
            out_w,
            out_h,
            params.target_width,
            params.target_height,
            want_rgb,
        )?;
        out_w = resized.w;
        out_h = resized.h;
        rgba = resized.data;
    }

    if want_rgb {
        let rgb = flatten_rgba_to_rgb_white(&rgba, out_w, out_h);
        Ok(RenderOutput {
            width: out_w,
            height: out_h,
            channels: 3,
            data: rgb,
        })
    } else {
        Ok(RenderOutput {
            width: out_w,
            height: out_h,
            channels: 4,
            data: rgba,
        })
    }
}

pub fn render_scene(
    tpl: &LoadedTemplate,
    scene_index: usize,
    artwork_rgba: Option<(&[u8], usize, usize)>,
    params: &RenderParams,
) -> Result<RenderOutput, String> {
    let art_buf: Option<RgbaBuf> = match artwork_rgba {
        Some((data, w, h)) if w > 0 && h > 0 => {
            let mut buf = RgbaBuf { w, h, data: data.to_vec() };
            if params.trim && params.fit != "auto" {
                buf = trim_alpha_rgba(&buf);
            }
            if params.brightness != 0 {
                adjust_brightness_in_place(&mut buf.data, params.brightness);
            }
            Some(buf)
        }
        _ => None,
    };
    let input = match art_buf.as_ref() {
        Some(buf) => ArtworkInput::Raw(buf),
        None => ArtworkInput::None,
    };
    render_scene_core(tpl, scene_index, input, params)
}

pub fn render_scene_prepared(
    tpl: &LoadedTemplate,
    scene_index: usize,
    artwork: Option<&ArtworkSession>,
    params: &RenderParams,
) -> Result<RenderOutput, String> {
    let input = match artwork {
        Some(sess) => ArtworkInput::Prepared(sess),
        None => ArtworkInput::None,
    };
    render_scene_core(tpl, scene_index, input, params)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::codec::encode_png_fast;
    use crate::template::load_template;
    use serde_json::json;
    use std::fs;

    fn make_params(tw: usize, th: usize, scale: f64, disable_clip_roi: bool, disable_prescale: bool) -> RenderParams {
        RenderParams {
            fit: "auto".to_string(),
            fit_policy: 2,
            orientation: "original".to_string(),
            rotation: 0.0,
            scale,
            offset_x: 0.0,
            offset_y: 0.0,
            trim: false,
            brightness: 0,
            target_width: tw,
            target_height: th,
            output_format: "rgb".to_string(),
            normal_print_blend: true,
            allow_placement_overflow: Some(true),
            performance_mode: "balanced".to_string(),
            inner_parallel: Some(false),
            disable_clip_roi,
            disable_prescale,
        }
    }

    fn compute_psnr_and_max_diff(a: &[u8], b: &[u8]) -> (f64, u8) {
        assert_eq!(a.len(), b.len());
        let mut sum_sq = 0.0f64;
        let mut max_diff = 0u8;
        for (&x, &y) in a.iter().zip(b.iter()) {
            let d = x.abs_diff(y);
            if d > max_diff {
                max_diff = d;
            }
            sum_sq += (d as f64) * (d as f64);
        }
        if sum_sq == 0.0 {
            return (f64::INFINITY, 0);
        }
        let mse = sum_sq / (a.len() as f64);
        (10.0 * ((255.0 * 255.0) / mse).log10(), max_diff)
    }

    #[test]
    fn test_clipstack_slot_roi_exact_match_and_prescale_high_psnr() {
        let dir = std::env::temp_dir().join(format!("htc_roi_prescale_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        let w = 400usize;
        let h = 400usize;
        // Background gradient
        let mut bg = vec![0u8; w * h * 4];
        for y in 0..h {
            for x in 0..w {
                let o = (y * w + x) * 4;
                bg[o] = ((x * 255) / w) as u8;
                bg[o + 1] = ((y * 255) / h) as u8;
                bg[o + 2] = 220;
                bg[o + 3] = 255;
            }
        }
        // Small ClipStack base (only ~12% of canvas) with soft antialiased border
        let mut base = vec![0u8; w * h * 4];
        for y in 120..260 {
            for x in 140..280 {
                let o = (y * w + x) * 4;
                let edge = x == 140 || x == 279 || y == 120 || y == 259;
                base[o] = 240;
                base[o + 1] = 240;
                base[o + 2] = 240;
                base[o + 3] = if edge { 128 } else { 255 };
            }
        }
        // Overlay static tint
        let mut tint = vec![0u8; w * h * 4];
        for y in 100..300 {
            for x in 100..300 {
                let o = (y * w + x) * 4;
                tint[o] = 200;
                tint[o + 1] = 180;
                tint[o + 2] = 160;
                tint[o + 3] = 90;
            }
        }

        fs::write(dir.join("bg.png"), encode_png_fast(&bg, w as u32, h as u32, 4, 72).unwrap()).unwrap();
        fs::write(dir.join("base.png"), encode_png_fast(&base, w as u32, h as u32, 4, 72).unwrap()).unwrap();
        fs::write(dir.join("tint.png"), encode_png_fast(&tint, w as u32, h as u32, 4, 72).unwrap()).unwrap();

        let manifest = json!({
            "version": 5,
            "workbench": true,
            "scenes": [{
                "name": "clip_slot_scene",
                "width": w,
                "height": h,
                "ops": [
                    {"kind": "static", "asset": "bg.png", "blend": "normal", "opacity": 255},
                    {
                        "kind": "clipstack",
                        "base": "base.png",
                        "blend": "normal",
                        "opacity": 255,
                        "ops": [
                            {
                                "kind": "slot",
                                "native_size": [320, 320],
                                "quad": [[100.0, 100.0], [310.0, 110.0], [300.0, 305.0], [110.0, 295.0]],
                                "blend": "normal",
                                "opacity": 255
                            },
                            {"kind": "static", "asset": "tint.png", "blend": "multiply", "opacity": 180}
                        ]
                    }
                ]
            }]
        });
        let mpath = dir.join("template.json");
        fs::write(&mpath, manifest.to_string()).unwrap();

        let tpl = load_template(&mpath).unwrap();
        assert!(tpl.scenes[0].prescale_eligible);
        match &tpl.scenes[0].ops[1] {
            CompiledOp::ClipStack { local_eligible, .. } => {
                assert!(*local_eligible, "ClipStack with Slot child must be local_eligible");
            }
            _ => panic!("expected ClipStack"),
        }

        // Smooth colorful artwork
        let aw = 320usize;
        let ah = 320usize;
        let mut art = vec![0u8; aw * ah * 4];
        for y in 0..ah {
            for x in 0..aw {
                let o = (y * aw + x) * 4;
                art[o] = ((x * 200) / aw + 30) as u8;
                art[o + 1] = ((y * 180) / ah + 40) as u8;
                art[o + 2] = (((x + y) * 120) / (aw + ah) + 50) as u8;
                art[o + 3] = 255;
            }
        }
        let session = ArtworkSession::from_rgba(&art, aw, ah, false, 0).unwrap();

        // 1. ClipStack ROI vs full-canvas at native size (both scale=100 and scale=84) MUST be bit-exact!
        for sc in [100.0, 84.0] {
            let p_roi = make_params(0, 0, sc, false, true);
            let p_full = make_params(0, 0, sc, true, true);
            let out_roi = render_scene_prepared(&tpl, 0, Some(&session), &p_roi).unwrap();
            let out_full = render_scene_prepared(&tpl, 0, Some(&session), &p_full).unwrap();
            assert_eq!(out_roi.data, out_full.data, "ClipStack ROI must be bit-exact for scale={sc}");
        }

        // 2. Prescaled 300x300 vs full-size + post-resize must maintain high PSNR (>= 42 dB)
        for sc in [100.0, 84.0] {
            let p_pre = make_params(300, 300, sc, false, false);
            let p_ref = make_params(300, 300, sc, true, true);
            let out_pre = render_scene_prepared(&tpl, 0, Some(&session), &p_pre).unwrap();
            let out_ref = render_scene_prepared(&tpl, 0, Some(&session), &p_ref).unwrap();
            assert_eq!((out_pre.width, out_pre.height), (300, 300));
            let (psnr, max_diff) = compute_psnr_and_max_diff(&out_pre.data, &out_ref.data);
            assert!(
                psnr >= 42.0,
                "prescale PSNR too low for scale={sc}: psnr={psnr:.2} dB, max_diff={max_diff}"
            );
        }

        // 3. Non-square contain target (300x240) prescale + padding must match reference
        let p_rect = make_params(300, 240, 100.0, false, false);
        let p_rect_ref = make_params(300, 240, 100.0, true, true);
        let out_rect = render_scene_prepared(&tpl, 0, Some(&session), &p_rect).unwrap();
        let out_rect_ref = render_scene_prepared(&tpl, 0, Some(&session), &p_rect_ref).unwrap();
        assert_eq!((out_rect.width, out_rect.height), (300, 240));
        let (psnr_r, max_r) = compute_psnr_and_max_diff(&out_rect.data, &out_rect_ref.data);
        assert!(psnr_r >= 42.0, "non-square prescale PSNR too low: {psnr_r:.2} dB, max_diff={max_r}");

        // 4. Repeated prescale call hits cached ScaledSceneData (Arc::ptr_eq)
        let s1 = tpl.get_or_build_scaled_scene(0, 300, 300).unwrap();
        let s2 = tpl.get_or_build_scaled_scene(0, 300, 300).unwrap();
        assert!(Arc::ptr_eq(&s1, &s2));

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_blend_if_scene_disables_prescale() {
        let dir = std::env::temp_dir().join(format!("htc_blendif_prescale_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        let rgba = encode_png_fast(&vec![200u8; 300 * 300 * 4], 300, 300, 4, 72).unwrap();
        fs::write(dir.join("bg.png"), &rgba).unwrap();
        let manifest = json!({
            "version": 5,
            "workbench": true,
            "scenes": [{
                "name": "s_blendif",
                "width": 300,
                "height": 300,
                "ops": [
                    {"kind": "static", "asset": "bg.png", "blend": "normal", "opacity": 255, "blend_if": [10, 40, 210, 245]}
                ]
            }]
        });
        let mpath = dir.join("template.json");
        fs::write(&mpath, manifest.to_string()).unwrap();
        let tpl = load_template(&mpath).unwrap();
        assert!(!tpl.scenes[0].prescale_eligible);
        let _ = fs::remove_dir_all(&dir);
    }
}
