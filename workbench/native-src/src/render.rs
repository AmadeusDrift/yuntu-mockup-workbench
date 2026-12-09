//! Full scene compositor executing a preloaded `LoadedTemplate` scene with
//! JSON render parameters into RGBA or white-flattened RGB output.
//! Supports both legacy one-shot raw RGBA (`render_scene`) and cross-scene
//! cached `ArtworkSession` (`render_scene_prepared`).

use crate::artwork::ArtworkSession;
use crate::blend::{
    blend_pass_through_in_place, composite_rgba_fused, composite_rgba_in_place,
    composite_rgba_subrect, BlendMode,
};
use crate::codec::RgbaBuf;
use crate::fit::{
    adjust_brightness_in_place, alpha_bbox, crop_rgba, fit_image, flatten_rgba_to_rgb_white,
    placed_artwork_sample, resize_canvas_contain_rgba, trim_alpha_rgba,
};
use crate::template::{ClipBase, CompiledOp, CroppedRgba, LoadedTemplate};
use crate::transform::{
    add_drop_shadow_in_place, compose_perspective_affine, project_perspective_rgba,
    transform_affine_rgba,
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

fn compose_ops(
    tpl: &LoadedTemplate,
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
    let (local_w, local_h) = match region {
        Some([x0, y0, x1, y1]) => (x1 - x0, y1 - y0),
        None => (scene_w, scene_h),
    };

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
                    let prep = &tpl.prepared_statics[*prepared_idx];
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
                let prep = &tpl.prepared_statics[*prepared_idx];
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
                        tpl,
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
                            let m = tpl.mask_assets.get(name).ok_or("group mask missing")?;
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
                let mut layer = compose_ops(
                    tpl,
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
                    let m = tpl.mask_assets.get(name).ok_or("group mask missing")?;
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
                let base_rgba = match base {
                    ClipBase::StaticAsset(name) => tpl.rgba_assets.get(name).ok_or("clipstack base missing")?.data.clone(),
                    ClipBase::DynamicOp(base_op) => compose_ops(
                        tpl,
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
                let use_local = tpl.version >= 4
                    && *local_eligible
                    && bounds.is_some()
                    && bounds != Some([0, 0, scene_w, scene_h]);

                let mut layer = if use_local {
                    let reg = bounds.unwrap();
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
                        tpl,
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
                    let mut out = vec![0u8; scene_w * scene_h * 4];
                    for y in 0..rh {
                        let s = y * rw * 4;
                        let d = ((ry0 + y) * scene_w + rx0) * 4;
                        out[d..d + rw * 4].copy_from_slice(&patch[s..s + rw * 4]);
                    }
                    out
                } else {
                    let npix = scene_w * scene_h;
                    let mut plane = base_rgba;
                    let mut base_a = vec![0u8; npix];
                    for i in 0..npix {
                        base_a[i] = plane[i * 4 + 3];
                        plane[i * 4 + 3] = 255;
                    }
                    let mut out = if tpl.version <= 3 && matches!(base, ClipBase::StaticAsset(_)) {
                        let inner = compose_ops(
                            tpl,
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
                            tpl,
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
                        out[i * 4 + 3] = base_a[i];
                    }
                    out
                };

                if let Some(name) = mask {
                    let m = tpl.mask_assets.get(name).ok_or("clipstack mask missing")?;
                    for i in 0..(scene_w * scene_h) {
                        let o = i * 4 + 3;
                        layer[o] = ((layer[o] as u32 * m.data[i] as u32) / 255) as u8;
                    }
                }
                if let Some(sh) = shadow {
                    let eff_op = sh.opacity * (*opacity as f64) / 255.0;
                    add_drop_shadow_in_place(&mut canvas, &layer, scene_w, scene_h, sh.dx, sh.dy, sh.blur, sh.spread, eff_op, sh.color);
                }
                let eff_blend = if params.normal_print_blend && *is_slot_base {
                    BlendMode::Normal
                } else {
                    *blend
                };
                if let Some([bx0, by0, bx1, by1]) = bounds {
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
                } else {
                    composite_rgba_fused(&mut canvas, &layer, None, *opacity, *blend_if, scene_w, scene_h, eff_blend);
                }
            }
            CompiledOp::Slot {
                native_size,
                preview_native_size,
                coeff,
                quad_bbox,
                mask,
                shadow,
                opacity,
                blend,
                blend_if,
                rgb_lut,
            } => {
                let stage = (native_size[0], native_size[1]);
                let mask_ref = match mask {
                    Some(name) => Some(tpl.mask_assets.get(name).ok_or("slot mask missing")?),
                    None => None,
                };
                let mut layer = vec![0u8; scene_w * scene_h * 4];
                let mut composite_bbox: Option<[usize; 4]> = None;

                if placed || preview_native_size.is_some() {
                    let orig_stage = preview_native_size.map(|s| (s[0], s[1])).unwrap_or(stage);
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
                    } else {
                        let white = sample.mode == "contain" && !(tpl.workbench || sample.preserve_alpha);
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
                        let bbox = intersect_bbox(*quad_bbox, mask_ref.and_then(|m| m.bbox));
                        composite_bbox = bbox;
                        if let Some(bb) = bbox {
                            project_perspective_rgba(
                                fitted_slice,
                                stage.0,
                                stage.1,
                                &mut layer,
                                scene_w,
                                scene_h,
                                *coeff,
                                Some(bb),
                                mask_ref.map(|m| m.data.as_slice()),
                                rgb_lut.as_ref(),
                                255,
                            );
                        }
                    }
                } else {
                    let fitted_arc;
                    let fitted: &RgbaBuf = match artwork {
                        ArtworkInput::Prepared(sess) => {
                            fitted_arc = sess.get_fitted(
                                stage.0,
                                stage.1,
                                &params.fit,
                                tpl.workbench,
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
                                    tpl.workbench,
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
                    let bbox = intersect_bbox(*quad_bbox, mask_ref.and_then(|m| m.bbox));
                    composite_bbox = bbox;
                    if let Some(bb) = bbox {
                        project_perspective_rgba(
                            &fitted.data,
                            fitted.w,
                            fitted.h,
                            &mut layer,
                            scene_w,
                            scene_h,
                            *coeff,
                            Some(bb),
                            mask_ref.map(|m| m.data.as_slice()),
                            rgb_lut.as_ref(),
                            255,
                        );
                    }
                }

                if let Some(sh) = shadow {
                    let eff_op = sh.opacity * (*opacity as f64) / 255.0;
                    add_drop_shadow_in_place(&mut canvas, &layer, scene_w, scene_h, sh.dx, sh.dy, sh.blur, sh.spread, eff_op, sh.color);
                }
                let eff_blend = if params.normal_print_blend {
                    BlendMode::Normal
                } else {
                    *blend
                };
                if let Some([bx0, by0, bx1, by1]) = composite_bbox {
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
                } else if !placed && preview_native_size.is_none() {
                    // Empty quad/mask intersection: nothing drawn.
                } else {
                    composite_rgba_fused(&mut canvas, &layer, None, *opacity, *blend_if, scene_w, scene_h, eff_blend);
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
    let _parallel_guard = crate::ParallelGuard::new(params.performance_mode == "turbo");

    let allow_overflow = params.allow_placement_overflow.unwrap_or(tpl.workbench);
    let mut fitted_cache: HashMap<(usize, usize), RgbaBuf> = HashMap::new();
    let mut rgba = compose_ops(
        tpl,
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
        if params.target_width > 8192
            || params.target_height > 8192
            || params.target_width * params.target_height > 32_000_000
        {
            return Err("target dimensions exceed limits".to_string());
        }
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
