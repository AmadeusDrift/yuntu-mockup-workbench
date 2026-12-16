import hashlib
import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import batch_contract
import engine
import nas_export
import server
from artwork_sources import DEFAULT_JUNK_DIR_KEYWORDS, discover
from export_naming import NamingConflictError, cloud_sku_name, folder_rule_warning, plan_flat_outputs, plan_outputs
from service import DEFAULTS, PREFERENCES_VERSION, Service


def save_img(path, color='red', size=(24, 24)):
    path.parent.mkdir(parents=True, exist_ok=True)
    fmt = 'JPEG' if path.suffix.lower() in ('.jpg', '.jpeg') else None
    mode = 'RGB' if fmt == 'JPEG' else 'RGBA'
    Image.new(mode, size, color).save(path, format=fmt)
    return path


def make_service_with_template(root):
    app = Service(root / 'data')
    cache_dir = root / 'tpl-cache'
    cache_dir.mkdir(exist_ok=True)
    scenes = []
    for name, color in [('1', 'red'), ('2', 'blue')]:
        save_img(cache_dir / f'{name}.png', color)
        scenes.append(dict(name=name, width=24, height=24, slots=0, fixed=True,
                           ops=[dict(kind='static', asset=f'{name}.png')]))
    manifest = cache_dir / 'template.json'
    manifest.write_text(json.dumps(dict(version=4, workbench=True, scenes=scenes)), encoding='utf-8')
    psd_file = root / 'demo.psd'
    psd_file.write_bytes(b'8BPS-fake-template')
    stat = psd_file.stat()
    digest = hashlib.sha256(psd_file.read_bytes()).hexdigest()
    app.templates = [dict(
        id='tpl1',
        name='DemoTpl',
        path=str(psd_file),
        digest=digest,
        signature={'bytes': stat.st_size, 'mtime': stat.st_mtime_ns},
        scenes=[
            dict(id='1', name='1', mode='replace', targets=['print'], candidates=[dict(id='print')]),
            dict(id='2', name='2', mode='replace', targets=['print'], candidates=[dict(id='print')]),
        ],
    )]
    app.manifest = lambda template: manifest
    return app, manifest, psd_file, digest


def wait_idle(app, expected='done'):
    for _ in range(400):
        if app.task['status'] not in ('running', 'paused', 'stopping'):
            break
        time.sleep(0.01)
    return app.task


class NamingConflictGuardTests(unittest.TestCase):
    def test_defense1_junk_dirs_and_recursive_toggle(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / 'artworks'
            save_img(source / 'root_top.png', 'red')
            save_img(source / 'golden' / 'safe_ascii.png', 'green')
            save_img(source / 'folder_a' / 'prefer_ok.png', 'blue')
            save_img(source / '参考图' / 'ref_1.png', 'yellow')
            save_img(source / 'old' / 'legacy_1.png', 'purple')
            save_img(source / 'v1_backup' / 'bak_1.png', 'orange')
            save_img(source / '成品输出' / 'done_1.png', 'cyan')

            excluded_dirs = []
            found = discover(source, exclude=[], exclude_junk_dirs=True, excluded_dirs=excluded_dirs)
            rels = [p.relative_to(source).as_posix() for p in found]
            self.assertEqual(rels, ['folder_a/prefer_ok.png', 'golden/safe_ascii.png', 'root_top.png'])
            self.assertEqual(len(excluded_dirs), 4)
            # Junk directories are pruned immediately without recursing to count inner images.
            self.assertEqual(sum(d['image_count'] for d in excluded_dirs), 0)
            self.assertEqual({d['name'] for d in excluded_dirs}, {'参考图', 'old', 'v1_backup', '成品输出'})

            # Disabling junk dir exclusion restores all 7 images.
            found_all = discover(source, exclude=[], exclude_junk_dirs=False)
            self.assertEqual(len(found_all), 7)

            # Turning off recursive scans only top-level directory.
            found_top = discover(source, exclude=[], recursive=False, exclude_junk_dirs=True)
            self.assertEqual([p.name for p in found_top], ['root_top.png'])

            # Service.artworks returns structured excluded_dirs_summary.
            app = Service(root / 'data')
            self.addCleanup(app.nas.shutdown)
            listing = app.artworks(source, exclude=[], exclude_junk_dirs=True)
            self.assertEqual(listing['total_all'], 3)
            self.assertEqual(listing['excluded_dirs_summary']['dir_count'], 4)
            self.assertEqual(listing['excluded_dirs_summary']['image_count'], 0)

    def test_defense2_prefer_png_over_jpg_and_restore(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / 'artworks'
            p_png = save_img(source / 'flower.png', 'red')
            p_jpg = save_img(source / 'flower.jpg', 'blue')
            p_jpeg = save_img(source / 'FLOWER.JPEG', 'green')
            p_only_jpg = save_img(source / 'solo.jpg', 'yellow')
            p_sub_jpg = save_img(source / 'sub' / 'flower.jpg', 'purple')

            filtered = []
            kept = discover(source, exclude=[], prefer_png_over_jpg=True, filtered_duplicates=filtered)
            kept_rels = [p.relative_to(source).as_posix() for p in kept]
            self.assertIn('flower.png', kept_rels)
            self.assertIn('solo.jpg', kept_rels)
            self.assertIn('sub/flower.jpg', kept_rels)
            self.assertNotIn('flower.jpg', kept_rels)
            self.assertNotIn('FLOWER.JPEG', kept_rels)
            self.assertEqual(len(filtered), 2)
            self.assertTrue(all(item['kept_path'] == str(p_png.resolve()) for item in filtered))

            # Restore one specific JPG duplicate while keeping the other filtered.
            filtered2 = []
            kept_restored = discover(
                source, exclude=[], prefer_png_over_jpg=True,
                restored_duplicates=[str(p_jpg)], filtered_duplicates=filtered2,
            )
            kept2_rels = [p.relative_to(source).as_posix() for p in kept_restored]
            self.assertIn('flower.jpg', kept2_rels)
            self.assertNotIn('FLOWER.JPEG', kept2_rels)
            self.assertEqual(len(filtered2), 1)
            self.assertEqual(filtered2[0]['path'], str(p_jpeg.resolve()))

            # Disabling prefer_png_over_jpg returns all 5 files.
            kept_all = discover(source, exclude=[], prefer_png_over_jpg=False)
            self.assertEqual(len(kept_all), 5)

    def test_defense3_long_filename_hash_truncation_avoids_collision(self):
        long_a = 'a' * 115 + '_variant_alpha'
        long_b = 'a' * 115 + '_variant_beta'
        safe_a = engine.safe_name(long_a)
        safe_b = engine.safe_name(long_b)
        self.assertLessEqual(len(safe_a), 100)
        self.assertLessEqual(len(safe_b), 100)
        self.assertNotEqual(safe_a, safe_b)
        # Idempotent and preserves short names unchanged.
        self.assertEqual(engine.safe_name(safe_a), safe_a)
        self.assertEqual(engine.safe_name('short_name_123'), 'short_name_123')

        with tempfile.TemporaryDirectory() as td:
            source = Path(td)
            fa = save_img(source / (long_a + '.png'), 'red')
            fb = save_img(source / (long_b + '.png'), 'blue')
            settings = dict(format='jpg', input_layout='flat', naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=False))
            plans = plan_outputs([(fa, 10, 0), (fb, 10, 0)], 2, settings, engine.safe_name, source)
            folders = [p['folder'] for p in plans.values()]
            self.assertEqual(len(set(folders)), 2)

    def test_defense3_auto_dedupe_keeps_normal_names_and_skips_reserved_names(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td)
            f_a1 = save_img(source / 'sub1' / 'flower.png', 'red')
            f_a2 = save_img(source / 'sub2' / 'flower.png', 'blue')
            f_a3 = save_img(source / 'sub3' / 'flower.png', 'green')
            f_existing_2 = save_img(source / 'flower_2.png', 'yellow')
            f_normal = save_img(source / 'mountain.png', 'purple')

            files = [(p, p.stat().st_size, 0) for p in (f_existing_2, f_normal, f_a1, f_a2, f_a3)]
            settings = dict(format='jpg', input_layout='flat', naming=dict(folder='{name}', image='{folder}_{scene:02}', start=1, auto_dedupe=True))
            report = {}
            plans = plan_outputs(files, 2, settings, engine.safe_name, source, report=report)

            # Normal images keep 100% untouched names, including flower_2.png!
            self.assertEqual(plans['mountain.png']['folder'], 'mountain')
            self.assertEqual(plans['flower_2.png']['folder'], 'flower_2')
            # First colliding keeps original name; subsequent ones skip reserved flower_2 -> flower_3, flower_4!
            self.assertEqual(plans['sub1/flower.png']['folder'], 'flower')
            self.assertEqual(plans['sub2/flower.png']['folder'], 'flower_3')
            self.assertEqual(plans['sub3/flower.png']['folder'], 'flower_4')
            # Image names using {folder} match deduped folder names.
            self.assertEqual(plans['sub2/flower.png']['files'], ['flower_3_01.jpg', 'flower_3_02.jpg'])
            self.assertEqual(len(report['auto_renamed']), 2)
            self.assertEqual(len(report['auto_renamed_groups']), 1)
            self.assertTrue(report['suggest_grouped_layout'])
            self.assertEqual(report['conflicts'], [])

    def test_defense3_auto_dedupe_works_for_grouped_multi_ext_and_cloud_flat(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td)
            f_png = save_img(source / 'StyleA' / 'cat.png', 'red')
            f_tif = save_img(source / 'StyleA' / 'cat.tif', 'blue')
            files = [(f_png, 10, 0), (f_tif, 10, 0)]
            settings = dict(format='jpg', input_layout='folders', naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=True))
            plans = plan_outputs(files, 2, settings, engine.safe_name, source)
            self.assertEqual(plans['StyleA/cat.png']['folder'], 'StyleA/cat')
            self.assertEqual(plans['StyleA/cat.tif']['folder'], 'StyleA/cat_2')

            # cloud + flat with auto_dedupe=True deduplicates both SKU and flat image names.
            f1 = save_img(source / 'd1' / 'dog.png', 'red')
            f2 = save_img(source / 'd2' / 'dog.png', 'blue')
            flat_settings = dict(
                format='jpg', input_layout='flat', output_layout='flat',
                flat_naming='{artwork}_{scene:02}',
                naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=True),
            )
            flat_files = [(f1, 10, 0), (f2, 10, 0)]
            flat_plans = plan_flat_outputs(flat_files, [('Demo', [1, 2])], flat_settings, engine.safe_name, source)
            self.assertEqual(flat_plans[0]['d1/dog.png']['files'], ['dog_01.jpg', 'dog_02.jpg'])
            self.assertEqual(flat_plans[0]['d2/dog.png']['files'], ['dog_01_2.jpg', 'dog_02_2.jpg'])
            plan = dict(
                templates=[{'id': 't1', 'name': 'Demo'}],
                settings=flat_settings,
                scene_numbers=[('Demo', [1, 2])],
                flat_plans=flat_plans,
                input=str(source),
            )
            rows = nas_export.product_rows(plan, flat_files, cloud=True, local_layout=True)
            self.assertEqual({r['sku'] for r in rows}, {'dog', 'dog_2'})

    def test_defense3_rule_warning_for_constant_folder_rule(self):
        self.assertIn('{name}', folder_rule_warning('固定名称', 2))
        self.assertEqual(folder_rule_warning('固定名称', 1), '')
        self.assertEqual(folder_rule_warning('{name}', 5), '')
        self.assertEqual(folder_rule_warning('商品_{index:03}', 5), '')

    def test_strict_mode_error_messages_and_folders_multi_ext_accuracy(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td)
            f_png = save_img(source / 'StyleA' / 'cat.png', 'red')
            f_tif = save_img(source / 'StyleA' / 'cat.tif', 'blue')
            files = [(f_png, 10, 0), (f_tif, 10, 0)]

            # input_layout='folders' same-dir multi-ext must NOT give misleading {index:03} advice.
            settings = dict(format='jpg', input_layout='folders', naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=False))
            with self.assertRaises(NamingConflictError) as ctx:
                plan_outputs(files, 2, settings, engine.safe_name, source)
            msg = str(ctx.exception)
            self.assertTrue(msg.startswith('发现重名产品文件夹'))
            self.assertIn('同目录存在同主名多后缀文件', msg)
            self.assertIn('StyleA/cat.png', msg)
            self.assertIn('StyleA/cat.tif', msg)
            self.assertNotIn('{index:03}', msg)

            # cross-subfolder flat conflict includes paths & suggests grouped layout.
            f1 = save_img(source / 'g1' / 'rose.png', 'red')
            f2 = save_img(source / 'g2' / 'rose.png', 'blue')
            flat_settings = dict(format='jpg', input_layout='flat', naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=False))
            with self.assertRaises(NamingConflictError) as ctx2:
                plan_outputs([(f1, 10, 0), (f2, 10, 0)], 2, flat_settings, engine.safe_name, source)
            msg2 = str(ctx2.exception)
            self.assertTrue(msg2.startswith('发现重名产品文件夹'))
            self.assertIn('g1/rose.png', msg2)
            self.assertIn('g2/rose.png', msg2)
            self.assertIn('按子文件夹分款', msg2)

            # cloud + flat context produces accurate SKU prefix.
            with self.assertRaises(NamingConflictError) as ctx3:
                plan_outputs([(f1, 10, 0), (f2, 10, 0)], 2, flat_settings, engine.safe_name, source, context='cloud_flat')
            self.assertIn('发现重名产品文件夹 / 链接表 SKU', str(ctx3.exception))

    def test_excluded_paths_and_name_overrides_resolve_conflicts_without_touching_originals(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / 'input'
            output = root / 'output'
            output.mkdir()
            f1 = save_img(source / 'dir1' / 'sun.png', 'red')
            f2 = save_img(source / 'dir2' / 'sun.png', 'blue')
            f3 = save_img(source / 'dir3' / 'sun.png', 'green')
            f_ok = save_img(source / 'moon.png', 'yellow')
            before_files = sorted(p.relative_to(source).as_posix() for p in source.rglob('*') if p.is_file())
            before_bytes = {p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob('*') if p.is_file()}

            app, _, _, _ = make_service_with_template(root)
            self.addCleanup(app.nas.shutdown)
            strict_settings = dict(
                width=0, height=0, ppi=72, quality=95, fit='auto', format='png',
                input_layout='flat', input_exclude=[], input_recursive=True,
                exclude_junk_dirs=True, prefer_png_over_jpg=True,
                naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=False),
            )

            # Preflight reports 1 conflict group with 3 items + thumbnails + suggest_grouped_layout.
            pre = app.naming_preflight(dict(input=str(source), ids=['tpl1'], settings=strict_settings))
            self.assertFalse(pre['ok'])
            self.assertEqual(len(pre['conflicts']), 1)
            self.assertEqual(pre['conflicts'][0]['reason_code'], 'cross_subfolder')
            self.assertEqual(len(pre['conflicts'][0]['items']), 3)
            self.assertTrue(pre['suggest_grouped_layout'])
            self.assertTrue(all(item['thumb_url'].startswith('/media/artworks/') for item in pre['conflicts'][0]['items']))

            # Resolve by excluding dir3/sun.png and overriding dir2/sun.png -> sun_alt.
            resolved_pre = app.naming_preflight(dict(
                input=str(source), ids=['tpl1'], settings=strict_settings,
                excluded_paths=[str(f3)], name_overrides={str(f2): 'sun_alt'},
            ))
            self.assertTrue(resolved_pre['ok'])
            self.assertEqual(resolved_pre['conflicts'], [])
            self.assertEqual(resolved_pre['total_artworks'], 3)

            # Actual batch run with excluded_paths + name_overrides succeeds and keeps normal image untouched.
            app.batch(
                ['tpl1'], source, output, strict_settings,
                excluded_paths=[str(f3)], name_overrides={str(f2): 'sun_alt'},
            )
            task = wait_idle(app)
            self.assertEqual(task['status'], 'done', task['error'])
            batch_dir = Path(task['results'][0])
            product_dirs = sorted(p.name for p in batch_dir.iterdir() if p.is_dir())
            self.assertEqual(product_dirs, ['moon', 'sun', 'sun_alt'])

            # Original files on disk are 100% untouched.
            after_files = sorted(p.relative_to(source).as_posix() for p in source.rglob('*') if p.is_file())
            after_bytes = {p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob('*') if p.is_file()}
            self.assertEqual(before_files, after_files)
            self.assertEqual(before_bytes, after_bytes)

    def test_m1_batch_contract_remains_strict_regardless_of_desktop_auto_dedupe(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app, _, psd_file, digest = make_service_with_template(root)
            self.addCleanup(app.nas.shutdown)
            # Confirm desktop DEFAULTS has auto_dedupe=True.
            self.assertTrue(DEFAULTS['settings']['naming']['auto_dedupe'])
            self.assertTrue(DEFAULTS['settings']['prefer_png_over_jpg'])

            art1 = save_img(root / 'art1.png', 'red')
            art2 = save_img(root / 'art2.png', 'blue')
            sha1 = hashlib.sha256(art1.read_bytes()).hexdigest()
            sha2 = hashlib.sha256(art2.read_bytes()).hexdigest()
            manifest_path = root / 'contract.json'
            manifest_path.write_text(json.dumps(dict(
                export=dict(mode='local', output=str(root / 'out'), format='png'),
                templates=[dict(template_id='tpl1', sha256=digest, scenes=[dict(scene_id='1', slot=1)])],
                artworks=[
                    dict(path=str(art1), template_id='tpl1', sku='ERP-SKU-001', sha256=sha1),
                    dict(path=str(art2), template_id='tpl1', sku='ERP-SKU-001', sha256=sha2),
                ],
            )), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'SKU ERP-SKU-001.*重复'):
                batch_contract.plan_batch(app, manifest_path)

    def test_http_endpoints_naming_preflight_conflict_code_and_open_artwork_folder_guard(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / 'input'
            output = root / 'output'
            output.mkdir()
            f1 = save_img(source / 'a' / 'dup.png', 'red')
            f2 = save_img(source / 'b' / 'dup.png', 'blue')
            outside = save_img(root / 'outside.png', 'green')

            app, _, _, _ = make_service_with_template(root)
            self.addCleanup(app.nas.shutdown)
            httpd = server.create_server(app, port=0)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))

            def post(route, payload):
                conn = http.client.HTTPConnection('127.0.0.1', httpd.server_port, timeout=10)
                body = json.dumps(payload).encode('utf-8')
                conn.request('POST', route, body=body, headers={'Content-Type': 'application/json', 'X-Workbench': '1'})
                resp = conn.getresponse()
                data = json.loads(resp.read().decode('utf-8'))
                conn.close()
                return resp.status, data

            strict_settings = dict(
                width=0, height=0, ppi=72, quality=95, fit='auto', format='png',
                input_layout='flat', input_exclude=[],
                naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=False),
            )
            status, pre = post('/api/naming/preflight', dict(input=str(source), ids=['tpl1'], settings=strict_settings))
            self.assertEqual(status, 200)
            self.assertFalse(pre['ok'])
            self.assertEqual(len(pre['conflicts']), 1)

            # /api/batch returns 400 with code='naming_conflict' so UI opens conflict modal.
            status, err_data = post('/api/batch', dict(
                ids=['tpl1'], input=str(source), output=str(output), settings=strict_settings,
            ))
            self.assertEqual(status, 400)
            self.assertEqual(err_data.get('code'), 'naming_conflict')
            self.assertIn('发现重名产品文件夹', err_data['error'])
            self.assertEqual(len(err_data.get('conflicts', [])), 1)

            # /api/open-artwork-folder blocks paths outside input directory.
            status, deny = post('/api/open-artwork-folder', dict(input=str(source), path=str(outside)))
            self.assertEqual(status, 400)
            self.assertIn('当前印花文件夹', deny['error'])
            with patch('subprocess.Popen') as popen:
                status, ok_data = post('/api/open-artwork-folder', dict(input=str(source), path=str(f1)))
                self.assertEqual(status, 200)
                self.assertTrue(ok_data['ok'])
                self.assertTrue(popen.called)

    def test_preferences_v3_migrates_to_v4_and_preserves_explicit_false(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            v3_prefs = dict(
                input='', output='', remember_output=True, preferences_version=3, limit=0,
                settings=dict(
                    width=800, height=600, ppi=72, quality=95, fit='contain', format='jpg',
                    trim=False, fit_policy=2, brightness=0, orientation='original', rotation=0,
                    input_layout='folders', input_exclude=['demo'], scale=100, offset_x=0, offset_y=0,
                    naming=dict(folder='{name}', image='{scene:02}', start=1),
                ),
            )
            (root / 'preferences.json').write_text(json.dumps(v3_prefs), encoding='utf-8')
            app = Service(root)
            self.addCleanup(app.nas.shutdown)
            s = app.preferences['settings']
            self.assertEqual(app.preferences['preferences_version'], PREFERENCES_VERSION)
            self.assertEqual((s['width'], s['fit'], s['input_layout']), (800, 'contain', 'folders'))
            self.assertIs(s['input_recursive'], True)
            self.assertIs(s['exclude_junk_dirs'], True)
            self.assertEqual(s['junk_dir_keywords'], list(DEFAULT_JUNK_DIR_KEYWORDS))
            self.assertIs(s['prefer_png_over_jpg'], True)
            self.assertIs(s['naming']['auto_dedupe'], True)

            # Explicit False values saved at v4 are preserved across restarts.
            s['prefer_png_over_jpg'] = False
            s['naming']['auto_dedupe'] = False
            app.save_preferences(dict(settings=s))
            reopened = Service(root)
            self.addCleanup(reopened.nas.shutdown)
            self.assertIs(reopened.preferences['settings']['prefer_png_over_jpg'], False)
            self.assertIs(reopened.preferences['settings']['naming']['auto_dedupe'], False)

    def test_p0_folders_ancestor_conflict_no_infinite_loop_and_no_keyerror(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td)
            f_root1 = save_img(source / 'Style.png', 'red')
            f_root2 = save_img(source / 'Style.tif', 'yellow')
            f_sub1 = save_img(source / 'Style' / 'cat.png', 'blue')
            f_sub2 = save_img(source / 'Style' / 'cat.tif', 'green')

            # Repro A: auto_dedupe=True with Style.png + Style/cat.png + Style/cat.tif must finish fast with unique folders.
            auto_settings = dict(
                format='jpg', input_layout='folders',
                naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=True),
            )
            t0 = time.perf_counter()
            report = {}
            plans = plan_outputs([(f_root1, 10, 0), (f_sub1, 10, 0), (f_sub2, 10, 0)], 2, auto_settings, engine.safe_name, source, report=report)
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 1.0)
            folders = [p['folder'].casefold() for p in plans.values()]
            self.assertEqual(len(set(folders)), 3)
            # Ensure no assigned folder is an ancestor of another assigned folder.
            for f in folders:
                parts = f.split('/')
                for i in range(1, len(parts)):
                    self.assertNotIn('/'.join(parts[:i]), folders)
            self.assertEqual(report['conflicts'], [])
            self.assertEqual(len(report['auto_renamed']), 2)

            # Repro B: strict mode (auto_dedupe=False) with Style/cat.png + Style.png + Style.tif must NOT KeyError('style').
            strict_settings = dict(
                format='jpg', input_layout='folders',
                naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=False),
            )
            with self.assertRaises(NamingConflictError) as ctx:
                plan_outputs([(f_sub1, 10, 0), (f_root1, 10, 0), (f_root2, 10, 0)], 2, strict_settings, engine.safe_name, source)
            self.assertEqual(len(ctx.exception.conflicts), 1)
            self.assertEqual(len(ctx.exception.conflicts[0]['items']), 3)

    def test_p1_manual_override_never_hijacks_innocent_normal_image_or_pollutes_preferences(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / 'input'
            output = root / 'output'
            output.mkdir()
            f_a = save_img(source / 'a' / 'dog.png', 'red')
            f_b = save_img(source / 'b' / 'dog.png', 'blue')
            f_c = save_img(source / 'c' / 'sun.png', 'green')

            app, _, _, _ = make_service_with_template(root)
            self.addCleanup(app.nas.shutdown)
            auto_settings = dict(
                width=0, height=0, ppi=72, quality=95, fit='auto', format='png',
                input_layout='flat', input_exclude=[],
                naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=True),
            )

            # Manual override a/dog -> 'sun' collides with innocent normal image c/sun -> MUST be rejected even with auto_dedupe=True!
            pre = app.naming_preflight(dict(
                input=str(source), ids=['tpl1'], settings=auto_settings,
                name_overrides={str(f_a): 'sun'},
            ))
            self.assertFalse(pre['ok'])
            self.assertEqual(len(pre['conflicts']), 1)
            self.assertEqual(pre['conflicts'][0]['reason_code'], 'override_collision')
            with self.assertRaises(NamingConflictError):
                app.batch(['tpl1'], source, output, auto_settings, name_overrides={str(f_a): 'sun'})

            # Same check with limit=2 when a/dog and c/sun are the 2 included files (b/dog excluded).
            pre_lim = app.naming_preflight(dict(
                input=str(source), ids=['tpl1'], settings=auto_settings, limit=2,
                excluded_paths=[str(f_b)], name_overrides={str(f_a): 'sun'},
            ))
            self.assertFalse(pre_lim['ok'])
            self.assertEqual(pre_lim['conflicts'][0]['reason_code'], 'override_collision')

            # Valid override + temporary excluded_path run batch WITHOUT polluting preferences.json!
            app.save_preferences(dict(input=str(source), output=str(output), settings=dict(auto_settings, name_overrides={str(f_a): 'should_strip'})))
            self.assertNotIn('name_overrides', app.preferences['settings'])
            app.batch(
                ['tpl1'], source, output, auto_settings,
                excluded_paths=[str(f_b)], name_overrides={str(f_a): 'dog_custom'},
            )
            task = wait_idle(app)
            self.assertEqual(task['status'], 'done', task['error'])
            reopened = Service(root / 'data')
            self.addCleanup(reopened.nas.shutdown)
            self.assertNotIn('name_overrides', reopened.preferences['settings'])
            self.assertNotIn(str(f_b), reopened.preferences['settings'].get('skipped_artworks', []))

    def test_p1_unified_preflight_for_local_flat_and_cloud_sku_normalization(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / 'input'
            output = root / 'output'
            output.mkdir()
            save_img(source / 'a' / 'dog.png', 'red')
            save_img(source / 'b' / 'dog.png', 'blue')

            app, _, _, _ = make_service_with_template(root)
            self.addCleanup(app.nas.shutdown)

            # 1) local + flat with default sequential numbering (1.jpg..4.jpg) has NO conflict even in strict mode!
            local_flat_seq = dict(
                width=0, height=0, ppi=72, quality=95, fit='auto', format='jpg',
                input_layout='flat', input_exclude=[], output_layout='flat',
                naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=False),
            )
            pre_seq = app.naming_preflight(dict(input=str(source), ids=['tpl1'], settings=local_flat_seq))
            self.assertTrue(pre_seq['ok'], pre_seq)
            self.assertEqual(pre_seq['conflicts'], [])

            # 2) local + flat with custom {artwork}_{scene:02} and auto_dedupe=True returns flat_auto_renamed!
            local_flat_auto = dict(
                local_flat_seq, flat_naming='{artwork}_{scene:02}',
                naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=True),
            )
            pre_flat_auto = app.naming_preflight(dict(input=str(source), ids=['tpl1'], settings=local_flat_auto))
            self.assertTrue(pre_flat_auto['ok'])
            self.assertEqual(len(pre_flat_auto['flat_auto_renamed']), 2)
            self.assertEqual(len(pre_flat_auto['auto_renamed']), 2)

            # 3) folders + persistent cloud with A/B.png and A-B.png: unified cloud SKU collision detection & auto-dedupe!
            sku_source = root / 'sku_input'
            save_img(sku_source / 'A' / 'B.png', 'red')
            save_img(sku_source / 'A-B.png', 'blue')
            cloud_strict = dict(
                width=0, height=0, ppi=72, quality=95, fit='auto', format='jpg',
                input_layout='folders', input_exclude=[],
                naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=False),
            )
            pre_sku = app.naming_preflight(dict(
                input=str(sku_source), ids=['tpl1'], settings=cloud_strict, cloud={'product': 'demo'},
            ))
            self.assertFalse(pre_sku['ok'])
            self.assertEqual(len(pre_sku['conflicts']), 1)
            self.assertEqual(pre_sku['conflicts'][0]['reason_code'], 'cloud_sku_collision')
            with self.assertRaises(NamingConflictError):
                app.prepare_batch(['tpl1'], sku_source, output, cloud_strict, cloud={'product': 'demo'})

            # With auto_dedupe=True, persistent cloud prepare_batch resolves A/B vs A-B into unique SKUs!
            cloud_auto = dict(cloud_strict, naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=True))
            plan = app.prepare_batch(['tpl1'], sku_source, output, cloud_auto, cloud={'product': 'demo'})
            skus = {row['sku'] for row in plan['cloud']['rows']}
            self.assertEqual(skus, {'A-B', 'A-B_2'})

    def test_p1_strict_flat_missing_scene_rule_conflict_and_clean_artwork_base_name(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / 'input'
            f_single = save_img(source / 'dog.png', 'red')
            app, _, _, _ = make_service_with_template(root)
            self.addCleanup(app.nas.shutdown)

            # Single image + 2 scenes + flat_naming='{artwork}' (missing {scene}) -> rule_level conflict!
            bad_flat = dict(
                width=0, height=0, ppi=72, quality=95, fit='auto', format='jpg',
                input_layout='flat', input_exclude=[], output_layout='flat', flat_naming='{artwork}',
                naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=False),
            )
            pre = app.naming_preflight(dict(input=str(source), ids=['tpl1'], settings=bad_flat))
            self.assertFalse(pre['ok'])
            self.assertEqual(len(pre['conflicts']), 1)
            self.assertTrue(pre['conflicts'][0]['rule_level'])
            self.assertEqual(pre['conflicts'][0]['reason_code'], 'missing_scene_var')
            self.assertIn('{scene:02}', pre['conflicts'][0]['resolution_hint'])
            with self.assertRaisesRegex(NamingConflictError, 'scene:02'):
                plan_flat_outputs([(f_single, 10, 0)], [('DemoTpl', [1, 2])], bad_flat, engine.safe_name, source)

            # Multi-scene artwork collision uses clean editable_name='dog' (never 'dog_02.jpg').
            source2 = root / 'input2'
            f1 = save_img(source2 / 'd1' / 'dog.png', 'red')
            f2 = save_img(source2 / 'd2' / 'dog.png', 'blue')
            flat_with_scene = dict(bad_flat, flat_naming='{artwork}_{scene:02}')
            pre2 = app.naming_preflight(dict(input=str(source2), ids=['tpl1'], settings=flat_with_scene))
            self.assertFalse(pre2['ok'])
            self.assertEqual(len(pre2['conflicts']), 1)
            self.assertFalse(pre2['conflicts'][0]['rule_level'])
            self.assertEqual([it['editable_name'] for it in pre2['conflicts'][0]['items']], ['dog', 'dog'])
            plans = plan_flat_outputs(
                [(f1, 10, 0), (f2, 10, 0)], [('DemoTpl', [1, 2])],
                dict(flat_with_scene, name_overrides={str(f2): 'dog_2'}), engine.safe_name, source2,
            )
            self.assertEqual(plans[0]['d1/dog.png']['files'], ['dog_01.jpg', 'dog_02.jpg'])
            self.assertEqual(plans[0]['d2/dog.png']['files'], ['dog_2_01.jpg', 'dog_2_02.jpg'])

    def test_p2_performance_long_flat_names_true_counts_overview_invert_and_constant_rule_suggestion(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) O(N) performance for 1000 items under constant folder rule + suggest_grouped_layout=False!
            fake_files = [(root / f'sub{i % 5}' / f'art_{i}.png', 100, 0) for i in range(1000)]
            const_settings = dict(
                format='jpg', input_layout='flat',
                naming=dict(folder='固定款', image='{scene:02}', start=1, auto_dedupe=True),
            )
            t0 = time.perf_counter()
            report = {}
            plans = plan_outputs(fake_files, 2, const_settings, engine.safe_name, root, report=report)
            self.assertLess(time.perf_counter() - t0, 1.5)
            self.assertEqual(len(plans), 1000)
            self.assertFalse(report['suggest_grouped_layout'])

            # 2) Flat mode long stem (>100 chars) safely hash-truncated without collision.
            long_a = root / ('x' * 110 + '_alpha.png')
            long_b = root / ('x' * 110 + '_beta.png')
            flat_plans = plan_flat_outputs(
                [(long_a, 10, 0), (long_b, 10, 0)], [('Tpl', [1])],
                dict(format='jpg', output_layout='flat', flat_naming='{artwork}_{scene:02}'),
                engine.safe_name, root,
            )
            names = [p['files'][0] for p in flat_plans[0].values()]
            self.assertEqual(len(set(names)), 2)
            self.assertTrue(all(len(n) <= 100 for n in names))

            # 3) True total count (205 > 200 cap) & overview invert respects junk dir + prefer_png!
            dup_dir = root / 'many_dups'
            dup_dir.mkdir()
            img_bytes_png = root / '_tpl.png'
            img_bytes_jpg = root / '_tpl.jpg'
            save_img(img_bytes_png, 'red', (4, 4))
            save_img(img_bytes_jpg, 'blue', (4, 4))
            png_raw = img_bytes_png.read_bytes()
            jpg_raw = img_bytes_jpg.read_bytes()
            for i in range(205):
                (dup_dir / f'item_{i:03d}.png').write_bytes(png_raw)
                (dup_dir / f'item_{i:03d}.jpg').write_bytes(jpg_raw)
            (dup_dir / '参考').mkdir()
            (dup_dir / '参考' / 'junk.png').write_bytes(png_raw)

            app = Service(root / 'data')
            self.addCleanup(app.nas.shutdown)
            listing = app.artworks(dup_dir, limit=10, exclude=[], exclude_junk_dirs=True, prefer_png_over_jpg=True)
            self.assertEqual(listing['filtered_duplicates_total'], 205)
            self.assertEqual(len(listing['auto_filtered_duplicates']), 200)

            inv_dir = root / 'inv_dir'
            save_img(inv_dir / 'keep.png', 'red', (8, 8))
            save_img(inv_dir / 'keep.jpg', 'blue', (8, 8))
            save_img(inv_dir / 'other.png', 'green', (8, 8))
            save_img(inv_dir / 'old' / 'stale.png', 'yellow', (8, 8))
            inverted = app.invert_overview_selection(
                str(inv_dir), [], [], [str((inv_dir / 'keep.png').resolve())],
                exclude_junk_dirs=True, prefer_png_over_jpg=True,
            )
            self.assertEqual(inverted['selected'], [str((inv_dir / 'other.png').resolve())])

    def test_round2_p1_resume_does_not_leak_transient_exclusions_to_preferences(self):
        for output_layout in ('folders', 'flat'):
            with self.subTest(output_layout=output_layout), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                source = root / 'input'
                output = root / 'output'
                a_dog = save_img(source / 'a' / 'dog.png', 'red')
                b_dog = save_img(source / 'b' / 'dog.png', 'blue')
                keep_skip = save_img(source / 'c' / 'permanent_skip.png', 'green')
                app, _, _, _ = make_service_with_template(root)
                self.addCleanup(app.nas.shutdown)

                base_settings = dict(
                    width=0, height=0, ppi=72, quality=95, fit='auto', format='jpg',
                    input_layout='flat', input_exclude=[], output_layout=output_layout,
                    skipped_artworks=[str(keep_skip)],
                    naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=False),
                )
                if output_layout == 'flat':
                    base_settings['flat_naming'] = '{artwork}_{scene:02}'

                # Seed preferences.json with persistent skipped_artworks=[keep_skip].
                app.save_preferences(dict(input=str(source), output=str(output), settings=base_settings))

                # Submit batch with temporary excluded_paths=[b_dog].
                app.batch(
                    ['tpl1'], str(source), str(output), base_settings,
                    excluded_paths=[str(b_dog)],
                )
                task = wait_idle(app)
                self.assertEqual(task['status'], 'done', task.get('error'))

                prefs_after_first = json.loads((root / 'data' / 'preferences.json').read_text(encoding='utf-8'))
                self.assertEqual(prefs_after_first['settings']['skipped_artworks'], [str(keep_skip.resolve())])

                # Simulate interruption/partial output then resume from history.
                entry = app.history[0]
                batch_dir = Path(entry['path'])
                jpgs = sorted(batch_dir.rglob('*.jpg'))
                self.assertTrue(jpgs)
                jpgs[0].unlink()

                app.resume(entry['path'])
                task2 = wait_idle(app)
                self.assertEqual(task2['status'], 'done', task2.get('error'))
                self.assertTrue(jpgs[0].is_file())

                # Verify preferences.json on disk & after restart never leaked b_dog, while keep_skip remains intact.
                prefs_after_resume = json.loads((root / 'data' / 'preferences.json').read_text(encoding='utf-8'))
                self.assertEqual(prefs_after_resume['settings']['skipped_artworks'], [str(keep_skip.resolve())])
                reopened = Service(root / 'data')
                self.addCleanup(reopened.nas.shutdown)
                self.assertEqual(reopened.preferences['settings']['skipped_artworks'], [str(keep_skip.resolve())])

                # Next fresh batch without transient excluded_paths still sees a/dog + b/dog conflict (b/dog not dropped!).
                pre_next = reopened.naming_preflight(dict(
                    input=str(source), ids=['tpl1'], settings=reopened.preferences['settings'],
                ))
                self.assertFalse(pre_next['ok'])
                self.assertEqual(len(pre_next['conflicts']), 1)
                self.assertEqual(len(pre_next['conflicts'][0]['items']), 2)
                self.assertEqual(str(a_dog.resolve()), pre_next['conflicts'][0]['items'][0]['path'])
                self.assertEqual(str(b_dog.resolve()), pre_next['conflicts'][0]['items'][1]['path'])

    def test_round2_p1_flat_missing_artwork_var_and_ancestor_and_limit_reverify(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app, _, _, _ = make_service_with_template(root)
            self.addCleanup(app.nas.shutdown)

            # 1) Strict flat multi-artwork rule '{scene:02}' (lacks {artwork} and {index}) -> rule_level conflict.
            s_flat = root / 'flat_scene_only'
            save_img(s_flat / 'a.png', 'red')
            save_img(s_flat / 'b.png', 'blue')
            flat_settings = dict(
                width=0, height=0, ppi=72, quality=95, fit='auto', format='jpg',
                input_layout='flat', input_exclude=[], output_layout='flat', flat_naming='{scene:02}',
                naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=False),
            )
            pre = app.naming_preflight(dict(input=str(s_flat), ids=['tpl1'], settings=flat_settings))
            self.assertFalse(pre['ok'])
            self.assertEqual(len(pre['conflicts']), 1)
            self.assertTrue(pre['conflicts'][0]['rule_level'])
            self.assertEqual(pre['conflicts'][0]['reason_code'], 'missing_artwork_var')
            self.assertIn('{artwork}', pre['conflicts'][0]['resolution_hint'])
            # Even with manual name_overrides, rule still cannot distinguish artworks.
            pre_ovr = app.naming_preflight(dict(
                input=str(s_flat), ids=['tpl1'], settings=flat_settings,
                name_overrides={str(s_flat / 'b.png'): 'b_renamed'},
            ))
            self.assertFalse(pre_ovr['ok'])
            self.assertTrue(pre_ovr['conflicts'][0]['rule_level'])
            self.assertEqual(pre_ovr['conflicts'][0]['reason_code'], 'missing_artwork_var')
            # Excluding one of the 2 artworks leaves only 1 artwork -> resolves cleanly!
            pre_one = app.naming_preflight(dict(
                input=str(s_flat), ids=['tpl1'], settings=flat_settings,
                excluded_paths=[str(s_flat / 'b.png')],
            ))
            self.assertTrue(pre_one['ok'])

            # 2) Strict folders ancestor_collision (Style.png + Style/cat.png) -> resolves when root Style.png is renamed.
            s_anc = root / 'anc_input'
            f_root = save_img(s_anc / 'Style.png', 'red')
            save_img(s_anc / 'Style' / 'cat.png', 'blue')
            anc_settings = dict(
                width=0, height=0, ppi=72, quality=95, fit='auto', format='jpg',
                input_layout='folders', input_exclude=[], output_layout='folders',
                naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=False),
            )
            pre_anc = app.naming_preflight(dict(input=str(s_anc), ids=['tpl1'], settings=anc_settings))
            self.assertFalse(pre_anc['ok'])
            self.assertEqual(pre_anc['conflicts'][0]['reason_code'], 'ancestor_collision')
            pre_anc_ok = app.naming_preflight(dict(
                input=str(s_anc), ids=['tpl1'], settings=anc_settings,
                name_overrides={str(f_root): 'Style_2'},
            ))
            self.assertTrue(pre_anc_ok['ok'])

            # 3) limit=2 server re-verify surfaces newly slid-in c/sun.png override collision.
            s_lim = root / 'lim_input'
            f_a = save_img(s_lim / 'a' / 'dog.png', 'red')
            f_b = save_img(s_lim / 'b' / 'dog.png', 'blue')
            f_c = save_img(s_lim / 'c' / 'sun.png', 'green')
            lim_settings = dict(
                width=0, height=0, ppi=72, quality=95, fit='auto', format='jpg',
                input_layout='flat', input_exclude=[], output_layout='folders',
                naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=False),
            )
            pre_lim = app.naming_preflight(dict(
                input=str(s_lim), ids=['tpl1'], settings=lim_settings, limit=2,
                excluded_paths=[str(f_b)], name_overrides={str(f_a): 'sun'},
            ))
            self.assertFalse(pre_lim['ok'])
            self.assertEqual(len(pre_lim['conflicts']), 1)
            self.assertEqual(pre_lim['conflicts'][0]['reason_code'], 'override_collision')
            paths_in_conflict = {it['path'] for it in pre_lim['conflicts'][0]['items']}
            self.assertEqual(paths_in_conflict, {str(f_a.resolve()), str(f_c.resolve())})

    def test_round2_p2_cloud_folders_long_sku_100_char_parity_folders_and_flat(self):
        import nas_protocol as smb

        for output_layout in ('folders', 'flat'):
            with self.subTest(output_layout=output_layout), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                source = root / 'input'
                output = root / 'output'
                stem_a = 'a' * 93 + '_1'  # 95 chars; Style- + 95 = 101 chars
                stem_b = 'a' * 93 + '_2'  # 95 chars; shares first 93 chars, distinct hash!
                save_img(source / 'Style' / f'{stem_a}.png', 'red')
                save_img(source / 'Style' / f'{stem_b}.png', 'blue')
                app, _, _, _ = make_service_with_template(root)
                self.addCleanup(app.nas.shutdown)

                settings = dict(
                    width=0, height=0, ppi=72, quality=95, fit='auto', format='jpg',
                    input_layout='folders', input_exclude=[], output_layout=output_layout,
                    naming=dict(folder='{name}', image='{scene:02}', start=1, auto_dedupe=False),
                )
                pre = app.naming_preflight(dict(input=str(source), ids=['tpl1'], settings=settings, cloud={}))
                self.assertTrue(pre['ok'], pre)
                self.assertEqual(pre['conflicts'], [])

                plan = app.prepare_batch(['tpl1'], str(source), str(output), settings, cloud={})
                skus = sorted({row['sku'] for row in plan['cloud']['rows']})
                expected_a = cloud_sku_name(f'Style/{stem_a}', sku_mode='dash', max_len=100)
                expected_b = cloud_sku_name(f'Style/{stem_b}', sku_mode='dash', max_len=100)
                self.assertNotEqual(expected_a, expected_b)
                self.assertEqual(skus, sorted([expected_a, expected_b]))
                for sku in skus:
                    self.assertLessEqual(smb.length(sku), 100)
                    self.assertEqual(smb.component(sku, 100), sku)
                self.assertEqual(sorted(pre['occupied_skus']), sorted([expected_a.casefold(), expected_b.casefold()]))


if __name__ == '__main__':
    unittest.main()
