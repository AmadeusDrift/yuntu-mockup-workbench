//! Immutable, thread-safe (`Send + Sync`) compiled PSD template loader.
//! Preloads all static RGBA assets, L8 masks (+ tight bounding boxes),
//! perspective homography matrices, pre-masked/pre-opacity static layers,
//! and precomputed static shadows once per template for concurrent reuse.

use crate::blend::BlendMode;
use crate::codec::{decode_png_gray, decode_png_rgba, GrayBuf, RgbaBuf};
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

pub struct PreparedStatic {
    pub layer: RgbaBuf,
    pub shadow: Option<RgbaBuf>,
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

fn collect_asset_names(ops: &[Value], rgba: &mut HashSet<String>, masks: &mut HashSet<String>) {
    for op in ops {
        let kind = op.get("kind").and_then(|v| v.as_str()).unwrap_or("");
        if matches!(kind, "hanging_chain" | "adjustment") {
            continue;
        }
        if let Some(s) = op.get("asset").and_then(|v| v.as_str()) {
            rgba.insert(s.to_string());
        }
        if let Some(s) = op.get("base").and_then(|v| v.as_str()) {
            rgba.insert(s.to_string());
        }
        if let Some(s) = op.get("mask").and_then(|v| v.as_str()) {
            masks.insert(s.to_string());
        }
        if let Some(arr) = op.get("ops").and_then(|v| v.as_array()) {
            collect_asset_names(arr, rgba, masks);
        }
        if let Some(base_op) = op.get("base_op") {
            collect_asset_names(std::slice::from_ref(base_op), rgba, masks);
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
    let color = [
        c[0].as_u64().ok_or("shadow color r")? as u8,
        c[1].as_u64().ok_or("shadow color g")? as u8,
        c[2].as_u64().ok_or("shadow color b")? as u8,
    ];
    if !dx.is_finite() || !dy.is_finite() || !blur.is_finite() || !spread.is_finite() || !opacity.is_finite() {
        return Err("non-finite shadow parameter".to_string());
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

fn prepare_static_op(
    asset: &RgbaBuf,
    mask: Option<&GrayBuf>,
    opacity: u8,
    shadow: Option<&ShadowSpec>,
) -> Result<PreparedStatic, String> {
    let w = asset.w;
    let h = asset.h;
    let mut base = asset.data.clone();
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
            .map(|data| RgbaBuf { w, h, data })
    } else {
        None
    };
    if opacity != 255 {
        let op_f = opacity as f32 / 255.0;
        for p in base.chunks_exact_mut(4) {
            p[3] = (p[3] as f32 * op_f).round_ties_even() as u8;
        }
    }
    Ok(PreparedStatic {
        layer: RgbaBuf { w, h, data: base },
        shadow: sh_buf,
    })
}

fn compile_op(
    op: &Value,
    scene_w: usize,
    scene_h: usize,
    rgba_assets: &HashMap<String, RgbaBuf>,
    mask_assets: &HashMap<String, GrayBuf>,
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
    let blend = match BlendMode::from_name(blend_str) {
        Some(m) => m,
        None => {
            *scene_supported = false;
            return Ok(CompiledOp::Unsupported(format!("blend:{blend_str}")));
        }
    };
    let shadow = parse_shadow(op.get("shadow"))?;

    match kind {
        "static" => {
            let asset_name = op.get("asset").and_then(|v| v.as_str()).ok_or("static missing asset")?;
            let asset = rgba_assets.get(asset_name).ok_or("static asset not loaded")?;
            let mask_ref = match &mask {
                Some(m) => Some(mask_assets.get(m).ok_or("static mask not loaded")?),
                None => None,
            };
            let has_shadow = shadow.is_some();
            let prep = prepare_static_op(asset, mask_ref, opacity, shadow.as_ref())?;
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
            let ns = op.get("native_size").and_then(|v| v.as_array()).ok_or("slot missing native_size")?;
            if ns.len() != 2 {
                return Err("slot native_size invalid".to_string());
            }
            let nw = ns[0].as_u64().ok_or("slot native width")? as usize;
            let nh = ns[1].as_u64().ok_or("slot native height")? as usize;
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
            let child_vals = op.get("ops").and_then(|v| v.as_array()).ok_or("group missing ops")?;
            let mut children = Vec::with_capacity(child_vals.len());
            for child in child_vals {
                children.push(compile_op(
                    child,
                    scene_w,
                    scene_h,
                    rgba_assets,
                    mask_assets,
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
            let (base, is_slot_base) = if let Some(base_op_val) = op.get("base_op") {
                let slot_base = base_op_val.get("kind").and_then(|v| v.as_str()) == Some("slot");
                let compiled_base = compile_op(
                    base_op_val,
                    scene_w,
                    scene_h,
                    rgba_assets,
                    mask_assets,
                    prepared_statics,
                    scene_supported,
                )?;
                (ClipBase::DynamicOp(Box::new(compiled_base)), slot_base)
            } else {
                let base_name = op.get("base").and_then(|v| v.as_str()).ok_or("clipstack missing base")?;
                if !rgba_assets.contains_key(base_name) {
                    return Err(format!("clipstack base asset missing: {base_name}"));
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
    for sc in scene_vals {
        if let Some(ops) = sc.get("ops").and_then(|v| v.as_array()) {
            collect_asset_names(ops, &mut rgba_set, &mut mask_set);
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

    let rgba_assets: HashMap<String, RgbaBuf> = rgba_pairs?.into_iter().collect();
    let mask_assets: HashMap<String, GrayBuf> = mask_pairs?.into_iter().collect();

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
                &rgba_assets,
                &mask_assets,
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

    Ok(LoadedTemplate {
        version,
        workbench,
        scenes,
        rgba_assets,
        mask_assets,
        prepared_statics,
    })
}
