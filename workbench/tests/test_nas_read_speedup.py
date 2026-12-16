"""Comprehensive tests for all 5 NAS / shared-PC artwork read speedup reforms."""
import hashlib
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import artwork_selection
import artwork_sources
import batch_preflight
import compatibility
import engine
import export_naming
import parallel_batch
import server as workbench_server
from service import Service


def _save_image(path: Path, size=(64, 64), color=(180, 60, 40, 255), fmt=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    if fmt is None:
        fmt = 'JPEG' if path.suffix.lower() in ('.jpg', '.jpeg') else 'PNG'
    mode = 'RGB' if fmt == 'JPEG' else 'RGBA'
    col = color[:3] if mode == 'RGB' else color
    im = Image.new(mode, size, col)
    im.save(path, format=fmt)
    im.close()
    return path


def _save_large_png(path: Path, size=(512, 512)):
    """Create a noisy PNG guaranteed > 64 KB so header-only preflight skips full pixel decode."""
    import numpy as np
    path.parent.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(42)
    arr = rng.integers(0, 256, size=(size[1], size[0], 4), dtype=np.uint8)
    arr[:, :, 3] = 255
    Image.fromarray(arr, mode='RGBA').save(path, format='PNG', compress_level=1)
    assert path.stat().st_size > batch_preflight.HEADER_ALPHA_SCAN_MAX_BYTES
    return path


def _make_service_with_template(root: Path):
    app = Service(root / 'data')
    cache_dir = root / 'tpl-cache'
    cache_dir.mkdir(exist_ok=True)
    bg = cache_dir / 'bg.png'
    _save_image(bg, size=(80, 80), color=(240, 240, 240, 255))
    slot = dict(kind='slot', native_size=[60, 60], quad=[[10, 10], [70, 10], [70, 70], [10, 70]], opacity=255)
    manifest = cache_dir / 'template.json'
    manifest.write_text(json.dumps(dict(
        version=4, workbench=True,
        scenes=[dict(name='1', width=80, height=80, slots=1,
                     ops=[dict(kind='static', asset='bg.png'), slot])],
    )), encoding='utf-8')
    psd = root / 'demo.psd'
    psd.write_bytes(b'8BPS-nas-speedup-test')
    st = psd.stat()
    digest = hashlib.sha256(psd.read_bytes()).hexdigest()
    tpl = dict(
        id='tpl1', name='DemoTpl', path=str(psd), digest=digest,
        signature={'bytes': st.st_size, 'mtime': st.st_mtime_ns},
        scenes=[dict(id='1', name='1', mode='replace', targets=['print'], candidates=[dict(id='print')])],
    )
    tpl['compatibility'] = compatibility.report(tpl, [])
    app.templates = [tpl]
    app.manifest = lambda _t: manifest
    return app, manifest, psd


class Reform1MetadataPassthroughTests(unittest.TestCase):
    def test_discover_passes_scandir_metadata_and_eliminates_downstream_rpcs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / 'artworks'
            output = root / 'output'
            output.mkdir()
            for i in range(15):
                _save_image(source / f'sub_{i % 3}' / f'art_{i:02d}.png', size=(40, 40))
            # Duplicate jpg next to png to exercise filter_prefer_png without stat/resolve
            _save_image(source / 'sub_0' / 'art_00.jpg', size=(40, 40), fmt='JPEG')
            # Export directory containing 运行状态.json must be skipped via scandir entries (0 extra is_file)
            export_dir = source / 'exported_batch'
            export_dir.mkdir(parents=True)
            (export_dir / '运行状态.json').write_text('{}', encoding='utf-8')
            _save_image(export_dir / 'should_skip.png', size=(20, 20))

            app, manifest, _ = _make_service_with_template(root)
            try:
                # 1. Verify discover() itself makes zero Path.is_file/resolve calls on children or 运行状态.json.
                real_is_file = Path.is_file
                real_is_dir = Path.is_dir
                real_stat = Path.stat
                real_resolve = Path.resolve
                source_resolved_norm = os.path.normcase(str(source.resolve()))

                def is_inside_source(path_obj):
                    s = os.path.normcase(str(path_obj))
                    return s.startswith(source_resolved_norm + os.sep)

                child_rpcs = []

                def spy_stat(self_p, *a, **kw):
                    if is_inside_source(self_p):
                        child_rpcs.append(('stat', str(self_p)))
                    return real_stat(self_p, *a, **kw)

                def spy_is_file(self_p, *a, **kw):
                    if is_inside_source(self_p):
                        child_rpcs.append(('is_file', str(self_p)))
                    return real_is_file(self_p, *a, **kw)

                def spy_is_dir(self_p, *a, **kw):
                    if is_inside_source(self_p):
                        child_rpcs.append(('is_dir', str(self_p)))
                    return real_is_dir(self_p, *a, **kw)

                def spy_resolve(self_p, *a, **kw):
                    if is_inside_source(self_p):
                        child_rpcs.append(('resolve', str(self_p)))
                    return real_resolve(self_p, *a, **kw)

                filtered_dups = []
                with patch.object(Path, 'stat', spy_stat), \
                        patch.object(Path, 'is_file', spy_is_file), \
                        patch.object(Path, 'is_dir', spy_is_dir), \
                        patch.object(Path, 'resolve', spy_resolve):
                    discovered = artwork_sources.discover(
                        source, exclude=[], prefer_png_over_jpg=True, filtered_duplicates=filtered_dups,
                    )

                self.assertEqual(len(discovered), 15)
                self.assertEqual(len(filtered_dups), 1)
                self.assertEqual(child_rpcs, [], f'discover/filter_prefer_png made unexpected child RPCs: {child_rpcs}')
                for p in discovered:
                    meta = artwork_sources.get_scan_meta(p)
                    self.assertIsNotNone(meta)
                    self.assertGreater(meta.size, 0)
                    self.assertGreater(meta.mtime_ns, 0)
                    self.assertFalse(meta.is_dir)
                    self.assertEqual(p, Path(str(p)))
                    self.assertEqual(hash(p), hash(Path(str(p))))

                # 2. Verify downstream naming_preflight, select_paths, batch_inputs, plan_outputs make ZERO child RPCs!
                settings = dict(
                    width=0, height=0, ppi=72, quality=95, fit='auto', format='jpg',
                    input_layout='flat', input_exclude=[], input_recursive=True,
                    exclude_junk_dirs=True, prefer_png_over_jpg=True,
                    export_scope='selected',
                    selected_artworks=[artwork_sources.fast_resolved_str(p) for p in discovered[:10]],
                    skipped_artworks=[artwork_sources.fast_resolved_str(discovered[0])],
                    naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=True),
                )
                # Pre-warm scan cache so we specifically measure downstream RPCs.
                app.artworks(source, defer_thumbs=True, exclude=[], exclude_junk_dirs=True, prefer_png_over_jpg=True)

                child_rpcs.clear()
                with patch.object(Path, 'stat', spy_stat), \
                        patch.object(Path, 'is_file', spy_is_file), \
                        patch.object(Path, 'is_dir', spy_is_dir), \
                        patch.object(Path, 'resolve', spy_resolve):
                    # Also verify UNC path_key does zero resolve calls.
                    self.assertEqual(
                        artwork_selection.path_key(r'\\192.168.1.141\share\Folder\A.png'),
                        os.path.normcase(r'\\192.168.1.141\share\Folder\A.png'),
                    )
                    selected = artwork_selection.select_paths(discovered, dict(
                        export_scope='all', skipped_artworks=[r'\\192.168.1.141\share\none.png'],
                    ))
                    self.assertEqual(len(selected), 15)
                    files = parallel_batch.batch_inputs(
                        engine, source, dict(settings, export_scope='all', skipped_artworks=[]), 0,
                        scan_cache=app.scan_cache,
                    )
                    self.assertEqual(len(files), 15)
                    # Check is_triptych check used by run_batch startup
                    self.assertFalse(any(artwork_sources.fast_is_dir(p, extensions=engine.EXTENSIONS) for p, _, _ in files))
                    naming_res = app.naming_preflight(dict(
                        input=str(source), ids=['tpl1'],
                        settings=dict(settings, export_scope='all', skipped_artworks=[]),
                    ))
                    self.assertTrue(naming_res['ok'], naming_res)
                    self.assertEqual(naming_res['total_artworks'], 15)

                self.assertEqual(child_rpcs, [], f'Downstream preflight/batch_inputs made redundant RPCs: {child_rpcs}')
            finally:
                app.shutdown_pools(wait=True)
                app.nas.shutdown()
                app.close()


class Reform2AsyncThumbnailsAndCacheCapacityTests(unittest.TestCase):
    def _http(self, port, method, path, body=None):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=15)
        try:
            if body is not None:
                raw = json.dumps(body).encode('utf-8')
                conn.request(method, path, body=raw, headers={'Content-Type': 'application/json', 'X-Workbench': '1'})
            else:
                conn.request(method, path)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, resp.getheaders(), data
        finally:
            conn.close()

    def test_api_artworks_returns_immediately_and_thumbs_load_concurrently_with_zero_rpc_on_hit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / 'artworks'
            for i in range(12):
                _save_image(source / f'img_{i:02d}.png', size=(300, 200), color=(30 + i * 10, 120, 200, 180))

            app = Service(root / 'data')
            httpd = workbench_server.create_server(app, port=0)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                real_thumb = artwork_sources.thumbnail
                active = 0
                peak = 0
                counter_lock = threading.Lock()
                decode_calls = []

                def slow_thumbnail(path):
                    nonlocal active, peak
                    with counter_lock:
                        active += 1
                        peak = max(peak, active)
                        decode_calls.append(Path(path).name)
                    try:
                        time.sleep(0.18)
                        return real_thumb(path)
                    finally:
                        with counter_lock:
                            active -= 1

                # 1. Cold POST /api/artworks MUST return immediately without waiting for slow_thumbnail (12 * 0.18s = 2.16s).
                with patch.object(artwork_sources, 'thumbnail', side_effect=slow_thumbnail):
                    t0 = time.perf_counter()
                    status, _, raw = self._http(httpd.server_port, 'POST', '/api/artworks', {
                        'folder': str(source), 'offset': 0, 'limit': 12, 'exclude': [],
                    })
                    first_elapsed = time.perf_counter() - t0
                    self.assertEqual(status, 200)
                    payload = json.loads(raw.decode('utf-8'))
                    self.assertLess(first_elapsed, 0.25, f'/api/artworks blocked on thumbnails: {first_elapsed:.3f}s')
                    self.assertEqual(len(payload['files']), 12)
                    self.assertTrue(all(f['url'].startswith('/api/artwork-thumb?key=') for f in payload['files']))
                    self.assertTrue(all(f['thumb_ready'] is False for f in payload['files']))
                    self.assertIn('thumb_epoch', payload)

                    # 2. Fetch all 12 thumbnails concurrently via GET /api/artwork-thumb.
                    t1 = time.perf_counter()
                    with ThreadPoolExecutor(max_workers=8) as client_pool:
                        responses = list(client_pool.map(
                            lambda f: self._http(httpd.server_port, 'GET', f['url']),
                            payload['files'],
                        ))
                    thumb_elapsed = time.perf_counter() - t1

                for st, _hdrs, png_bytes in responses:
                    self.assertEqual(st, 200)
                    self.assertTrue(png_bytes.startswith(b'\x89PNG\r\n\x1a\n'))
                self.assertGreaterEqual(peak, 3, f'Expected concurrent thumbnail workers, peak={peak}')
                self.assertLess(thumb_elapsed, 1.4, f'Concurrent 12 thumbs took too long: {thumb_elapsed:.3f}s')
                self.assertEqual(len(decode_calls), 12, 'Each thumbnail should only be decoded once (deduped with prefetch)')

                # 3. Second POST /api/artworks hits cache with ZERO source stat/is_file/is_dir/resolve RPCs and ZERO decode!
                source_norm = os.path.normcase(str(source.resolve()))
                real_stat, real_is_file, real_is_dir, real_resolve = Path.stat, Path.is_file, Path.is_dir, Path.resolve
                rpcs = []

                def guard(kind, orig):
                    def wrapped(self_p, *a, **kw):
                        if os.path.normcase(str(self_p)).startswith(source_norm + os.sep):
                            rpcs.append((kind, str(self_p)))
                        return orig(self_p, *a, **kw)
                    return wrapped

                with patch.object(artwork_sources, 'thumbnail', side_effect=AssertionError('Cache hit must not decode')), \
                        patch.object(Path, 'stat', guard('stat', real_stat)), \
                        patch.object(Path, 'is_file', guard('is_file', real_is_file)), \
                        patch.object(Path, 'is_dir', guard('is_dir', real_is_dir)), \
                        patch.object(Path, 'resolve', guard('resolve', real_resolve)):
                    status2, _, raw2 = self._http(httpd.server_port, 'POST', '/api/artworks', {
                        'folder': str(source), 'offset': 0, 'limit': 12, 'exclude': [],
                    })
                self.assertEqual(status2, 200)
                payload2 = json.loads(raw2.decode('utf-8'))
                self.assertEqual(rpcs, [], f'Cache-hit /api/artworks made SMB RPCs: {rpcs}')
                self.assertTrue(all(f['thumb_ready'] is True for f in payload2['files']))
                self.assertTrue(all(f['url'].startswith('/media/artworks/') for f in payload2['files']))
                self.assertEqual((payload2['files'][0]['width'], payload2['files'][0]['height']), (300, 200))
                self.assertTrue(payload2['files'][0]['has_alpha'])
            finally:
                httpd.shutdown()
                httpd.server_close()
                app.shutdown_pools(wait=True)
                app.nas.shutdown()
                app.close()

    def test_stale_epoch_cancels_old_folder_thumbnails_and_cache_capacity_exceeds_5000(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dir_a = root / 'folder_a'
            dir_b = root / 'folder_b'
            for i in range(12):
                _save_image(dir_a / f'a_{i:02d}.png', size=(32, 32))
            for i in range(4):
                _save_image(dir_b / f'b_{i:02d}.png', size=(32, 32))

            app = Service(root / 'data')
            app.thumbs.workers = 2  # keep queue deterministic so remaining epoch-1 items stay queued
            httpd = workbench_server.create_server(app, port=0)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                gate = threading.Event()
                started_a = threading.Event()
                decoded_a = []
                real_thumb = artwork_sources.thumbnail

                def gated_thumb(path):
                    if Path(path).parent == dir_a.resolve():
                        decoded_a.append(Path(path).name)
                        started_a.set()
                        gate.wait(2.0)
                    return real_thumb(path)

                with patch.object(artwork_sources, 'thumbnail', side_effect=gated_thumb):
                    st_a, _, raw_a = self._http(httpd.server_port, 'POST', '/api/artworks', {
                        'folder': str(dir_a), 'offset': 0, 'limit': 12, 'exclude': [],
                    })
                    self.assertEqual(st_a, 200)
                    data_a = json.loads(raw_a.decode('utf-8'))
                    self.assertTrue(started_a.wait(2.0))

                    # Switch immediately to Folder B -> advances thumb_epoch so queued Folder A tasks drop!
                    st_b, _, raw_b = self._http(httpd.server_port, 'POST', '/api/artworks', {
                        'folder': str(dir_b), 'offset': 0, 'limit': 4, 'exclude': [],
                    })
                    self.assertEqual(st_b, 200)
                    data_b = json.loads(raw_b.decode('utf-8'))
                    self.assertGreater(data_b['thumb_epoch'], data_a['thumb_epoch'])

                    # Stale epoch request for an unstarted Folder A image returns 409 immediately.
                    stale_item = data_a['files'][-1]
                    st_stale, _, _ = self._http(httpd.server_port, 'GET', stale_item['url'])
                    self.assertEqual(st_stale, 409)

                    gate.set()
                    # Folder B thumbnail succeeds cleanly.
                    st_ok, _, png_b = self._http(httpd.server_port, 'GET', data_b['files'][0]['url'])
                    self.assertEqual(st_ok, 200)
                    self.assertTrue(png_b.startswith(b'\x89PNG\r\n\x1a\n'))

                # At most the 2 already-running workers decoded Folder A; queued ones were aborted!
                self.assertLessEqual(len(decoded_a), 4, f'Stale Folder A items were not dropped: {decoded_a}')
            finally:
                httpd.shutdown()
                httpd.server_close()
                app.shutdown_pools(wait=True)
                app.nas.shutdown()
                app.close()

            # Verify thumbnail cache ceiling >= 5000 and LRU eviction respects max_items & max_bytes.
            self.assertGreaterEqual(artwork_sources.THUMB_CACHE_MAX_ITEMS, 5000)
            self.assertGreaterEqual(app.thumbs.max_items, 5000)

            cache_dir = root / 'lru_cache'
            cache_dir.mkdir()
            # Create 5,050 dummy 64-hex png files to prove 5,050 < 6,000 keeps ALL of them (old limit was 512!)
            base_t = time.time() - 10000
            for i in range(5050):
                p = cache_dir / (f'{i:064x}.png')
                p.write_bytes(b'x' * 32)
            removed_under_limit = artwork_sources.prune_thumbnail_cache(cache_dir)
            self.assertEqual(removed_under_limit, 0)
            self.assertEqual(sum(1 for _ in os.scandir(cache_dir)), 5050)

            # Enforce count cap (5000) -> evicts exactly 50 oldest items.
            for idx in range(50):
                p = cache_dir / (f'{idx:064x}.png')
                os.utime(p, (base_t + idx, base_t + idx))
            removed_count = artwork_sources.prune_thumbnail_cache(cache_dir, max_items=5000, max_bytes=10**9)
            self.assertEqual(removed_count, 50)
            self.assertFalse((cache_dir / (f'{0:064x}.png')).exists())
            self.assertTrue((cache_dir / (f'{5049:064x}.png')).exists())

            # Enforce byte cap -> evicts down to byte ceiling.
            removed_bytes = artwork_sources.prune_thumbnail_cache(cache_dir, max_items=6000, max_bytes=3200)
            self.assertGreater(removed_bytes, 0)
            remaining = list(os.scandir(cache_dir))
            self.assertLessEqual(len(remaining), 100)


class Reform3TtlScanCacheAndJunkPruningTests(unittest.TestCase):
    def test_four_step_flow_scans_once_and_refresh_resets_and_junk_dirs_pruned(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / 'artworks'
            output = root / 'output'
            output.mkdir()
            for i in range(6):
                _save_image(source / f'item_{i:02d}.png', size=(32, 32))
            # Deeply nested junk directories that MUST NOT be entered by os.scandir.
            _save_image(source / '参考' / 'nested' / 'deep' / 'ref.png', size=(20, 20))
            _save_image(source / 'old' / 'sub' / 'legacy.png', size=(20, 20))
            _save_image(source / 'backup' / 'bak.png', size=(20, 20))

            app, _, _ = _make_service_with_template(root)
            try:
                scandir_targets = []
                real_scandir = os.scandir

                def spy_scandir(path='.'):
                    scandir_targets.append(os.path.normcase(str(path)))
                    return real_scandir(path)

                settings = dict(
                    width=0, height=0, ppi=72, quality=95, fit='auto', format='jpg',
                    input_layout='flat', input_exclude=[], input_recursive=True,
                    exclude_junk_dirs=True, prefer_png_over_jpg=True,
                    naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=True),
                )

                with patch('artwork_sources.discover', wraps=artwork_sources.discover) as spy_discover, \
                        patch('artwork_sources._count_dir_images', side_effect=AssertionError('Must not count junk dirs')), \
                        patch('os.scandir', side_effect=spy_scandir):
                    # Step 1: /api/artworks page 1
                    res1 = app.artworks(
                        source, offset=0, limit=3, exclude=[],
                        exclude_junk_dirs=True, prefer_png_over_jpg=True, defer_thumbs=True,
                    )
                    # Step 2: /api/artworks page 2 + search query
                    res2 = app.artworks(
                        source, offset=3, limit=3, exclude=[], query='item',
                        exclude_junk_dirs=True, prefer_png_over_jpg=True, defer_thumbs=True,
                    )
                    # Step 3: /api/naming/preflight
                    res3 = app.naming_preflight(dict(input=str(source), ids=['tpl1'], settings=settings))
                    # Step 4: prepare_batch (/api/batch)
                    plan = app.prepare_batch(['tpl1'], str(source), str(output), settings)

                    self.assertEqual(spy_discover.call_count, 1, '4-step flow must share 1 cached directory scan')
                    self.assertEqual(res1['total_all'], 6)
                    self.assertEqual(res2['total'], 6)
                    self.assertTrue(res3['ok'])
                    self.assertEqual(len(plan['files']), 6)
                    self.assertEqual(res1['excluded_dirs_summary']['dir_count'], 3)
                    self.assertEqual(res1['excluded_dirs_summary']['image_count'], 0)

                    # Verify os.scandir NEVER descended into any junk directory!
                    for junk_name in ('参考', 'old', 'backup'):
                        self.assertFalse(
                            any(junk_name in target for target in scandir_targets),
                            f'os.scandir illegally entered junk dir {junk_name}: {scandir_targets}',
                        )

                    # Explicit refresh=True forces a fresh scan.
                    app.artworks(
                        source, offset=0, limit=3, exclude=[],
                        exclude_junk_dirs=True, prefer_png_over_jpg=True, defer_thumbs=True, refresh=True,
                    )
                    self.assertEqual(spy_discover.call_count, 2)

                # Verify TTL expiration triggers a new scan.
                app.scan_cache.ttl_seconds = 0.05
                with patch('artwork_sources.discover', wraps=artwork_sources.discover) as spy_discover2:
                    app.artworks(source, exclude=[], exclude_junk_dirs=True, defer_thumbs=True)
                    self.assertEqual(spy_discover2.call_count, 0)  # still within 50ms
                    time.sleep(0.08)
                    app.artworks(source, exclude=[], exclude_junk_dirs=True, defer_thumbs=True)
                    self.assertEqual(spy_discover2.call_count, 1)
            finally:
                app.shutdown_pools(wait=True)
                app.nas.shutdown()
                app.close()


class Reform4PreviewSingleReadAndSmbPrefetchTests(unittest.TestCase):
    def _wait_idle(self, app):
        deadline = time.monotonic() + 10
        while app.task['status'] in ('running', 'paused', 'stopping') and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(app.task['status'], 'done', app.task.get('error'))

    def test_preview_and_editor_read_source_artwork_only_once(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            art = _save_image(root / 'art.png', size=(120, 80), color=(210, 40, 60, 255))
            app, _, _ = _make_service_with_template(root)
            self.addCleanup(app.shutdown_pools)
            self.addCleanup(app.nas.shutdown)
            self.addCleanup(app.close)

            settings = dict(
                width=0, height=0, ppi=72, quality=95, fit='auto', format='png',
                orientation='auto', rotation=0, scale=100, offset_x=0, offset_y=0,
            )
            art_norm = os.path.normcase(str(art.resolve()))
            real_open = Image.open
            art_opens = []

            def spy_open(fp, *a, **kw):
                if isinstance(fp, (str, os.PathLike)):
                    if os.path.normcase(str(Path(fp).resolve())) == art_norm:
                        art_opens.append(str(fp))
                return real_open(fp, *a, **kw)

            import rust_engine
            with patch.object(Image, 'open', side_effect=spy_open), \
                    patch.object(rust_engine.RustArtworkSession, 'from_file',
                                 side_effect=AssertionError('Preview must reuse preloaded image, not re-read from_file')):
                # Editor + full preview + tweaked scale preview -> total disk opens == 1!
                app.editor('tpl1', str(art), settings, scene=0)
                self._wait_idle(app)
                app.preview('tpl1', str(art), settings, scene=0)
                self._wait_idle(app)
                app.preview('tpl1', str(art), dict(settings, scale=85), scene=0)
                self._wait_idle(app)

            self.assertEqual(len(art_opens), 1, f'Expected 1 artwork read across editor+previews, got {len(art_opens)}')
            self.assertTrue(app.task['preview_fit'])

            # Standalone preview (fresh session) ALSO opens the artwork only once (merging fit_info + render)!
            app.close()
            art_opens.clear()
            with patch.object(Image, 'open', side_effect=spy_open):
                app.preview('tpl1', str(art), settings, scene=0)
                self._wait_idle(app)
            self.assertEqual(len(art_opens), 1, f'Standalone preview should read artwork once, got {len(art_opens)}')

            # Modifying the file on disk invalidates the cached preview artwork cleanly.
            _save_image(art, size=(160, 80), color=(20, 180, 90, 255))
            art_opens.clear()
            with patch.object(Image, 'open', side_effect=spy_open):
                app.preview('tpl1', str(art), settings, scene=0)
                self._wait_idle(app)
            self.assertEqual(len(art_opens), 1)

    def test_smb_prefetch_concurrency_is_6_to_8_with_byte_backpressure(self):
        self.assertTrue(6 <= parallel_batch.PREFETCH_WORKERS_SMB <= 8)
        self.assertEqual(parallel_batch.PREFETCH_WORKERS_LOCAL, 2)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'input'
            out = root / 'output'
            out.mkdir()
            for i in range(12):
                _save_image(src / f'sku_{i:02d}.png', size=(64, 64))
            app, manifest, _ = _make_service_with_template(root)
            self.addCleanup(app.shutdown_pools)
            self.addCleanup(app.nas.shutdown)
            self.addCleanup(app.close)

            settings = dict(
                width=80, height=80, ppi=72, quality=85, fit='auto', format='jpg',
                input_layout='flat', engine_mode='auto', performance_mode='turbo',
            )
            real_prefetch = parallel_batch._prefetch_input_to_local
            lock = threading.Lock()
            active = 0
            peak = 0

            def spy_prefetch(*a, **kw):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                try:
                    time.sleep(0.08)
                    return real_prefetch(*a, **kw)
                finally:
                    with lock:
                        active -= 1

            # 1. SMB mode scales prefetch concurrency above 4 (up to 6-8).
            with patch.object(parallel_batch, '_is_remote_path', side_effect=lambda p: Path(p) == src.resolve()), \
                    patch.object(parallel_batch, '_prefetch_input_to_local', side_effect=spy_prefetch):
                _, state = engine.batch(manifest, src, out, settings)
            self.assertEqual(state['status'], '已完成')
            self.assertGreaterEqual(peak, 5, f'SMB prefetch should exceed 4 concurrent workers, peak={peak}')

            # 2. Tight byte backpressure cap keeps inflight bounded without deadlocking!
            out2 = root / 'output_bp'
            out2.mkdir()
            active = peak = 0
            with patch.object(parallel_batch, '_is_remote_path', side_effect=lambda p: Path(p) == src.resolve()), \
                    patch.object(parallel_batch, 'PREFETCH_MAX_INFLIGHT_BYTES', 1), \
                    patch.object(parallel_batch, '_prefetch_input_to_local', side_effect=spy_prefetch):
                _, state2 = engine.batch(manifest, src, out2, settings)
            self.assertEqual(state2['status'], '已完成')
            self.assertEqual(peak, 1, f'Byte backpressure should bound inflight to 1 when cap=1 byte, peak={peak}')


class Reform5HeaderOnlyPreflightAndAsyncTemplateProbeTests(unittest.TestCase):
    def test_header_only_concurrent_preflight_detects_faults_without_full_decode(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / 'input'
            output = root / 'output'
            output.mkdir()
            for i in range(8):
                _save_large_png(source / f'good_{i:02d}.png', size=(300, 300))
            # Fault 1: corrupted bytes
            (source / 'broken.png').write_bytes(b'definitely not a valid image file' * 100)
            # Fault 2: 0-byte empty file
            (source / 'empty.png').write_bytes(b'')
            # Fault 3: tiny all-transparent PNG
            _save_image(source / 'blank_alpha.png', size=(24, 24), color=(0, 0, 0, 0))

            app, _, _ = _make_service_with_template(root)
            self.addCleanup(app.shutdown_pools)
            self.addCleanup(app.nas.shutdown)
            self.addCleanup(app.close)

            settings = dict(
                width=0, height=0, ppi=72, quality=95, fit='auto', format='jpg',
                input_layout='flat', input_exclude=[],
                naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=True),
            )

            real_header = batch_preflight.inspect_artwork_header
            active = 0
            peak = 0
            lock = threading.Lock()

            def spy_header(*a, **kw):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                try:
                    time.sleep(0.05)
                    return real_header(*a, **kw)
                finally:
                    with lock:
                        active -= 1

            real_img_load = Image.Image.load
            full_loads = []

            def spy_img_load(self_im):
                fn = getattr(self_im, 'filename', '')
                if (fn and 'good_' in Path(fn).name) or min(self_im.size) >= 100:
                    full_loads.append(Path(fn).name if fn else f'mem_{self_im.size}')
                return real_img_load(self_im)

            with patch.object(engine, 'load_image', side_effect=AssertionError('Header-only preflight must not call load_image')), \
                    patch.object(batch_preflight, 'inspect_artwork_header', side_effect=spy_header), \
                    patch.object(Image.Image, 'load', spy_img_load):
                t0 = time.perf_counter()
                report = app.preflight(dict(
                    ids=['tpl1'], input=str(source), output=str(output), settings=settings,
                ))
                elapsed = time.perf_counter() - t0

            self.assertFalse(report['ok'])
            self.assertEqual(report['errorCount'], 3, report['issues'])
            subjects = {item['subject'] for item in report['issues']}
            self.assertEqual(subjects, {'broken.png', 'empty.png', 'blank_alpha.png'})
            self.assertEqual(full_loads, [], f'Large valid PNGs must not trigger full pixel load(): {full_loads}')
            self.assertGreaterEqual(peak, 3, f'Preflight should run concurrently, peak={peak}')
            self.assertLess(elapsed, 0.5, f'Concurrent preflight took too long: {elapsed:.3f}s')

    def test_remote_unc_template_probe_never_blocks_api_state(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app = Service(root / 'data')
            self.addCleanup(app.shutdown_pools)
            self.addCleanup(app.nas.shutdown)
            self.addCleanup(app.close)

            remote_path = r'\\192.168.1.127\share\slow_template.psd'
            app.templates = [dict(
                id='remote_tpl', name='RemoteTpl', path=remote_path, digest='abc',
                signature={'bytes': 1234, 'mtime': 5678},
                scenes=[dict(id='1', name='1', mode='replace', targets=['p'], candidates=[dict(id='p')])],
            )]

            probe_started = threading.Event()
            release_probe = threading.Event()
            stat_calls = []
            real_stat = Path.stat

            def slow_remote_stat(self_p, *a, **kw):
                if str(self_p) == remote_path:
                    stat_calls.append(1)
                    probe_started.set()
                    release_probe.wait(3.0)
                    raise OSError('simulated offline shared PC')
                return real_stat(self_p, *a, **kw)

            with patch.object(Path, 'stat', slow_remote_stat):
                t0 = time.perf_counter()
                snap1 = app.state()
                t1 = time.perf_counter() - t0
                self.assertLess(t1, 0.1, f'state() blocked on slow remote template: {t1:.3f}s')
                self.assertFalse(snap1['templates'][0]['stale'])
                self.assertTrue(probe_started.wait(1.0))

                # Second poll while probe is still running returns immediately and does NOT spawn duplicate probe!
                t2 = time.perf_counter()
                snap2 = app.state()
                t3 = time.perf_counter() - t2
                self.assertLess(t3, 0.1)
                self.assertEqual(len(stat_calls), 1)
                self.assertFalse(snap2['templates'][0]['stale'])

                # Once background probe completes, state() reflects stale=True without re-probing within TTL!
                release_probe.set()
                deadline = time.monotonic() + 2.0
                final_stale = False
                while time.monotonic() < deadline:
                    snap3 = app.state()
                    if snap3['templates'][0]['stale']:
                        final_stale = True
                        break
                    time.sleep(0.02)
                self.assertTrue(final_stale, 'Remote template probe should eventually mark unreachable PSD stale')
                self.assertEqual(len(stat_calls), 1, 'Cached probe result within TTL must not re-stat')


if __name__ == '__main__':
    unittest.main()
