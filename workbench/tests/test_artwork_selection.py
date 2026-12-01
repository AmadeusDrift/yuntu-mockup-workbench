import unittest
from pathlib import Path
import tempfile
from unittest.mock import patch
from artwork_selection import checked, for_source, select_paths


class SelectionTests(unittest.TestCase):
    def test_skip_takes_precedence_in_both_export_scopes(self):
        files = [Path('a.png').resolve(), Path('b.png').resolve(), Path('c.png').resolve()]
        settings = checked({'skipped_artworks': [str(files[1])]})
        self.assertEqual(select_paths(files, settings), [files[0], files[2]])
        settings.update(export_scope='selected', selected_artworks=[str(p) for p in files[:2]])
        self.assertEqual(select_paths(files, settings), [files[0]])

    def test_search_uses_full_relative_path_before_paging_and_counts_skipped(self):
        from PIL import Image
        from service import Service

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'input'
            category = source / 'Snow'
            category.mkdir(parents=True)
            for path in (source/'first.png', category/'sku-2.png', category/'sku-10.png'):
                Image.new('RGB', (12, 12), 'white').save(path)
            app = Service(root/'data')
            self.addCleanup(app.nas.shutdown)
            results = app.artworks(source, offset=1, limit=1, query='sNoW', skipped=[str(source/'first.png')])
            self.assertEqual((results['total'], results['total_all'], results['skipped_count']), (2, 3, 1))
            self.assertEqual([row['name'] for row in results['files']], ['Snow/sku-10.png'])

    def test_cached_thumbnail_keeps_original_metadata_without_decoding_source(self):
        from PIL import Image
        from service import Service

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'input'
            source.mkdir()
            image_path = source / '印花.png'
            with Image.new('RGBA', (380, 250), (10, 40, 80, 128)) as image:
                image.save(image_path)
            app = Service(root / 'data')
            first = app.artworks(source)['files'][0]
            restored = Service(root / 'data')
            with patch('artwork_sources.thumbnail', side_effect=AssertionError('缓存命中时不应解码原图')):
                self.assertEqual(restored.artworks(source)['files'][0], first)
            self.assertEqual((first['width'], first['height'], first['has_alpha']), (380, 250, True))

            cached = app.root / 'artworks' / Path(first['url']).name
            cached.write_bytes(b'corrupt thumbnail')
            self.assertEqual(restored.artworks(source)['files'][0], first)
            with Image.open(cached) as thumbnail:
                thumbnail.verify()

            with Image.new('RGB', (440, 260), 'blue') as image:
                image.save(image_path)
            updated = restored.artworks(source)['files'][0]
            self.assertNotEqual(updated['url'], first['url'])
            self.assertEqual((updated['width'], updated['height'], updated['has_alpha']), (440, 260, False))

    def test_artwork_list_uses_one_discovery_for_paging_and_exclusions(self):
        from PIL import Image
        from artwork_sources import discover
        from service import Service

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sources = root / 'input'
            sources.mkdir()
            with Image.new('RGB', (10, 10), 'white') as image:
                for name in ('sku-2.png', 'sku-10.png', 'sku-11-参考.png'):
                    image.save(sources / name)
            app = Service(root / 'data')
            with patch('artwork_sources.discover', wraps=discover) as scan:
                result = app.artworks(sources, offset=1, limit=1)
            self.assertEqual([entry['name'] for entry in result['files']], ['sku-10.png'])
            self.assertEqual(result['excluded'], ['sku-11-参考.png'])
            self.assertEqual(result['total_all'], 2)
            self.assertEqual(scan.call_count, 1)

    def test_paused_batch_can_import_a_new_template_and_open_its_output(self):
        import threading
        import time
        from service import Service

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            output = root / 'output'
            output.mkdir()
            app = Service(root/'data')
            self.addCleanup(app.nas.shutdown)
            finished = threading.Event()
            running = threading.Event()
            advance = threading.Event()

            def batch():
                running.set()
                advance.wait(2)
                finished.set()

            result = app.start('batch', batch, output_directory=output)
            try:
                self.assertTrue(running.wait(1))
                app.command('pause')
                mock_template = {'id': 'second', 'path': str(root/'new.psd'), 'name': 'new'}
                with patch('service.catalog.inspect', return_value=mock_template):
                    self.assertEqual(app.scan([mock_template['path']])['imported'], 1)
                self.assertEqual(app.task['task_id'], result['task_id'])
                self.assertEqual(app.task['status'], 'paused')
                self.assertEqual(app.templates, [mock_template])
                with self.assertRaisesRegex(ValueError, '已有模板'):
                    app.scan([mock_template['path']])
                with patch('service.os.startfile', create=True) as opened:
                    app.open_output(app.task['outputDirectory'])
                    opened.assert_called_once_with(str(output))
                    with self.assertRaises(ValueError):
                        app.open_output(root)
                app.command('resume')
                self.assertEqual(app.task['status'], 'running')
            finally:
                advance.set()
                self.assertTrue(finished.wait(2))
                deadline = time.monotonic() + 2
                while app.control is not None and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertIsNone(app.control)

    def test_real_batch_selection_limit_override_and_resume(self):
        import engine
        from parallel_batch import run_batch
        from PIL import Image
        import json
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder); source=root/'input';source.mkdir();output=root/'out';output.mkdir()
            for name in ('a','b','c'):
                Image.new('RGBA',(40,40),'red').save(source/(name+'.png'))
            manifest=root/'template.json'
            engine.write_json(manifest,dict(version=4,workbench=True,scenes=[dict(name='test',width=40,height=40,ops=[dict(kind='slot',native_size=[40,40],quad=[[0,0],[40,0],[40,40],[0,40]])])]))
            settings=dict(width=0,height=0,ppi=300,quality=100,fit='contain',format='png',input_layout='flat',export_scope='selected',selected_artworks=[str(source/'c.png'),str(source/'b.png')],artwork_placements={str(source/'b.png'):{'scale':50,'offset_y':10}})
            dest,state=run_batch(engine,manifest,source,output,settings,limit=1,workers=1)
            self.assertEqual(len(state['records']),1)
            self.assertEqual(state['identity']['files'][0][0],'b.png')
            saved=next(dest.rglob('*.png'))
            renderer=engine.Renderer(manifest)
            expected=list(renderer.render(source/'b.png',engine.settings_checked(settings)))[0][1]
            with Image.open(saved) as actual:
                self.assertEqual(actual.tobytes(),expected.tobytes())
                self.assertNotEqual(actual.getchannel('A').getbbox(),(0,0,40,40))
            expected.close()
            _,resumed=run_batch(engine,manifest,source,output,settings,limit=1,resume=dest,workers=1)
            self.assertEqual(resumed['records'],state['records'])
            settings['export_scope']='all'
            _,all_state=run_batch(engine,manifest,source,output,settings,workers=1)
            self.assertEqual(len(all_state['records']),3)

    def test_override_only_changes_target_position(self):
        with tempfile.TemporaryDirectory() as folder:
            a, b = Path(folder)/'a.png', Path(folder)/'b.png'
            settings = checked({'scale':100, 'offset_y':0, 'brightness':7,
                                'artwork_placements':{str(a):{'scale':80, 'offset_y':12}}})
            self.assertEqual(for_source(settings,a)['scale'],80)
            self.assertEqual(for_source(settings,a)['brightness'],7)
            self.assertEqual(for_source(settings,b)['scale'],100)
            self.assertEqual(settings['scale'],100)

    def test_default_all_and_selection_keep_folder_order(self):
        files = [Path('a.png').resolve(),Path('b.png').resolve(),Path('c.png').resolve()]
        self.assertEqual(select_paths(files,{}),files)
        settings={'export_scope':'selected','selected_artworks':[str(files[2]),str(files[0])]}
        self.assertEqual(select_paths(files,settings),[files[0],files[2]])
        with self.assertRaises(ValueError): select_paths(files,{'export_scope':'selected'})
        with self.assertRaises(ValueError): select_paths(files,{'export_scope':'selected','selected_artworks':['missing.png']})

    def test_invalid_override_rejected(self):
        for values in ({'scale':0},{'offset_x':float('nan')},{'brightness':5}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                checked({'artwork_placements':{'a.png':values}})
