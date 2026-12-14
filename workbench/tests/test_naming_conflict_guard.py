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
from export_naming import NamingConflictError, folder_rule_warning, plan_flat_outputs, plan_outputs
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
            self.assertEqual(sum(d['image_count'] for d in excluded_dirs), 4)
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
            self.assertEqual(listing['excluded_dirs_summary']['image_count'], 4)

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


if __name__ == '__main__':
    unittest.main()
