//! Immutable, thread-safe (`Send + Sync`) compiled PSD template loader.
//! Preloads all static RGBA assets, L8 masks (+ tight bounding boxes),
//! perspective homography matrices, pre-masked/pre-opacity static layers,
//! and precomputed static shadows once per template for concurrent reuse.

use crate::blend::BlendMode;
use crate::codec::{decode_png_gray, decode_png_rgba, GrayBuf, RgbaBuf};
use crate::fit::{alpha_bbox, crop_rgba};
use crate::transform::{quad_bbox, shadow_image_rgba, solve_perspective_coeff};
use rayon::prelude::*;
use serde_json::Value;
use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};

#[derive(Clone, Debug)]
pub struct ShadowSpec {
    pub dx: f64,
    pub dy: f64,
    pub blur: f64,
    pub spread: f64,
    pub opacity: f64,
    pub color: [u8; 3],
}

/// Tightly cropped RGBA bitmap covering only its non-zero alpha `bbox = [x0, y0, x1, y1]`.
pub struct CroppedRgba {
    pub bbox: [usize; 4],
    pub data: Vec<u8>,
}

pub struct PreparedStatic {
    pub layer: Option<CroppedRgba>,
    pub shadow: Option<CroppedRgba>,
}

pub enum ClipBase {
    StaticAsset(String),
    DynamicOp(Box<CompiledOp>),
}

pub enum CompiledOp {
    Static {
        prepared_idx: usize,
        blend: BlendMode,
        blend_if: Option<[u8; 4]>,
        has_shadow: bool,
    },
    Slot {
        native_size: [usize; 2],
        preview_native_size: Option<[usize; 2]>,
        coeff: [f64; 8],
        quad_bbox: [usize; 4],
        mask: Option<String>,
        shadow: Option<ShadowSpec>,
        opacity: u8,
        blend: BlendMode,
        blend_if: Option<[u8; 4]>,
        rgb_lut: Option<[[u8; 256]; 3]>,
    },
    Group {
        ops: Vec<CompiledOp>,
        mask: Option<String>,
        shadow: Option<ShadowSpec>,
        opacity: u8,
        blend: BlendMode,
        pass_through: bool,
        blend_if: Option<[u8; 4]>,
    },
    ClipStack {
        base: ClipBase,
        ops: Vec<CompiledOp>,
        mask: Option<String>,
        shadow: Option<ShadowSpec>,
        opacity: u8,
        blend: BlendMode,
        blend_if: Option<[u8; 4]>,
        is_slot_base: bool,
        local_eligible: bool,
    },
    Unsupported(String),
}

pub struct CompiledScene {
    pub name: String,
    pub width: usize,
    pub height: usize,
    pub fixed: bool,
    pub supported: bool,
    pub ops: Vec<CompiledOp>,
}

pub struct LoadedTemplate {
    pub version: u32,
    pub workbench: bool,
    pub scenes: Vec<CompiledScene>,
    pub rgba_assets: HashMap<String, RgbaBuf>,
    pub mask_assets: HashMap<String, GrayBuf>,
    pub prepared_statics: Vec<PreparedStatic>,
}

fn safe_asset_path(base_dir: &Path, name: &str) -> Result<PathBuf, String> {
    if name.is_empty() || name.contains('/') || name.contains('\\') || name.contains("..") {
        return Err(format!("invalid asset name: {name}"));
    }
    let full = base_dir.join(name);
    let canon_dir = base_dir.canonicalize().map_err(|e| format!("base dir: {e}"))?;
    let canon_file = full.canonicalize().map_err(|e| format!("asset {name}: {e}"))?;
    if canon_file.parent() != Some(canon_dir.as_path()) {
        return Err(format!("asset path escapes template folder: {name}"));
    }
    Ok(canon_file)
}

fn collect_asset_usage(
    ops: &[Value],
    rgba: &mut HashSet<String>,
    masks: &mut HashSet<String>,
    static_uses: &mut HashMap<String, usize>,
    runtime_rgba: &mut HashSet<String>,
    runtime_masks: &mut HashSet<String>,
) {
    for op in ops {
        let kind = op.get("kind").and_then(|v| v.as_str()).unwrap_or("");
        if matches!(kind, "hanging_chain" | "adjustment") {
            continue;
        }
        if let Some(s) = op.get("asset").and_then(|v| v.as_str()) {
            rgba.insert(s.to_string());
            if kind == "static" {
                *static_uses.entry(s.to_string()).or_insert(0) += 1;
            }
        }
        if let Some(s) = op.get("base").and_then(|v| v.as_str()) {
            rgba.insert(s.to_string());
            runtime_rgba.insert(s.to_string());
        }
        if let Some(s) = op.get("mask").and_then(|v| v.as_str()) {
            masks.insert(s.to_string());
            if kind != "static" {
                runtime_masks.insert(s.to_string());
            }
        }
        if let Some(arr) = op.get("ops").and_then(|v| v.as_array()) {
            collect_asset_usage(arr, rgba, masks, static_uses, runtime_rgba, runtime_masks);
        }
        if let Some(base_op) = op.get("base_op") {
            collect_asset_usage(
                std::slice::from_ref(base_op),
                rgba,
                masks,
                static_uses,
                runtime_rgba,
                runtime_masks,
            );
        }
    }
}

fn parse_shadow(v: Option<&Value>) -> Result<Option<ShadowSpec>, String> {
    let Some(val) = v else { return Ok(None); };
    if val.is_null() {
        return Ok(None);
    }
    let sh = val.as_object().ok_or("invalid shadow object")?;
    let dx = sh.get("dx").and_then(|x| x.as_f64()).ok_or("shadow missing dx")?;
    let dy = sh.get("dy").and_then(|x| x.as_f64()).ok_or("shadow missing dy")?;
    let blur = sh.get("blur").and_then(|x| x.as_f64()).ok_or("shadow missing blur")?;
    let spread = sh.get("spread").and_then(|x| x.as_f64()).unwrap_or(0.0);
    let opacity = sh.get("opacity").and_then(|x| x.as_f64()).ok_or("shadow missing opacity")?;
    let c = sh.get("color").and_then(|x| x.as_array()).ok_or("shadow missing color")?;
    if c.len() < 3 {
        return Err("shadow color needs 3 channels".to_string());
    }
    let mut color = [0u8; 3];
    for i in 0..3 {
        let ch = c[i].as_u64().ok_or("shadow color channel invalid")?;
        if ch > 255 {
            return Err("shadow color channel out of range".to_string());
        }
        color[i] = ch as u8;
    }
    if !dx.is_finite() || !dy.is_finite() || !blur.is_finite() || !spread.is_finite() || !opacity.is_finite() {
        return Err("non-finite shadow parameter".to_string());
    }
    if !(0.0..=512.0).contains(&blur)
        || !(0.0..=256.0).contains(&spread)
        || !(-8192.0..=8192.0).contains(&dx)
        || !(-8192.0..=8192.0).contains(&dy)
        || !(0.0..=100.0).contains(&opacity)
    {
        return Err("shadow parameter out of range".to_string());
    }
    Ok(Some(ShadowSpec { dx, dy, blur, spread, opacity, color }))
}

fn parse_blend_if(v: Option<&Value>) -> Result<Option<[u8; 4]>, String> {
    let Some(val) = v else { return Ok(None); };
    if val.is_null() {
        return Ok(None);
    }
    let arr = val.as_array().ok_or("blend_if must be array")?;
    if arr.len() != 4 {
        return Err("blend_if must have 4 elements".to_string());
    }
    let mut out = [0u8; 4];
    for i in 0..4 {
        let n = arr[i].as_u64().ok_or("blend_if element invalid")?;
        if n > 255 {
            return Err("blend_if element out of range".to_string());
        }
        out[i] = n as u8;
    }
    if !(out[0] <= out[1] && out[1] <= out[2] && out[2] <= out[3]) {
        return Err("blend_if sliders must be non-decreasing".to_string());
    }
    Ok(Some(out))
}

fn parse_rgb_lut(v: Option<&Value>) -> Result<Option<[[u8; 256]; 3]>, String> {
    let Some(val) = v else { return Ok(None); };
    if val.is_null() {
        return Ok(None);
    }
    let arr = val.as_array().ok_or("rgb lut must be 3-element array")?;
    if arr.len() != 3 {
        return Err("rgb lut must have 3 channels".to_string());
    }
    let mut out = [[0u8; 256]; 3];
    for c in 0..3 {
        let ch = arr[c].as_array().ok_or("lut channel must be array")?;
        if ch.len() != 256 {
            return Err("lut channel must have 256 entries".to_string());
        }
        for i in 0..256 {
            let n = ch[i].as_u64().ok_or("lut entry invalid")?;
            if n > 255 {
                return Err("lut entry out of range".to_string());
            }
            out[c][i] = n as u8;
        }
    }
    Ok(Some(out))
}

fn combine_luts(
    first: Option<[[u8; 256]; 3]>,
    second: Option<[[u8; 256]; 3]>,
) -> Option<[[u8; 256]; 3]> {
    match (first, second) {
        (None, None) => None,
        (Some(a), None) => Some(a),
        (None, Some(b)) => Some(b),
        (Some(a), Some(b)) => {
            let mut combined = [[0u8; 256]; 3];
            for c in 0..3 {
                for i in 0..256 {
                    combined[c][i] = b[c][a[c][i] as usize];
                }
            }
            Some(combined)
        }
    }
}

fn crop_to_nonempty_rgba(mut data: Vec<u8>, w: usize, h: usize) -> Option<CroppedRgba> {
    let (x0, y0, x1, y1, _) = alpha_bbox(&data, w, h)?;
    if x0 == 0 && y0 == 0 && x1 == w && y1 == h {
        for p in data.chunks_exact_mut(4) {
            if p[3] == 0 {
                p[0] = 0;
                p[1] = 0;
                p[2] = 0;
            }
        }
        Some(CroppedRgba { bbox: [0, 0, w, h], data })
    } else {
        let mut cropped = crop_rgba(&data, w, x0, y0, x1, y1).data;
        for p in cropped.chunks_exact_mut(4) {
            if p[3] == 0 {
                p[0] = 0;
                p[1] = 0;
                p[2] = 0;
            }
        }
        Some(CroppedRgba { bbox: [x0, y0, x1, y1], data: cropped })
    }
}

fn prepare_static_op(
    mut base: Vec<u8>,
    w: usize,
    h: usize,
    mask: Option<&GrayBuf>,
    opacity: u8,
    shadow: Option<&ShadowSpec>,
) -> Result<PreparedStatic, String> {
    if let Some(m) = mask {
        if m.w != w || m.h != h {
            return Err("static mask dimension mismatch".to_string());
        }
        for i in 0..(w * h) {
            let o = i * 4 + 3;
            base[o] = ((base[o] as u32 * m.data[i] as u32) / 255) as u8;
        }
    }
    let sh_buf = if let Some(sh) = shadow {
        let eff_op = sh.opacity * (opacity as f64) / 255.0;
        shadow_image_rgba(&base, w, h, sh.dx, sh.dy, sh.blur, sh.spread, eff_op, sh.color)
            .and_then(|data| crop_to_nonempty_rgba(data, w, h))
    } else {
        None
    };
    if opacity != 255 {
        let op_f = opacity as f32 / 255.0;
        for p in base.chunks_exact_mut(4) {
            p[3] = (p[3] as f32 * op_f).round_ties_even() as u8;
        }
    }
    let layer = crop_to_nonempty_rgba(base, w, h);
    Ok(PreparedStatic { layer, shadow: sh_buf })
}

fn compile_op(
    op: &Value,
    scene_w: usize,
    scene_h: usize,
    rgba_assets: &mut HashMap<String, RgbaBuf>,
    mask_assets: &HashMap<String, GrayBuf>,
    static_uses: &mut HashMap<String, usize>,
    runtime_rgba: &HashSet<String>,
    prepared_statics: &mut Vec<PreparedStatic>,
    scene_supported: &mut bool,
) -> Result<CompiledOp, String> {
    let kind = op.get("kind").and_then(|v| v.as_str()).unwrap_or("");
    if op.get("dimension_axis").and_then(|v| v.as_str()).is_some() {
        *scene_supported = false;
        return Ok(CompiledOp::Unsupported("dimension_axis".to_string()));
    }
    if op.get("unmatched_asset").and_then(|v| v.as_str()).is_some() {
        *scene_supported = false;
        return Ok(CompiledOp::Unsupported("unmatched_asset".to_string()));
    }

    let opacity_u64 = op.get("opacity").and_then(|v| v.as_u64()).unwrap_or(255);
    if opacity_u64 > 255 {
        return Err("opacity out of range".to_string());
    }
    let opacity = opacity_u64 as u8;
    let mask = op.get("mask").and_then(|v| v.as_str()).map(|s| s.to_string());
    let blend_if = parse_blend_if(op.get("blend_if"))?;
    let blend_str = op.get("blend").and_then(|v| v.as_str()).unwrap_or("normal");
    if blend_str == "pass_through" && kind != "group" {
        *scene_supported = false;
        return Ok(CompiledOp::Unsupported("pass_through_non_group".to_string()));
    }
    let blend = match BlendMode::from_name(blend_str) {
        Some(m) => m,
        None => {
            *scene_supported = false;
            return Ok(CompiledOp::Unsupported(format!("blend:{blend_str}")));
        }
    };
    let shadow = parse_shadow(op.get("shadow"))?;

    let validate_mask = |m_opt: &Option<String>| -> Result<Option<&GrayBuf>, String> {
        match m_opt {
            Some(m_name) => {
                let m_buf = mask_assets
                    .get(m_name)
                    .ok_or_else(|| format!("mask asset not loaded: {m_name}"))?;
                if m_buf.w != scene_w || m_buf.h != scene_h {
                    return Err(format!(
                        "mask {m_name} dimensions {}x{} != scene {scene_w}x{scene_h}",
                        m_buf.w, m_buf.h
                    ));
                }
                Ok(Some(m_buf))
            }
            None => Ok(None),
        }
    };

    match kind {
        "static" => {
            let asset_name = op.get("asset").and_then(|v| v.as_str()).ok_or("static missing asset")?;
            let (aw, ah) = {
                let asset = rgba_assets.get(asset_name).ok_or("static asset not loaded")?;
                (asset.w, asset.h)
            };
            if aw != scene_w || ah != scene_h {
                return Err(format!(
                    "static asset {asset_name} dimensions {aw}x{ah} != scene {scene_w}x{scene_h}"
                ));
            }
            let mask_ref = validate_mask(&mask)?;
            let rem = static_uses.get_mut(asset_name).map(|c| {
                *c = c.saturating_sub(1);
                *c
            }).unwrap_or(0);
            let data = if rem == 0 && !runtime_rgba.contains(asset_name) {
                rgba_assets.remove(asset_name).ok_or("static asset not loaded")?.data
            } else {
                rgba_assets.get(asset_name).ok_or("static asset not loaded")?.data.clone()
            };
            let has_shadow = shadow.is_some();
            let prep = prepare_static_op(data, aw, ah, mask_ref, opacity, shadow.as_ref())?;
            let idx = prepared_statics.len();
            prepared_statics.push(prep);
            Ok(CompiledOp::Static {
                prepared_idx: idx,
                blend,
                blend_if,
                has_shadow,
            })
        }
        "slot" => {
            if op.get("warp").and_then(|v| v.as_str()).is_some()
                || op.get("gaussian_filter").map(|v| !v.is_null()).unwrap_or(false)
                || op.get("stake").map(|v| !v.is_null()).unwrap_or(false)
                || op.get("artwork_role").and_then(|v| v.as_str()).is_some()
            {
                *scene_supported = false;
                return Ok(CompiledOp::Unsupported("slot_feature".to_string()));
            }
            let _ = validate_mask(&mask)?;
            let ns = op.get("native_size").and_then(|v| v.as_array()).ok_or("slot missing native_size")?;
            if ns.len() != 2 {
                return Err("slot native_size invalid".to_string());
            }
            let nw = ns[0].as_u64().ok_or("slot native width")? as usize;
            let nh = ns[1].as_u64().ok_or("slot native height")? as usize;
            if nw == 0 || nh == 0 || nw > 16_384 || nh > 16_384 {
                return Err(format!("slot native_size out of range: {nw}x{nh}"));
            }
            let preview_native_size = if let Some(pns) = op.get("preview_native_size").and_then(|v| v.as_array()) {
                if pns.len() != 2 {
                    return Err("slot preview_native_size invalid".to_string());
                }
                Some([
                    pns[0].as_u64().ok_or("preview native w")? as usize,
                    pns[1].as_u64().ok_or("preview native h")? as usize,
                ])
            } else {
                None
            };
            let qv = op.get("quad").and_then(|v| v.as_array()).ok_or("slot missing quad")?;
            if qv.len() != 4 {
                return Err("slot quad must have 4 points".to_string());
            }
            let mut quad = [[0.0f64; 2]; 4];
            for i in 0..4 {
                let pt = qv[i].as_array().ok_or("quad point invalid")?;
                if pt.len() != 2 {
                    return Err("quad point must have 2 coords".to_string());
                }
                quad[i] = [
                    pt[0].as_f64().ok_or("quad x invalid")?,
                    pt[1].as_f64().ok_or("quad y invalid")?,
                ];
            }
            let coeff = solve_perspective_coeff(&quad, nw, nh)?;
            let qb = quad_bbox(quad, scene_w, scene_h);
            let curves = parse_rgb_lut(op.get("curves_lut"))?;
            let overlay = parse_rgb_lut(op.get("color_overlay_lut"))?;
            let rgb_lut = combine_luts(curves, overlay);
            Ok(CompiledOp::Slot {
                native_size: [nw, nh],
                preview_native_size,
                coeff,
                quad_bbox: qb,
                mask,
                shadow,
                opacity,
                blend,
                blend_if,
                rgb_lut,
            })
        }
        "group" => {
            let _ = validate_mask(&mask)?;
            let child_vals = op.get("ops").and_then(|v| v.as_array()).ok_or("group missing ops")?;
            let mut children = Vec::with_capacity(child_vals.len());
            for child in child_vals {
                children.push(compile_op(
                    child,
                    scene_w,
                    scene_h,
                    rgba_assets,
                    mask_assets,
                    static_uses,
                    runtime_rgba,
                    prepared_statics,
                    scene_supported,
                )?);
            }
            let pass_through = blend_str == "pass_through";
            Ok(CompiledOp::Group {
                ops: children,
                mask,
                shadow,
                opacity,
                blend,
                pass_through,
                blend_if,
            })
        }
        "clipstack" => {
            let _ = validate_mask(&mask)?;
            let (base, is_slot_base) = if let Some(base_op_val) = op.get("base_op") {
                let slot_base = base_op_val.get("kind").and_then(|v| v.as_str()) == Some("slot");
                let compiled_base = compile_op(
                    base_op_val,
                    scene_w,
                    scene_h,
                    rgba_assets,
                    mask_assets,
                    static_uses,
                    runtime_rgba,
                    prepared_statics,
                    scene_supported,
                )?;
                (ClipBase::DynamicOp(Box::new(compiled_base)), slot_base)
            } else {
                let base_name = op.get("base").and_then(|v| v.as_str()).ok_or("clipstack missing base")?;
                let base_asset = rgba_assets
                    .get(base_name)
                    .ok_or_else(|| format!("clipstack base asset missing: {base_name}"))?;
                if base_asset.w != scene_w || base_asset.h != scene_h {
                    return Err(format!(
                        "clipstack base {base_name} dimensions {}x{} != scene {scene_w}x{scene_h}",
                        base_asset.w, base_asset.h
                    ));
                }
                (ClipBase::StaticAsset(base_name.to_string()), false)
            };
            let child_vals = op.get("ops").and_then(|v| v.as_array()).ok_or("clipstack missing ops")?;
            let mut children = Vec::with_capacity(child_vals.len());
            let mut local_eligible = true;
            for child in child_vals {
                let compiled = compile_op(
                    child,
                    scene_w,
                    scene_h,
                    rgba_assets,
                    mask_assets,
                    static_uses,
                    runtime_rgba,
                    prepared_statics,
                    scene_supported,
                )?;
                match &compiled {
                    CompiledOp::Static { has_shadow: false, .. } => {}
                    _ => local_eligible = false,
                }
                children.push(compiled);
            }
            Ok(CompiledOp::ClipStack {
                base,
                ops: children,
                mask,
                shadow,
                opacity,
                blend,
                blend_if,
                is_slot_base,
                local_eligible,
            })
        }
        other => {
            *scene_supported = false;
            Ok(CompiledOp::Unsupported(other.to_string()))
        }
    }
}

pub fn load_template(manifest_path: &Path) -> Result<LoadedTemplate, String> {
    let text = fs::read_to_string(manifest_path).map_err(|e| format!("read manifest: {e}"))?;
    let root: Value = serde_json::from_str(&text).map_err(|e| format!("parse manifest: {e}"))?;
    let version = root.get("version").and_then(|v| v.as_u64()).ok_or("missing version")? as u32;
    if !(1..=5).contains(&version) {
        return Err(format!("unsupported template version: {version}"));
    }
    let workbench = root.get("workbench").and_then(|v| v.as_bool()).unwrap_or(false);
    let scene_vals = root.get("scenes").and_then(|v| v.as_array()).ok_or("missing scenes")?;
    if scene_vals.is_empty() {
        return Err("template has no scenes".to_string());
    }
    let base_dir = manifest_path.parent().ok_or("manifest has no parent dir")?;

    let mut rgba_set = HashSet::new();
    let mut mask_set = HashSet::new();
    let mut static_uses: HashMap<String, usize> = HashMap::new();
    let mut runtime_rgba: HashSet<String> = HashSet::new();
    let mut runtime_masks: HashSet<String> = HashSet::new();
    for sc in scene_vals {
        if let Some(ops) = sc.get("ops").and_then(|v| v.as_array()) {
            collect_asset_usage(
                ops,
                &mut rgba_set,
                &mut mask_set,
                &mut static_uses,
                &mut runtime_rgba,
                &mut runtime_masks,
            );
        }
    }
    let rgba_names: Vec<String> = rgba_set.into_iter().collect();
    let mask_names: Vec<String> = mask_set.into_iter().collect();

    let rgba_pairs: Result<Vec<(String, RgbaBuf)>, String> = rgba_names
        .par_iter()
        .map(|name| {
            let p = safe_asset_path(base_dir, name)?;
            let buf = decode_png_rgba(&p)?;
            Ok((name.clone(), buf))
        })
        .collect();
    let mask_pairs: Result<Vec<(String, GrayBuf)>, String> = mask_names
        .par_iter()
        .map(|name| {
            let p = safe_asset_path(base_dir, name)?;
            let buf = decode_png_gray(&p)?;
            Ok((name.clone(), buf))
        })
        .collect();

    let mut rgba_assets: HashMap<String, RgbaBuf> = rgba_pairs?.into_iter().collect();
    let mut mask_assets: HashMap<String, GrayBuf> = mask_pairs?.into_iter().collect();

    let mut prepared_statics = Vec::new();
    let mut scenes = Vec::with_capacity(scene_vals.len());
    for sc in scene_vals {
        let name = sc.get("name").and_then(|v| v.as_str()).unwrap_or("").to_string();
        let width = sc.get("width").and_then(|v| v.as_u64()).ok_or("scene missing width")? as usize;
        let height = sc.get("height").and_then(|v| v.as_u64()).ok_or("scene missing height")? as usize;
        if width == 0 || height == 0 || width > 8192 || height > 8192 || width * height > 32_000_000 {
            return Err(format!("invalid scene dimensions: {width}x{height}"));
        }
        let fixed = sc.get("fixed").and_then(|v| v.as_bool()).unwrap_or(false);
        let op_vals = sc.get("ops").and_then(|v| v.as_array()).ok_or("scene missing ops")?;
        let mut supported = true;
        let mut compiled_ops = Vec::with_capacity(op_vals.len());
        for op in op_vals {
            compiled_ops.push(compile_op(
                op,
                width,
                height,
                &mut rgba_assets,
                &mask_assets,
                &mut static_uses,
                &runtime_rgba,
                &mut prepared_statics,
                &mut supported,
            )?);
        }
        scenes.push(CompiledScene {
            name,
            width,
            height,
            fixed,
            supported,
            ops: compiled_ops,
        });
    }

    // Release all unreferenced raw PNG buffers & already-baked static masks from heap.
    rgba_assets.retain(|k, _| runtime_rgba.contains(k));
    mask_assets.retain(|k, _| runtime_masks.contains(k));
    rgba_assets.shrink_to_fit();
    mask_assets.shrink_to_fit();

    Ok(LoadedTemplate {
        version,
        workbench,
        scenes,
        rgba_assets,
        mask_assets,
        prepared_statics,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::codec::encode_png_fast;
    use serde_json::json;

    #[test]
    fn test_parse_blend_if_monotonic_validation() {
        assert!(parse_blend_if(Some(&json!([0, 50, 200, 255]))).is_ok());
        assert!(parse_blend_if(Some(&json!([50, 50, 50, 50]))).is_ok());
        assert!(parse_blend_if(Some(&json!([100, 50, 200, 255]))).is_err());
        assert!(parse_blend_if(Some(&json!([0, 200, 100, 255]))).is_err());
        assert!(parse_blend_if(Some(&json!([0, 50, 255, 200]))).is_err());
    }

    #[test]
    fn test_parse_shadow_bounds_validation() {
        assert!(parse_shadow(Some(&json!({
            "dx": 4.0, "dy": -4.0, "blur": 12.0, "spread": 2.0, "opacity": 50.0, "color": [0, 0, 0]
        }))).is_ok());
        assert!(parse_shadow(Some(&json!({
            "dx": 0.0, "dy": 0.0, "blur": 9999.0, "spread": 0.0, "opacity": 50.0, "color": [0, 0, 0]
        }))).is_err());
        assert!(parse_shadow(Some(&json!({
            "dx": 0.0, "dy": 0.0, "blur": -1.0, "spread": 0.0, "opacity": 50.0, "color": [0, 0, 0]
        }))).is_err());
        assert!(parse_shadow(Some(&json!({
            "dx": 99999.0, "dy": 0.0, "blur": 5.0, "spread": 0.0, "opacity": 50.0, "color": [0, 0, 0]
        }))).is_err());
        assert!(parse_shadow(Some(&json!({
            "dx": 0.0, "dy": 0.0, "blur": 5.0, "spread": 0.0, "opacity": 120.0, "color": [0, 0, 0]
        }))).is_err());
        assert!(parse_shadow(Some(&json!({
            "dx": 0.0, "dy": 0.0, "blur": 5.0, "spread": 0.0, "opacity": 50.0, "color": [300, 0, 0]
        }))).is_err());
    }

    #[test]
    fn test_dimension_mismatch_and_non_group_pass_through() {
        let dir = std::env::temp_dir().join(format!("htc_tpl_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        let rgba_8x8 = encode_png_fast(&vec![255u8; 8 * 8 * 4], 8, 8, 4, 72).unwrap();
        let rgba_4x4 = encode_png_fast(&vec![255u8; 4 * 4 * 4], 4, 4, 4, 72).unwrap();
        fs::write(dir.join("ok.png"), &rgba_8x8).unwrap();
        fs::write(dir.join("bad_mask.png"), &rgba_4x4).unwrap();

        // 1. Mismatched mask on group must return Err instead of panicking during render
        let manifest_bad_mask = json!({
            "version": 5,
            "scenes": [{
                "name": "s0",
                "width": 8,
                "height": 8,
                "ops": [{
                    "kind": "group",
                    "blend": "normal",
                    "opacity": 255,
                    "mask": "bad_mask.png",
                    "ops": [{"kind": "static", "asset": "ok.png", "blend": "normal", "opacity": 255}]
                }]
            }]
        });
        let mpath = dir.join("t_bad_mask.json");
        fs::write(&mpath, manifest_bad_mask.to_string()).unwrap();
        assert!(load_template(&mpath).is_err());

        // 2. Mismatched static asset dimensions must return Err
        let manifest_bad_static = json!({
            "version": 5,
            "scenes": [{
                "name": "s0",
                "width": 8,
                "height": 8,
                "ops": [{"kind": "static", "asset": "bad_mask.png", "blend": "normal", "opacity": 255}]
            }]
        });
        let mpath2 = dir.join("t_bad_static.json");
        fs::write(&mpath2, manifest_bad_static.to_string()).unwrap();
        assert!(load_template(&mpath2).is_err());

        // 3. Mismatched clipstack base dimensions must return Err
        let manifest_bad_clip = json!({
            "version": 5,
            "scenes": [{
                "name": "s0",
                "width": 8,
                "height": 8,
                "ops": [{
                    "kind": "clipstack",
                    "base": "bad_mask.png",
                    "blend": "normal",
                    "opacity": 255,
                    "ops": [{"kind": "static", "asset": "ok.png", "blend": "normal", "opacity": 255}]
                }]
            }]
        });
        let mpath3 = dir.join("t_bad_clip.json");
        fs::write(&mpath3, manifest_bad_clip.to_string()).unwrap();
        assert!(load_template(&mpath3).is_err());

        // 4. Non-group node with blend="pass_through" must mark scene unsupported
        let manifest_pt_static = json!({
            "version": 5,
            "scenes": [{
                "name": "s0",
                "width": 8,
                "height": 8,
                "ops": [{"kind": "static", "asset": "ok.png", "blend": "pass_through", "opacity": 255}]
            }]
        });
        let mpath4 = dir.join("t_pt_static.json");
        fs::write(&mpath4, manifest_pt_static.to_string()).unwrap();
        let tpl = load_template(&mpath4).unwrap();
        assert!(!tpl.scenes[0].supported);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_parallel_guard_restores_on_unwind() {
        assert!(crate::use_rayon());
        let res = std::panic::catch_unwind(|| {
            let _g = crate::ParallelGuard::new(false);
            assert!(!crate::use_rayon());
            panic!("boom");
        });
        assert!(res.is_err());
        assert!(crate::use_rayon());
    }
}
