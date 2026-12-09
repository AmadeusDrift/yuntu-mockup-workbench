//! Memory-safe C ABI exports for Python (`ctypes`, automatically releasing the GIL).
//! All pointers, lengths, overflows, and error paths are checked defensively without panicking.

use crate::artwork::{ArtworkSession, LoadArtworkError};
use crate::codec::encode_png_fast;
use crate::render::{render_scene, render_scene_prepared, RenderParams};
use crate::template::{load_template, LoadedTemplate};
use std::ffi::c_void;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::path::Path;
use std::slice;
use std::sync::Arc;

pub const ENGINE_VERSION: &str = "1.5.0";

pub const ERR_NULL_PTR: i32 = -1;
pub const ERR_INVALID_ARG: i32 = -2;
pub const ERR_LOAD_FAILED: i32 = -3;
pub const ERR_RENDER_FAILED: i32 = -4;
pub const ERR_BUFFER_TOO_SMALL: i32 = -5;
pub const ERR_ENCODE_FAILED: i32 = -6;
pub const ERR_FALLBACK_PYTHON: i32 = -7;
pub const ERR_PANIC: i32 = -99;

#[repr(C)]
pub struct HtcBuffer {
    pub ptr: *mut u8,
    pub len: usize,
    pub cap: usize,
}

impl HtcBuffer {
    fn empty() -> Self {
        Self { ptr: std::ptr::null_mut(), len: 0, cap: 0 }
    }

    fn from_vec(mut v: Vec<u8>) -> Self {
        let b = Self { ptr: v.as_mut_ptr(), len: v.len(), cap: v.capacity() };
        std::mem::forget(v);
        b
    }
}

unsafe fn write_err(err_buf: *mut u8, err_cap: usize, msg: &str) {
    if err_buf.is_null() || err_cap == 0 {
        return;
    }
    let bytes = msg.as_bytes();
    let n = bytes.len().min(err_cap - 1);
    let dst = slice::from_raw_parts_mut(err_buf, err_cap);
    dst[..n].copy_from_slice(&bytes[..n]);
    dst[n] = 0;
}

/// Free a Rust-allocated `HtcBuffer` returned by `htc_engine_info` or `htc_encode_png_fast`.
#[no_mangle]
pub unsafe extern "C" fn htc_free_buffer(buf: HtcBuffer) {
    let _ = catch_unwind(AssertUnwindSafe(|| {
        if !buf.ptr.is_null() && buf.cap > 0 && buf.len <= buf.cap {
            let _ = Vec::from_raw_parts(buf.ptr, buf.len, buf.cap);
        }
    }));
}

/// Return UTF-8 JSON describing engine version & capabilities. Must be freed with `htc_free_buffer`.
#[no_mangle]
pub unsafe extern "C" fn htc_engine_info() -> HtcBuffer {
    match catch_unwind(AssertUnwindSafe(|| {
        let info = format!(
            "{{\"version\":\"{ENGINE_VERSION}\",\"abi\":1,\"features\":[\"blend26\",\"blend_if\",\"perspective_catmull_rom\",\"clipstack\",\"pass_through\",\"drop_shadow\",\"curves_lut\",\"color_overlay_lut\",\"placement\",\"png_fast_phys\",\"artwork_session\",\"direct_png_load\"]}}"
        );
        HtcBuffer::from_vec(info.into_bytes())
    })) {
        Ok(b) => b,
        Err(_) => HtcBuffer::empty(),
    }
}

/// Load a compiled `template.json` and preload all PNG assets/masks/static shadows into an
/// immutable concurrent-safe handle (`Send + Sync`). Free with `htc_template_free`.
#[no_mangle]
pub unsafe extern "C" fn htc_template_load(
    manifest_path_utf8: *const u8,
    path_len: usize,
    out_handle: *mut *mut c_void,
    err_buf: *mut u8,
    err_cap: usize,
) -> i32 {
    match catch_unwind(AssertUnwindSafe(|| {
        if manifest_path_utf8.is_null() || out_handle.is_null() {
            write_err(err_buf, err_cap, "null pointer passed to htc_template_load");
            return ERR_NULL_PTR;
        }
        if path_len == 0 || path_len > 32_768 {
            write_err(err_buf, err_cap, "invalid manifest path length");
            return ERR_INVALID_ARG;
        }
        let path_bytes = slice::from_raw_parts(manifest_path_utf8, path_len);
        let Ok(path_str) = std::str::from_utf8(path_bytes) else {
            write_err(err_buf, err_cap, "manifest path is not valid UTF-8");
            return ERR_INVALID_ARG;
        };
        match load_template(Path::new(path_str)) {
            Ok(tpl) => {
                let boxed = Box::new(Arc::new(tpl));
                *out_handle = Box::into_raw(boxed) as *mut c_void;
                0
            }
            Err(e) => {
                *out_handle = std::ptr::null_mut();
                write_err(err_buf, err_cap, &e);
                ERR_LOAD_FAILED
            }
        }
    })) {
        Ok(code) => code,
        Err(_) => {
            write_err(err_buf, err_cap, "internal panic in htc_template_load");
            ERR_PANIC
        }
    }
}

/// Free a template handle previously created by `htc_template_load`.
#[no_mangle]
pub unsafe extern "C" fn htc_template_free(handle: *mut c_void) {
    let _ = catch_unwind(AssertUnwindSafe(|| {
        if !handle.is_null() {
            let _ = Box::from_raw(handle as *mut Arc<LoadedTemplate>);
        }
    }));
}

/// Create a per-product reusable `ArtworkSession` from an RGBA buffer once across all scenes.
/// Free with `htc_artwork_free`.
#[no_mangle]
pub unsafe extern "C" fn htc_artwork_from_rgba(
    rgba_ptr: *const u8,
    width: u32,
    height: u32,
    trim: u8,
    brightness: i32,
    out_handle: *mut *mut c_void,
    err_buf: *mut u8,
    err_cap: usize,
) -> i32 {
    match catch_unwind(AssertUnwindSafe(|| {
        if rgba_ptr.is_null() || out_handle.is_null() {
            write_err(err_buf, err_cap, "null pointer passed to htc_artwork_from_rgba");
            return ERR_NULL_PTR;
        }
        *out_handle = std::ptr::null_mut();
        let aw = width as usize;
        let ah = height as usize;
        if aw == 0 || ah == 0 || aw > 16_384 || ah > 16_384 {
            write_err(err_buf, err_cap, "invalid artwork dimensions");
            return ERR_INVALID_ARG;
        }
        let Some(byte_len) = aw.checked_mul(ah).and_then(|n| n.checked_mul(4)) else {
            write_err(err_buf, err_cap, "artwork buffer size overflow");
            return ERR_INVALID_ARG;
        };
        let slice_data = slice::from_raw_parts(rgba_ptr, byte_len);
        match ArtworkSession::from_rgba(slice_data, aw, ah, trim != 0, brightness) {
            Ok(sess) => {
                let boxed = Box::new(Arc::new(sess));
                *out_handle = Box::into_raw(boxed) as *mut c_void;
                0
            }
            Err(e) => {
                write_err(err_buf, err_cap, &e);
                ERR_LOAD_FAILED
            }
        }
    })) {
        Ok(code) => code,
        Err(_) => {
            write_err(err_buf, err_cap, "internal panic in htc_artwork_from_rgba");
            ERR_PANIC
        }
    }
}

/// Directly decode a standard sRGB PNG file into a reusable `ArtworkSession` inside Rust
/// (avoiding Python Pillow decoding and `tobytes()`). Returns `ERR_FALLBACK_PYTHON (-7)` if
/// the file is non-PNG, has an ICC profile (`iCCP`), has EXIF (`eXIf`), or exceeds direct bounds.
#[no_mangle]
pub unsafe extern "C" fn htc_artwork_load_file(
    path_utf8: *const u8,
    path_len: usize,
    preserve_alpha: u8,
    trim: u8,
    brightness: i32,
    out_handle: *mut *mut c_void,
    err_buf: *mut u8,
    err_cap: usize,
) -> i32 {
    match catch_unwind(AssertUnwindSafe(|| {
        if path_utf8.is_null() || out_handle.is_null() {
            write_err(err_buf, err_cap, "null pointer passed to htc_artwork_load_file");
            return ERR_NULL_PTR;
        }
        *out_handle = std::ptr::null_mut();
        if path_len == 0 || path_len > 32_768 {
            write_err(err_buf, err_cap, "invalid artwork path length");
            return ERR_INVALID_ARG;
        }
        let path_bytes = slice::from_raw_parts(path_utf8, path_len);
        let Ok(path_str) = std::str::from_utf8(path_bytes) else {
            write_err(err_buf, err_cap, "artwork path is not valid UTF-8");
            return ERR_INVALID_ARG;
        };
        match ArtworkSession::from_file(Path::new(path_str), preserve_alpha != 0, trim != 0, brightness) {
            Ok(sess) => {
                let boxed = Box::new(Arc::new(sess));
                *out_handle = Box::into_raw(boxed) as *mut c_void;
                0
            }
            Err(LoadArtworkError::FallbackPython(reason)) => {
                write_err(err_buf, err_cap, &reason);
                ERR_FALLBACK_PYTHON
            }
            Err(LoadArtworkError::Fatal(reason)) => {
                write_err(err_buf, err_cap, &reason);
                ERR_LOAD_FAILED
            }
        }
    })) {
        Ok(code) => code,
        Err(_) => {
            write_err(err_buf, err_cap, "internal panic in htc_artwork_load_file");
            ERR_PANIC
        }
    }
}

/// Free an `ArtworkSession` handle previously created by `htc_artwork_from_rgba` or `htc_artwork_load_file`.
#[no_mangle]
pub unsafe extern "C" fn htc_artwork_free(handle: *mut c_void) {
    let _ = catch_unwind(AssertUnwindSafe(|| {
        if !handle.is_null() {
            let _ = Box::from_raw(handle as *mut Arc<ArtworkSession>);
        }
    }));
}

/// Render one scene using a preloaded `LoadedTemplate` and a per-product reusable `ArtworkSession`
/// (which may be null for fixed/static-only scenes).
#[no_mangle]
pub unsafe extern "C" fn htc_render_scene_prepared(
    template_handle: *const c_void,
    scene_index: u32,
    artwork_handle: *const c_void,
    params_json: *const u8,
    params_len: usize,
    out_buf: *mut u8,
    out_cap: usize,
    out_w: *mut u32,
    out_h: *mut u32,
    out_channels: *mut u32,
    out_len: *mut usize,
    err_buf: *mut u8,
    err_cap: usize,
) -> i32 {
    match catch_unwind(AssertUnwindSafe(|| {
        if template_handle.is_null()
            || params_json.is_null()
            || out_buf.is_null()
            || out_w.is_null()
            || out_h.is_null()
            || out_channels.is_null()
            || out_len.is_null()
        {
            write_err(err_buf, err_cap, "null pointer passed to htc_render_scene_prepared");
            return ERR_NULL_PTR;
        }
        if params_len == 0 || params_len > 1_048_576 {
            write_err(err_buf, err_cap, "invalid params_json length");
            return ERR_INVALID_ARG;
        }
        let tpl: &Arc<LoadedTemplate> = &*(template_handle as *const Arc<LoadedTemplate>);
        let art_opt: Option<&ArtworkSession> = if artwork_handle.is_null() {
            None
        } else {
            let arc: &Arc<ArtworkSession> = &*(artwork_handle as *const Arc<ArtworkSession>);
            Some(arc.as_ref())
        };
        let params_bytes = slice::from_raw_parts(params_json, params_len);
        let Ok(params_str) = std::str::from_utf8(params_bytes) else {
            write_err(err_buf, err_cap, "params_json is not valid UTF-8");
            return ERR_INVALID_ARG;
        };
        let params: RenderParams = match serde_json::from_str(params_str) {
            Ok(p) => p,
            Err(e) => {
                write_err(err_buf, err_cap, &format!("invalid params_json: {e}"));
                return ERR_INVALID_ARG;
            }
        };

        match render_scene_prepared(tpl, scene_index as usize, art_opt, &params) {
            Ok(rendered) => {
                if rendered.data.len() > out_cap {
                    *out_w = rendered.width as u32;
                    *out_h = rendered.height as u32;
                    *out_channels = rendered.channels as u32;
                    *out_len = rendered.data.len();
                    write_err(err_buf, err_cap, "output buffer too small");
                    return ERR_BUFFER_TOO_SMALL;
                }
                let dst = slice::from_raw_parts_mut(out_buf, rendered.data.len());
                dst.copy_from_slice(&rendered.data);
                *out_w = rendered.width as u32;
                *out_h = rendered.height as u32;
                *out_channels = rendered.channels as u32;
                *out_len = rendered.data.len();
                0
            }
            Err(e) => {
                write_err(err_buf, err_cap, &e);
                ERR_RENDER_FAILED
            }
        }
    })) {
        Ok(code) => code,
        Err(_) => {
            write_err(err_buf, err_cap, "internal panic in htc_render_scene_prepared");
            ERR_PANIC
        }
    }
}

/// Render one scene from a preloaded template handle into a caller-supplied output buffer.
/// Safe for concurrent calls across multiple threads sharing the same `template_handle`.
#[no_mangle]
pub unsafe extern "C" fn htc_render_scene_rgba(
    template_handle: *const c_void,
    scene_index: u32,
    artwork_rgba: *const u8,
    artwork_w: u32,
    artwork_h: u32,
    params_json: *const u8,
    params_len: usize,
    out_buf: *mut u8,
    out_cap: usize,
    out_w: *mut u32,
    out_h: *mut u32,
    out_channels: *mut u32,
    out_len: *mut usize,
    err_buf: *mut u8,
    err_cap: usize,
) -> i32 {
    match catch_unwind(AssertUnwindSafe(|| {
        if template_handle.is_null()
            || params_json.is_null()
            || out_buf.is_null()
            || out_w.is_null()
            || out_h.is_null()
            || out_channels.is_null()
            || out_len.is_null()
        {
            write_err(err_buf, err_cap, "null pointer passed to htc_render_scene_rgba");
            return ERR_NULL_PTR;
        }
        if params_len == 0 || params_len > 1_048_576 {
            write_err(err_buf, err_cap, "invalid params_json length");
            return ERR_INVALID_ARG;
        }
        let tpl: &Arc<LoadedTemplate> = &*(template_handle as *const Arc<LoadedTemplate>);
        let params_bytes = slice::from_raw_parts(params_json, params_len);
        let Ok(params_str) = std::str::from_utf8(params_bytes) else {
            write_err(err_buf, err_cap, "params_json is not valid UTF-8");
            return ERR_INVALID_ARG;
        };
        let params: RenderParams = match serde_json::from_str(params_str) {
            Ok(p) => p,
            Err(e) => {
                write_err(err_buf, err_cap, &format!("invalid params_json: {e}"));
                return ERR_INVALID_ARG;
            }
        };

        let art_opt = if artwork_rgba.is_null() {
            if artwork_w != 0 || artwork_h != 0 {
                write_err(err_buf, err_cap, "artwork pointer is null with non-zero size");
                return ERR_NULL_PTR;
            }
            None
        } else {
            let aw = artwork_w as usize;
            let ah = artwork_h as usize;
            if aw == 0 || ah == 0 || aw > 32_768 || ah > 32_768 {
                write_err(err_buf, err_cap, "invalid artwork dimensions");
                return ERR_INVALID_ARG;
            }
            let Some(art_bytes) = aw.checked_mul(ah).and_then(|n| n.checked_mul(4)) else {
                write_err(err_buf, err_cap, "artwork buffer size overflow");
                return ERR_INVALID_ARG;
            };
            Some((slice::from_raw_parts(artwork_rgba, art_bytes), aw, ah))
        };

        match render_scene(tpl, scene_index as usize, art_opt, &params) {
            Ok(rendered) => {
                if rendered.data.len() > out_cap {
                    *out_w = rendered.width as u32;
                    *out_h = rendered.height as u32;
                    *out_channels = rendered.channels as u32;
                    *out_len = rendered.data.len();
                    write_err(err_buf, err_cap, "output buffer too small");
                    return ERR_BUFFER_TOO_SMALL;
                }
                let dst = slice::from_raw_parts_mut(out_buf, rendered.data.len());
                dst.copy_from_slice(&rendered.data);
                *out_w = rendered.width as u32;
                *out_h = rendered.height as u32;
                *out_channels = rendered.channels as u32;
                *out_len = rendered.data.len();
                0
            }
            Err(e) => {
                write_err(err_buf, err_cap, &e);
                ERR_RENDER_FAILED
            }
        }
    })) {
        Ok(code) => code,
        Err(_) => {
            write_err(err_buf, err_cap, "internal panic in htc_render_scene_rgba");
            ERR_PANIC
        }
    }
}

/// Fast PNG encoding (`fdeflate` + `pHYs` DPI chunk). Output buffer must be freed with `htc_free_buffer`.
#[no_mangle]
pub unsafe extern "C" fn htc_encode_png_fast(
    pixels: *const u8,
    width: u32,
    height: u32,
    channels: u32,
    dpi: u32,
    out_buf: *mut HtcBuffer,
    err_buf: *mut u8,
    err_cap: usize,
) -> i32 {
    match catch_unwind(AssertUnwindSafe(|| {
        if pixels.is_null() || out_buf.is_null() {
            write_err(err_buf, err_cap, "null pointer passed to htc_encode_png_fast");
            return ERR_NULL_PTR;
        }
        *out_buf = HtcBuffer::empty();
        if width == 0 || height == 0 || (channels != 3 && channels != 4) {
            write_err(err_buf, err_cap, "invalid dimensions or channel count");
            return ERR_INVALID_ARG;
        }
        let Some(byte_len) = (width as usize)
            .checked_mul(height as usize)
            .and_then(|n| n.checked_mul(channels as usize))
        else {
            write_err(err_buf, err_cap, "pixel buffer length overflow");
            return ERR_INVALID_ARG;
        };
        let src = slice::from_raw_parts(pixels, byte_len);
        match encode_png_fast(src, width, height, channels, dpi) {
            Ok(encoded) => {
                *out_buf = HtcBuffer::from_vec(encoded);
                0
            }
            Err(e) => {
                write_err(err_buf, err_cap, &e);
                ERR_ENCODE_FAILED
            }
        }
    })) {
        Ok(code) => code,
        Err(_) => {
            write_err(err_buf, err_cap, "internal panic in htc_encode_png_fast");
            ERR_PANIC
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_ffi_info_and_null_guards() {
        unsafe {
            let buf = htc_engine_info();
            assert!(!buf.ptr.is_null() && buf.len > 0);
            let s = std::str::from_utf8(slice::from_raw_parts(buf.ptr, buf.len)).unwrap();
            assert!(s.contains("\"1.5.0\""));
            htc_free_buffer(buf);

            let mut handle: *mut c_void = std::ptr::null_mut();
            let mut err = [0u8; 128];
            let rc = htc_template_load(std::ptr::null(), 0, &mut handle, err.as_mut_ptr(), err.len());
            assert_eq!(rc, ERR_NULL_PTR);

            let mut out_w = 0u32;
            let mut out_h = 0u32;
            let mut out_c = 0u32;
            let mut out_l = 0usize;
            let rc2 = htc_render_scene_rgba(
                std::ptr::null(),
                0,
                std::ptr::null(),
                0,
                0,
                std::ptr::null(),
                0,
                std::ptr::null_mut(),
                0,
                &mut out_w,
                &mut out_h,
                &mut out_c,
                &mut out_l,
                err.as_mut_ptr(),
                err.len(),
            );
            assert_eq!(rc2, ERR_NULL_PTR);

            let mut png_out = HtcBuffer::empty();
            let rc3 = htc_encode_png_fast(std::ptr::null(), 4, 4, 4, 72, &mut png_out, err.as_mut_ptr(), err.len());
            assert_eq!(rc3, ERR_NULL_PTR);
            htc_free_buffer(png_out);
            htc_template_free(std::ptr::null_mut());

            let mut art_h: *mut c_void = std::ptr::null_mut();
            let rc4 = htc_artwork_from_rgba(std::ptr::null(), 4, 4, 0, 0, &mut art_h, err.as_mut_ptr(), err.len());
            assert_eq!(rc4, ERR_NULL_PTR);
            let rc5 = htc_artwork_load_file(std::ptr::null(), 0, 1, 0, 0, &mut art_h, err.as_mut_ptr(), err.len());
            assert_eq!(rc5, ERR_NULL_PTR);
            let rc6 = htc_render_scene_prepared(
                std::ptr::null(),
                0,
                std::ptr::null(),
                std::ptr::null(),
                0,
                std::ptr::null_mut(),
                0,
                &mut out_w,
                &mut out_h,
                &mut out_c,
                &mut out_l,
                err.as_mut_ptr(),
                err.len(),
            );
            assert_eq!(rc6, ERR_NULL_PTR);
            htc_artwork_free(std::ptr::null_mut());
        }
    }
}
