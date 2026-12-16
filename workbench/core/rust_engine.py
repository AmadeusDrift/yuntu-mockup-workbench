"""Optional Rust native mockup engine (`htc_native_core.dll`) FFI bridge.

Provides lazy, thread-safe DLL loading, template handle preloading, single-FFI
scene compositing (ctypes automatically releases the GIL), fast PNG encoding
with pHYs DPI metadata, Win32 worker thread priority tuning, and transparent
per-scene capability checks with seamless Python fallback.
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import sys
import threading
from pathlib import Path
from PIL import Image

from blend_modes import SUPPORTED_MODES

_LOGGER = logging.getLogger(__name__)
_ENGINE_VERSION_FALLBACK = '1.5.0'
_NATIVE_DIR = Path(__file__).resolve().parent.parent / 'native'


def _default_library_filename(platform: str | None = None) -> str:
    plat = (sys.platform if platform is None else platform).lower()
    if plat in ('win32', 'cygwin', 'msys'):
        return 'htc_native_core.dll'
    if plat == 'darwin':
        return 'libhtc_native_core.dylib'
    return 'libhtc_native_core.so'


def _resolve_library_path() -> tuple[Path, bool]:
    override = os.environ.get('HTC_NATIVE_CORE_PATH', '').strip()
    if override:
        return Path(override), True
    return _NATIVE_DIR / _default_library_filename(), False


_DLL_PATH = _NATIVE_DIR / _default_library_filename()
_ERR_BUF_SIZE = 512
_ERR_FALLBACK_PYTHON = -7

_LOAD_LOCK = threading.Lock()
_LOAD_ATTEMPTED = False
_LIB = None
_ENGINE_INFO_CACHE = None

_THREAD_PRIORITY_BELOW_NORMAL = -1
_THREAD_PRIORITY_NORMAL = 0


class RustEngineError(RuntimeError):
    """Raised when the native Rust engine reports an error."""


class RustFallbackNeeded(RustEngineError):
    """Raised when direct Rust file loading requests Pillow fallback (e.g. non-PNG, ICC, EXIF)."""


class _HtcBuffer(ctypes.Structure):
    _fields_ = [
        ('ptr', ctypes.c_void_p),
        ('len', ctypes.c_size_t),
        ('cap', ctypes.c_size_t),
    ]


def _configure_prototypes(lib: ctypes.CDLL) -> None:
    lib.htc_engine_info.argtypes = []
    lib.htc_engine_info.restype = _HtcBuffer

    lib.htc_free_buffer.argtypes = [_HtcBuffer]
    lib.htc_free_buffer.restype = None

    lib.htc_template_load.argtypes = [
        ctypes.c_char_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_char_p,
        ctypes.c_size_t,
    ]
    lib.htc_template_load.restype = ctypes.c_int32

    lib.htc_template_free.argtypes = [ctypes.c_void_p]
    lib.htc_template_free.restype = None

    lib.htc_artwork_from_rgba.argtypes = [
        ctypes.c_void_p,                  # rgba_ptr
        ctypes.c_uint32,                  # width
        ctypes.c_uint32,                  # height
        ctypes.c_uint8,                   # trim
        ctypes.c_int32,                   # brightness
        ctypes.POINTER(ctypes.c_void_p),  # out_handle
        ctypes.c_char_p,                  # err_buf
        ctypes.c_size_t,                  # err_cap
    ]
    lib.htc_artwork_from_rgba.restype = ctypes.c_int32

    lib.htc_artwork_load_file.argtypes = [
        ctypes.c_char_p,                  # path_utf8
        ctypes.c_size_t,                  # path_len
        ctypes.c_uint8,                   # preserve_alpha
        ctypes.c_uint8,                   # trim
        ctypes.c_int32,                   # brightness
        ctypes.POINTER(ctypes.c_void_p),  # out_handle
        ctypes.c_char_p,                  # err_buf
        ctypes.c_size_t,                  # err_cap
    ]
    lib.htc_artwork_load_file.restype = ctypes.c_int32

    lib.htc_artwork_free.argtypes = [ctypes.c_void_p]
    lib.htc_artwork_free.restype = None

    lib.htc_render_scene_prepared.argtypes = [
        ctypes.c_void_p,                  # template_handle
        ctypes.c_uint32,                  # scene_index
        ctypes.c_void_p,                  # artwork_handle (nullable)
        ctypes.c_char_p,                  # params_json
        ctypes.c_size_t,                  # params_len
        ctypes.c_void_p,                  # out_buf
        ctypes.c_size_t,                  # out_cap
        ctypes.POINTER(ctypes.c_uint32),  # out_w
        ctypes.POINTER(ctypes.c_uint32),  # out_h
        ctypes.POINTER(ctypes.c_uint32),  # out_channels
        ctypes.POINTER(ctypes.c_size_t),  # out_len
        ctypes.c_char_p,                  # err_buf
        ctypes.c_size_t,                  # err_cap
    ]
    lib.htc_render_scene_prepared.restype = ctypes.c_int32

    lib.htc_render_scene_rgba.argtypes = [
        ctypes.c_void_p,                  # template_handle
        ctypes.c_uint32,                  # scene_index
        ctypes.c_void_p,                  # artwork_rgba
        ctypes.c_uint32,                  # artwork_w
        ctypes.c_uint32,                  # artwork_h
        ctypes.c_char_p,                  # params_json
        ctypes.c_size_t,                  # params_len
        ctypes.c_void_p,                  # out_buf
        ctypes.c_size_t,                  # out_cap
        ctypes.POINTER(ctypes.c_uint32),  # out_w
        ctypes.POINTER(ctypes.c_uint32),  # out_h
        ctypes.POINTER(ctypes.c_uint32),  # out_channels
        ctypes.POINTER(ctypes.c_size_t),  # out_len
        ctypes.c_char_p,                  # err_buf
        ctypes.c_size_t,                  # err_cap
    ]
    lib.htc_render_scene_rgba.restype = ctypes.c_int32

    lib.htc_encode_png_fast.argtypes = [
        ctypes.c_void_p,                  # pixels
        ctypes.c_uint32,                  # width
        ctypes.c_uint32,                  # height
        ctypes.c_uint32,                  # channels
        ctypes.c_uint32,                  # dpi
        ctypes.POINTER(_HtcBuffer),       # out_buf
        ctypes.c_char_p,                  # err_buf
        ctypes.c_size_t,                  # err_cap
    ]
    lib.htc_encode_png_fast.restype = ctypes.c_int32


def _load_library():
    global _LOAD_ATTEMPTED, _LIB, _ENGINE_INFO_CACHE
    if _LOAD_ATTEMPTED:
        return _LIB
    with _LOAD_LOCK:
        if _LOAD_ATTEMPTED:
            return _LIB
        _LOAD_ATTEMPTED = True
        lib_path, from_env = _resolve_library_path()
        try:
            exists = lib_path.is_file()
        except OSError as exc:
            _LOGGER.warning(
                'Failed to inspect native library path (%s); falling back to Python renderer: %s',
                lib_path,
                exc,
            )
            return None
        if not exists:
            if from_env:
                _LOGGER.warning(
                    'HTC_NATIVE_CORE_PATH points to a missing native library (%s); falling back to Python renderer',
                    lib_path,
                )
            return None
        try:
            lib = ctypes.CDLL(str(lib_path))
            _configure_prototypes(lib)
            buf = lib.htc_engine_info()
            try:
                if not buf.ptr or not buf.len:
                    _LOGGER.warning(
                        'Native library (%s) returned empty engine info; falling back to Python renderer',
                        lib_path,
                    )
                    return None
                raw = ctypes.string_at(buf.ptr, buf.len)
                info = json.loads(raw.decode('utf-8'))
                if not isinstance(info, dict) or not info.get('version'):
                    _LOGGER.warning(
                        'Native library (%s) returned invalid engine info; falling back to Python renderer',
                        lib_path,
                    )
                    return None
            finally:
                lib.htc_free_buffer(buf)
            _ENGINE_INFO_CACHE = info
            _LIB = lib
            return _LIB
        except Exception as exc:
            _LOGGER.warning(
                'Failed to load native library (%s); falling back to Python renderer: %s',
                lib_path,
                exc,
            )
            _LIB = None
            _ENGINE_INFO_CACHE = None
            return None


def is_available() -> bool:
    """Return True if `htc_native_core.dll` is loaded and healthy."""
    return _load_library() is not None


def engine_version() -> str:
    _load_library()
    if isinstance(_ENGINE_INFO_CACHE, dict) and _ENGINE_INFO_CACHE.get('version'):
        return str(_ENGINE_INFO_CACHE['version'])
    return _ENGINE_VERSION_FALLBACK


def engine_info(settings=None) -> dict:
    """Return the read-only `renderEngine` status structure for `/api/state` and `/api/progress`."""
    settings = settings if isinstance(settings, dict) else {}
    mode = settings.get('engine_mode', 'auto')
    if not isinstance(mode, str) or mode not in ('auto', 'python'):
        mode = 'auto'
    perf_mode = settings.get('performance_mode', 'balanced')
    if not isinstance(perf_mode, str) or perf_mode not in ('balanced', 'turbo'):
        perf_mode = 'balanced'
    available = is_available()
    active = 'rust' if (available and mode != 'python') else 'python'
    return {
        'available': available,
        'active': active,
        'version': engine_version(),
        'mode': mode,
        'performanceMode': perf_mode,
    }


def _inspect_ops(ops):
    supported = True
    has_slot = False
    has_static_shadow = False
    for op in ops:
        if not isinstance(op, dict):
            return False, False, False
        kind = op.get('kind')
        if kind not in ('static', 'slot', 'group', 'clipstack'):
            return False, False, False
        if op.get('dimension_axis') or op.get('unmatched_asset'):
            return False, False, False
        blend = op.get('blend', 'normal')
        if blend == 'pass_through':
            if kind != 'group':
                return False, False, False
        elif not isinstance(blend, str) or blend not in SUPPORTED_MODES:
            return False, False, False
        if kind == 'static' and op.get('shadow'):
            has_static_shadow = True
        if kind == 'slot':
            has_slot = True
            if (op.get('warp') or op.get('gaussian_filter') or op.get('stake')
                    or op.get('artwork_role') or op.get('preview_native_size')):
                return False, False, False
        if kind in ('group', 'clipstack'):
            ok, sub_slot, sub_shadow = _inspect_ops(op.get('ops', ()))
            if not ok:
                return False, False, False
            has_slot = has_slot or sub_slot
            has_static_shadow = has_static_shadow or sub_shadow
        if op.get('base_op'):
            ok, sub_slot, sub_shadow = _inspect_ops((op['base_op'],))
            if not ok:
                return False, False, False
            has_slot = has_slot or sub_slot
            has_static_shadow = has_static_shadow or sub_shadow
    return supported, has_slot, has_static_shadow


def can_render_scene(template_data, scene, artwork, settings=None) -> bool:
    """Decide whether one scene can be rendered by the Rust engine.

    Any unsupported PSD feature, triptych artwork, chain/stake accessory scene,
    legacy version <= 3 cache, or `engine_mode == 'python'` seamlessly returns
    False so the caller falls back to the pure-Python renderer. Transparent
    acrylic edges (`acrylic=True`) are preprocessed once per product and
    rendered natively in Rust whenever the scene has no unsupported ops.
    """
    if not is_available():
        return False
    opts = settings if isinstance(settings, dict) else {}
    if opts.get('engine_mode', 'auto') == 'python':
        return False
    if not isinstance(template_data, dict) or template_data.get('version', 0) <= 3:
        return False
    if isinstance(artwork, dict):
        return False
    if not isinstance(scene, dict):
        return False
    ok, has_slot, has_static_shadow = _inspect_ops(scene.get('ops', ()))
    if not ok:
        return False
    # Static-only scenes with drop shadows already have exact pre-baked Pillow
    # shadow bitmaps in Renderer._static_layers; keep bit-exact Python output.
    if has_static_shadow and not has_slot:
        return False
    return True


class RustArtworkSession:
    """Thread-safe per-product Rust `ArtworkSession` handle reused across all scenes."""

    def __init__(self, lib, handle: ctypes.c_void_p):
        self._lib = lib
        self._lock = threading.Lock()
        self._in_flight = 0
        self._closing = False
        self._handle = handle

    @classmethod
    def from_file(
        cls,
        path,
        *,
        preserve_alpha: bool = True,
        trim: bool = False,
        brightness: int = 0,
    ) -> 'RustArtworkSession':
        lib = _load_library()
        if lib is None:
            raise RustFallbackNeeded('Rust native engine is unavailable')
        path_bytes = str(Path(path).resolve()).encode('utf-8')
        handle = ctypes.c_void_p()
        err_buf = ctypes.create_string_buffer(_ERR_BUF_SIZE)
        rc = lib.htc_artwork_load_file(
            path_bytes,
            len(path_bytes),
            1 if preserve_alpha else 0,
            1 if trim else 0,
            int(brightness),
            ctypes.byref(handle),
            err_buf,
            _ERR_BUF_SIZE,
        )
        if rc == _ERR_FALLBACK_PYTHON:
            msg = err_buf.value.decode('utf-8', errors='replace') or 'fallback to Pillow'
            raise RustFallbackNeeded(msg)
        if rc != 0 or not handle.value:
            msg = err_buf.value.decode('utf-8', errors='replace') or f'htc_artwork_load_file failed ({rc})'
            raise RustEngineError(msg)
        return cls(lib, handle)

    @classmethod
    def from_image(
        cls,
        artwork: Image.Image,
        *,
        trim: bool = False,
        brightness: int = 0,
    ) -> 'RustArtworkSession':
        lib = _load_library()
        if lib is None:
            raise RustEngineError('Rust native engine is unavailable')
        rgba = artwork if artwork.mode == 'RGBA' else artwork.convert('RGBA')
        try:
            art_w, art_h = rgba.size
            art_bytes = rgba.tobytes('raw', 'RGBA')
        finally:
            if rgba is not artwork:
                rgba.close()
        art_ptr = ctypes.cast(ctypes.c_char_p(art_bytes), ctypes.c_void_p)
        handle = ctypes.c_void_p()
        err_buf = ctypes.create_string_buffer(_ERR_BUF_SIZE)
        rc = lib.htc_artwork_from_rgba(
            art_ptr,
            int(art_w),
            int(art_h),
            1 if trim else 0,
            int(brightness),
            ctypes.byref(handle),
            err_buf,
            _ERR_BUF_SIZE,
        )
        if rc != 0 or not handle.value:
            msg = err_buf.value.decode('utf-8', errors='replace') or f'htc_artwork_from_rgba failed ({rc})'
            raise RustEngineError(msg)
        return cls(lib, handle)

    @property
    def is_open(self) -> bool:
        with self._lock:
            return bool(self._handle.value) and not self._closing

    def _acquire(self) -> ctypes.c_void_p:
        with self._lock:
            if self._closing or not self._handle.value:
                raise RustEngineError('RustArtworkSession is closed')
            self._in_flight += 1
            return self._handle

    def _release(self) -> None:
        handle_to_free = None
        with self._lock:
            self._in_flight -= 1
            if self._closing and self._in_flight == 0 and self._handle.value:
                handle_to_free = self._handle
                self._handle = ctypes.c_void_p()
        if handle_to_free is not None and self._lib is not None:
            self._lib.htc_artwork_free(handle_to_free)

    def close(self) -> None:
        handle_to_free = None
        with self._lock:
            self._closing = True
            if self._in_flight == 0 and self._handle.value:
                handle_to_free = self._handle
                self._handle = ctypes.c_void_p()
        if handle_to_free is not None and self._lib is not None:
            self._lib.htc_artwork_free(handle_to_free)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class RustTemplateHandle:
    """Thread-safe wrapper around a preloaded Rust `LoadedTemplate` handle."""

    def __init__(self, manifest_path):
        lib = _load_library()
        if lib is None:
            raise RustEngineError('Rust native engine is unavailable')
        self._lib = lib
        self._lock = threading.Lock()
        self._in_flight = 0
        self._closing = False
        self._handle = ctypes.c_void_p()

        path_bytes = str(Path(manifest_path).resolve()).encode('utf-8')
        err_buf = ctypes.create_string_buffer(_ERR_BUF_SIZE)
        rc = lib.htc_template_load(
            path_bytes,
            len(path_bytes),
            ctypes.byref(self._handle),
            err_buf,
            _ERR_BUF_SIZE,
        )
        if rc != 0 or not self._handle.value:
            msg = err_buf.value.decode('utf-8', errors='replace') or f'htc_template_load failed ({rc})'
            self._handle = ctypes.c_void_p()
            raise RustEngineError(msg)

    @property
    def is_open(self) -> bool:
        with self._lock:
            return bool(self._handle.value) and not self._closing

    def close(self) -> None:
        handle_to_free = None
        with self._lock:
            self._closing = True
            if self._in_flight == 0 and self._handle.value:
                handle_to_free = self._handle
                self._handle = ctypes.c_void_p()
        if handle_to_free is not None and self._lib is not None:
            self._lib.htc_template_free(handle_to_free)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def render_scene(
        self,
        scene_index: int,
        scene: dict,
        artwork,
        *,
        fit: str = 'auto',
        fit_policy: int = 2,
        orientation: str = 'original',
        rotation: float = 0.0,
        scale: float = 100.0,
        offset_x: float = 0.0,
        offset_y: float = 0.0,
        trim: bool = False,
        brightness: int = 0,
        target_width: int = 0,
        target_height: int = 0,
        output_format: str = 'rgba',
        normal_print_blend: bool = True,
        allow_placement_overflow: bool | None = None,
        performance_mode: str = 'balanced',
        inner_parallel: bool | None = None,
        disable_clip_roi: bool = False,
        disable_prescale: bool = False,
    ) -> Image.Image:
        with self._lock:
            if self._closing or not self._handle.value:
                raise RustEngineError('RustTemplateHandle is closed')
            self._in_flight += 1
            handle = self._handle

        try:
            if artwork is None:
                art_bytes = None
                art_ptr = ctypes.c_void_p(0)
                art_w = 0
                art_h = 0
            else:
                rgba = artwork if artwork.mode == 'RGBA' else artwork.convert('RGBA')
                try:
                    art_w, art_h = rgba.size
                    art_bytes = rgba.tobytes('raw', 'RGBA')
                finally:
                    if rgba is not artwork:
                        rgba.close()
                art_ptr = ctypes.cast(ctypes.c_char_p(art_bytes), ctypes.c_void_p)

            fmt = 'rgb' if output_format in ('jpg', 'rgb') else 'rgba'
            channels = 3 if fmt == 'rgb' else 4
            expect_w = target_width if (target_width > 0 and target_height > 0) else int(scene['width'])
            expect_h = target_height if (target_width > 0 and target_height > 0) else int(scene['height'])
            cap = expect_w * expect_h * channels
            out_buf = bytearray(cap)
            out_array = (ctypes.c_ubyte * cap).from_buffer(out_buf)

            perf = performance_mode if isinstance(performance_mode, str) and performance_mode in ('balanced', 'turbo') else 'balanced'
            payload = {
                'fit': fit,
                'fit_policy': int(fit_policy),
                'orientation': orientation,
                'rotation': float(rotation),
                'scale': float(scale),
                'offset_x': float(offset_x),
                'offset_y': float(offset_y),
                'trim': bool(trim),
                'brightness': int(brightness),
                'target_width': int(target_width),
                'target_height': int(target_height),
                'output_format': fmt,
                'normal_print_blend': bool(normal_print_blend),
                'performance_mode': perf,
            }
            if allow_placement_overflow is not None:
                payload['allow_placement_overflow'] = bool(allow_placement_overflow)
            if inner_parallel is not None:
                payload['inner_parallel'] = bool(inner_parallel)
            if disable_clip_roi:
                payload['disable_clip_roi'] = True
            if disable_prescale:
                payload['disable_prescale'] = True
            params_bytes = json.dumps(payload, separators=(',', ':')).encode('utf-8')

            out_w = ctypes.c_uint32(0)
            out_h = ctypes.c_uint32(0)
            out_ch = ctypes.c_uint32(0)
            out_len = ctypes.c_size_t(0)
            err_buf = ctypes.create_string_buffer(_ERR_BUF_SIZE)

            rc = self._lib.htc_render_scene_rgba(
                handle,
                int(scene_index),
                art_ptr,
                int(art_w),
                int(art_h),
                params_bytes,
                len(params_bytes),
                ctypes.addressof(out_array),
                cap,
                ctypes.byref(out_w),
                ctypes.byref(out_h),
                ctypes.byref(out_ch),
                ctypes.byref(out_len),
                err_buf,
                _ERR_BUF_SIZE,
            )
            # Release buffer export before handing `out_buf` to Pillow.
            del out_array
            if rc != 0:
                msg = err_buf.value.decode('utf-8', errors='replace') or f'htc_render_scene_rgba failed ({rc})'
                raise RustEngineError(msg)

            mode = 'RGB' if out_ch.value == 3 else 'RGBA'
            # Zero-copy view into `out_buf`, keeping buffer alive via Pillow image reference.
            return Image.frombuffer(mode, (int(out_w.value), int(out_h.value)), out_buf, 'raw', mode, 0, 1)
        finally:
            handle_to_free = None
            with self._lock:
                self._in_flight -= 1
                if self._closing and self._in_flight == 0 and self._handle.value:
                    handle_to_free = self._handle
                    self._handle = ctypes.c_void_p()
            if handle_to_free is not None:
                self._lib.htc_template_free(handle_to_free)

    def render_scene_prepared(
        self,
        scene_index: int,
        scene: dict,
        artwork_session: RustArtworkSession | None,
        *,
        fit: str = 'auto',
        fit_policy: int = 2,
        orientation: str = 'original',
        rotation: float = 0.0,
        scale: float = 100.0,
        offset_x: float = 0.0,
        offset_y: float = 0.0,
        target_width: int = 0,
        target_height: int = 0,
        output_format: str = 'rgba',
        normal_print_blend: bool = True,
        allow_placement_overflow: bool | None = None,
        performance_mode: str = 'balanced',
        inner_parallel: bool | None = None,
        disable_clip_roi: bool = False,
        disable_prescale: bool = False,
    ) -> Image.Image:
        with self._lock:
            if self._closing or not self._handle.value:
                raise RustEngineError('RustTemplateHandle is closed')
            self._in_flight += 1
            tpl_handle = self._handle

        art_handle = ctypes.c_void_p(0)
        acquired_art = False
        try:
            if artwork_session is not None:
                art_handle = artwork_session._acquire()
                acquired_art = True

            fmt = 'rgb' if output_format in ('jpg', 'rgb') else 'rgba'
            channels = 3 if fmt == 'rgb' else 4
            expect_w = target_width if (target_width > 0 and target_height > 0) else int(scene['width'])
            expect_h = target_height if (target_width > 0 and target_height > 0) else int(scene['height'])
            cap = expect_w * expect_h * channels
            out_buf = bytearray(cap)
            out_array = (ctypes.c_ubyte * cap).from_buffer(out_buf)

            perf = performance_mode if isinstance(performance_mode, str) and performance_mode in ('balanced', 'turbo') else 'balanced'
            payload = {
                'fit': fit,
                'fit_policy': int(fit_policy),
                'orientation': orientation,
                'rotation': float(rotation),
                'scale': float(scale),
                'offset_x': float(offset_x),
                'offset_y': float(offset_y),
                'trim': False,
                'brightness': 0,
                'target_width': int(target_width),
                'target_height': int(target_height),
                'output_format': fmt,
                'normal_print_blend': bool(normal_print_blend),
                'performance_mode': perf,
            }
            if allow_placement_overflow is not None:
                payload['allow_placement_overflow'] = bool(allow_placement_overflow)
            if inner_parallel is not None:
                payload['inner_parallel'] = bool(inner_parallel)
            if disable_clip_roi:
                payload['disable_clip_roi'] = True
            if disable_prescale:
                payload['disable_prescale'] = True
            params_bytes = json.dumps(payload, separators=(',', ':')).encode('utf-8')

            out_w = ctypes.c_uint32(0)
            out_h = ctypes.c_uint32(0)
            out_ch = ctypes.c_uint32(0)
            out_len = ctypes.c_size_t(0)
            err_buf = ctypes.create_string_buffer(_ERR_BUF_SIZE)

            rc = self._lib.htc_render_scene_prepared(
                tpl_handle,
                int(scene_index),
                art_handle,
                params_bytes,
                len(params_bytes),
                ctypes.addressof(out_array),
                cap,
                ctypes.byref(out_w),
                ctypes.byref(out_h),
                ctypes.byref(out_ch),
                ctypes.byref(out_len),
                err_buf,
                _ERR_BUF_SIZE,
            )
            del out_array
            if rc != 0:
                msg = err_buf.value.decode('utf-8', errors='replace') or f'htc_render_scene_prepared failed ({rc})'
                raise RustEngineError(msg)

            mode = 'RGB' if out_ch.value == 3 else 'RGBA'
            return Image.frombuffer(mode, (int(out_w.value), int(out_h.value)), out_buf, 'raw', mode, 0, 1)
        finally:
            if acquired_art and artwork_session is not None:
                artwork_session._release()
            handle_to_free = None
            with self._lock:
                self._in_flight -= 1
                if self._closing and self._in_flight == 0 and self._handle.value:
                    handle_to_free = self._handle
                    self._handle = ctypes.c_void_p()
            if handle_to_free is not None:
                self._lib.htc_template_free(handle_to_free)


_DEFAULT_HANDLE_RENDER_SCENE = RustTemplateHandle.render_scene


def encode_png_fast_bytes(image: Image.Image, dpi: int = 72) -> bytes:
    """Encode a Pillow RGB/RGBA image via Rust `htc_encode_png_fast` (fdeflate + pHYs DPI)."""
    lib = _load_library()
    if lib is None:
        raise RustEngineError('Rust native engine is unavailable')
    if image.mode in ('RGB', 'RGBA'):
        prepared = image
    else:
        prepared = image.convert('RGBA')
    try:
        channels = 3 if prepared.mode == 'RGB' else 4
        raw = prepared.tobytes('raw', prepared.mode)
        w, h = prepared.size
    finally:
        if prepared is not image:
            prepared.close()

    ptr = ctypes.cast(ctypes.c_char_p(raw), ctypes.c_void_p)
    out_buf = _HtcBuffer()
    err_buf = ctypes.create_string_buffer(_ERR_BUF_SIZE)
    rc = lib.htc_encode_png_fast(
        ptr,
        int(w),
        int(h),
        int(channels),
        int(max(0, dpi)),
        ctypes.byref(out_buf),
        err_buf,
        _ERR_BUF_SIZE,
    )
    try:
        if rc != 0 or not out_buf.ptr or not out_buf.len:
            msg = err_buf.value.decode('utf-8', errors='replace') or f'htc_encode_png_fast failed ({rc})'
            raise RustEngineError(msg)
        return ctypes.string_at(out_buf.ptr, out_buf.len)
    finally:
        if out_buf.ptr:
            lib.htc_free_buffer(out_buf)


def save_png_fast(image: Image.Image, path, dpi: int = 72) -> None:
    """Write a fast Rust-encoded PNG with exact pHYs DPI metadata."""
    data = encode_png_fast_bytes(image, dpi=dpi)
    with open(path, 'wb') as stream:
        stream.write(data)


_KERNEL32 = None
_KERNEL32_LOCK = threading.Lock()
_THREAD_PRIORITY_ERROR_RETURN = 0x7FFFFFFF


def _get_kernel32():
    global _KERNEL32
    if sys.platform != 'win32' or os.name != 'nt':
        return None
    if _KERNEL32 is not None:
        return _KERNEL32
    with _KERNEL32_LOCK:
        if _KERNEL32 is not None:
            return _KERNEL32
        try:
            from ctypes import wintypes
            k32 = ctypes.WinDLL('kernel32', use_last_error=True)
            k32.GetCurrentThread.argtypes = []
            k32.GetCurrentThread.restype = wintypes.HANDLE
            k32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
            k32.SetThreadPriority.restype = wintypes.BOOL
            k32.GetThreadPriority.argtypes = [wintypes.HANDLE]
            k32.GetThreadPriority.restype = ctypes.c_int
            _KERNEL32 = k32
            return _KERNEL32
        except Exception:
            return None


def get_current_thread_priority() -> int | None:
    """Return current Win32 thread priority, or None on non-Windows/error."""
    k32 = _get_kernel32()
    if k32 is None:
        return None
    try:
        handle = k32.GetCurrentThread()
        val = int(k32.GetThreadPriority(handle))
        if val == _THREAD_PRIORITY_ERROR_RETURN:
            return None
        return val
    except Exception:
        return None


def set_current_thread_below_normal() -> bool:
    """Lower current worker thread priority to Win32 THREAD_PRIORITY_BELOW_NORMAL (-1)."""
    k32 = _get_kernel32()
    if k32 is None:
        return False
    try:
        handle = k32.GetCurrentThread()
        return bool(k32.SetThreadPriority(handle, _THREAD_PRIORITY_BELOW_NORMAL))
    except Exception:
        return False


def set_current_thread_normal() -> bool:
    """Restore current worker thread priority to Win32 THREAD_PRIORITY_NORMAL (0)."""
    k32 = _get_kernel32()
    if k32 is None:
        return False
    try:
        handle = k32.GetCurrentThread()
        return bool(k32.SetThreadPriority(handle, _THREAD_PRIORITY_NORMAL))
    except Exception:
        return False
