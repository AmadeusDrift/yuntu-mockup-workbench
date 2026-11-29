import copy
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import catalog
import engine
from service import Service


def make_batch(root, names=('art10.png', 'art2.png', 'art1.png')):
    source = root / 'input'; source.mkdir()
    output = root / 'output'; output.mkdir()
    cache = root / 'cache'; cache.mkdir()
    for name in names:
        Image.new('RGB', (24, 24), 'green').save(source / name)
    scenes = []
    for name, color in [('7', 'red'), ('2', 'blue'), ('4', 'yellow')]:
        Image.new('RGBA', (24, 24), color).save(cache / (name + '.png'))
        scenes.append(dict(name=name, width=24, height=24, slots=0, fixed=True,
                           ops=[dict(kind='static', asset=name + '.png')]))
    manifest = cache / 'template.json'
    manifest.write_text(json.dumps(dict(version=4, workbench=True, scenes=scenes)))
    settings = dict(width=0, height=0, ppi=72, quality=95, fit='auto', format='png',
                    naming=dict(folder='{index:03}', image='{scene:02}', start=1))
    return manifest, source, output, settings


class ExportRuleTests(unittest.TestCase):
    def test_flat_batch_uses_one_folder_and_resumes_original_scene_selection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, source, output, settings = make_batch(root, ('flower.png', 'leaf.png'))
            settings.update(output_layout='flat', flat_naming='{scene}_{artwork}_{template}')
            app = self.batch_service(root)
            selection = {'a': ['3', '1'], 'b': ['2']}
            app.batch(['a', 'b'], source, output, settings, scene_selection=selection)
            self.wait_for_batch(app)
            batch, = output.iterdir()
            expected = {f'{scene}_{art}_{template}.png' for art in ('flower', 'leaf')
                        for template, scenes in [('Alpha', (1, 3)), ('Beta', (2,))] for scene in scenes}
            self.assertEqual({p.name for p in batch.glob('*.png')}, expected)
            with Image.open(batch / '3_flower_Alpha.png') as image:
                self.assertEqual(image.getpixel((12, 12)), (255, 255, 0, 255))
            self.assertEqual([s['mode'] for s in app.templates[0]['scenes']], ['replace'] * 3)
            path = batch / '2_leaf_Beta.png'
            path.unlink()
            intact = batch / '1_leaf_Alpha.png'
            stamp = intact.stat().st_mtime_ns
            app.resume(app.history[0]['path'])
            self.wait_for_batch(app)
            self.assertTrue(path.is_file())
            self.assertEqual(intact.stat().st_mtime_ns, stamp)

    def test_flat_sequences_continue_across_templates_and_reject_collisions(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, source, output, settings = make_batch(root, ('flower.png', 'leaf.png'))
            app = self.batch_service(root)
            settings.update(output_layout='flat', flat_naming='{scene}_{artwork}')
            with self.assertRaisesRegex(ValueError, '重名'):
                app.batch(['a', 'b'], source, output, settings)
            self.assertEqual(list(output.iterdir()), [])
            settings.pop('flat_naming')
            app.batch(['a', 'b'], source, output, settings)
            self.wait_for_batch(app)
            batch, = output.iterdir()
            self.assertEqual({p.name for p in batch.glob('*.png')}, {f'{i}.png' for i in range(1, 13)})
            with Image.open(batch / '7.png') as image:
                self.assertEqual(image.getpixel((12, 12)), (255, 0, 0, 255))

    def test_selected_scenes_also_apply_to_normal_folder_layout(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, source, output, settings = make_batch(root, ('flower.png',))
            app = self.batch_service(root)
            with self.assertRaisesRegex(ValueError, '至少选择'):
                app.batch(['a'], source, output, settings, scene_selection={'a': []})
            app.batch(['a'], source, output, settings, scene_selection={'a': ['2']})
            self.wait_for_batch(app)
            image_path, = output.rglob('*.png')
            self.assertEqual(image_path.relative_to(output).parts[2:], ('001', '01.png'))
            with Image.open(image_path) as image:
                self.assertEqual(image.getpixel((12, 12)), (0, 0, 255, 255))
            image_path.unlink()
            app.resume(app.history[0]['path'])
            self.wait_for_batch(app)
            self.assertTrue(image_path.is_file())

    def test_grouped_custom_name_can_include_template_and_actual_artwork(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, source, output, settings = make_batch(root, ('flower.png',))
            (source / 'product').mkdir()
            (source / 'flower.png').rename(source / 'product' / 'flower.png')
            settings.update(input_layout='folders')
            settings['naming']['image'] = '{scene}_{artwork}_{template}'
            app = self.batch_service(root)
            app.batch(['a'], source, output, settings)
            self.wait_for_batch(app)
            self.assertEqual({p.name for p in output.rglob('*.png')},
                             {f'{n}_flower_Alpha.png' for n in (1, 2, 3)})

    def test_flat_resume_runs_templates_that_had_not_started(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, source, output, settings = make_batch(root, ('flower.png',))
            settings.update(output_layout='flat')
            app = self.batch_service(root)
            batch_engine = engine.batch

            def stop_after_template(*args, **kwargs):
                result = batch_engine(*args, **kwargs)
                app.control.stop.set()
                return result

            with patch.object(engine, 'batch', stop_after_template):
                app.batch(['a', 'b'], source, output, settings, scene_selection={'a': ['2'], 'b': ['3']})
                self.wait_for_batch(app)
            batch, = output.iterdir()
            self.assertEqual(app.history[0]['status'], '已停止')
            self.assertEqual({p.name for p in batch.glob('*.png')}, {'1.png'})
            app.resume(app.history[0]['path'])
            self.wait_for_batch(app)
            self.assertEqual({p.name for p in batch.glob('*.png')}, {'1.png', '2.png'})
            with Image.open(batch / '2.png') as image:
                self.assertEqual(image.getpixel((12, 12)), (255, 255, 0, 255))

    def test_flat_resume_detects_reordered_scenes_that_would_rename_existing_outputs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, source, output, settings = make_batch(root, ('flower.png',))
            settings.update(output_layout='flat', flat_naming='{scene}')
            app = self.batch_service(root)
            app.batch(['a'], source, output, settings, scene_selection={'a': ['2']})
            self.wait_for_batch(app)
            scenes = app.templates[0]['scenes']
            scenes[0], scenes[1] = scenes[1], scenes[0]
            app.resume(app.history[0]['path'])
            self.wait_for_batch(app, status='failed')
            batch, = output.iterdir()
            self.assertEqual({p.name for p in batch.glob('*.png')}, {'2.png'})

    def test_flat_retry_preserves_an_unrelated_file_created_during_publication(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, source, output, settings = make_batch(root, ('flower.png',))
            settings.update(output_layout='flat')
            app = self.batch_service(root)
            move = 'rename' if os.name == 'nt' else 'link'
            publish = getattr(os, move)

            def create_collision(staged, target, *args, **kwargs):
                if Path(target).name == '2.png':
                    Path(target).write_bytes(b'unrelated file')
                return publish(staged, target, *args, **kwargs)

            with patch.object(os, move, create_collision):
                app.batch(['a'], source, output, settings)
                self.wait_for_batch(app, status='failed')
            batch, = output.iterdir()
            app.resume(app.history[0]['path'])
            self.wait_for_batch(app)
            self.assertEqual((batch / '2.png').read_bytes(), b'unrelated file')
            self.assertEqual(app.history[0]['counts']['failed'], 1)
            (batch / '2.png').unlink()
            app.resume(app.history[0]['path'])
            self.wait_for_batch(app)
            self.assertEqual(app.history[0]['counts']['success'], 1)
            with Image.open(batch / '2.png') as image:
                self.assertEqual(image.getpixel((12, 12)), (0, 0, 255, 255))

    @staticmethod
    def batch_service(root):
        app = Service(root / 'data')
        base = json.loads((root / 'cache' / 'template.json').read_text())
        app.templates = [dict(id=ident, name=name, digest=ident, scenes=[
            dict(id=str(i), name=str(i), mode='replace', targets=['print'], candidates=[dict(id='print')])
            for i in (1, 2, 3)]) for ident, name in [('a', 'Alpha'), ('b', 'Beta')]]

        def manifest(template):
            selected = [s for s in template['scenes'] if s['mode'] != 'skip']
            key = template['id'] + ''.join(s['id'] for s in selected)
            folder = app.cache.root / (key + '0' * 64)[:64]
            folder.mkdir(exist_ok=True)
            for scene in base['scenes']:
                asset = scene['ops'][0]['asset']
                (folder / asset).write_bytes((root / 'cache' / asset).read_bytes())
            path = folder / 'template.json'
            path.write_text(json.dumps(dict(base, scenes=[base['scenes'][int(s['id']) - 1] for s in selected])))
            return path

        app.manifest = manifest
        return app

    def wait_for_batch(self, app, status='done'):
        for _ in range(300):
            if app.task['status'] not in ('running', 'paused', 'stopping'):
                break
            time.sleep(.01)
        self.assertEqual(app.task['status'], status, app.task['error'])

    def test_numbered_folders_are_deterministic_and_images_follow_scene_order(self):
        import parallel_batch
        with tempfile.TemporaryDirectory() as td:
            manifest, source, output, settings = make_batch(Path(td))
            original = parallel_batch.prepare_product
            def delayed(renderer, path, *args):
                if Path(path).name == 'art1.png': time.sleep(.05)
                return original(renderer, path, *args)
            with patch.object(parallel_batch, 'prepare_product', delayed):
                dest, state = engine.batch(manifest, source, output, settings)
            self.assertEqual(state['records']['art1.png']['outputs'], [str(Path('001') / f'{i:02}.png') for i in (1, 2, 3)])
            self.assertEqual(state['records']['art10.png']['outputs'][0], str(Path('003') / '01.png'))
            for index, color in [(1, (255, 0, 0, 255)), (2, (0, 0, 255, 255)), (3, (255, 255, 0, 255))]:
                with Image.open(dest / '001' / f'{index:02}.png') as image:
                    self.assertEqual(image.getpixel((12, 12)), color)
            before = {p: p.stat().st_mtime_ns for p in dest.glob('*/*.png')}
            engine.batch(manifest, source, output, settings, resume=dest)
            self.assertTrue(all(p.stat().st_mtime_ns == stamp for p, stamp in before.items()))
            changed = copy.deepcopy(settings); changed['naming']['start'] = 20
            with self.assertRaisesRegex(ValueError, '不能继续'):
                engine.batch(manifest, source, output, changed, resume=dest)

    def test_source_folder_and_custom_prefixes_and_start(self):
        with tempfile.TemporaryDirectory() as td:
            manifest, source, output, settings = make_batch(Path(td), ('flower.png',))
            settings['naming'] = dict(folder='{name}', image='{scene:02}', start=1)
            dest, _ = engine.batch(manifest, source, output, settings)
            self.assertTrue((dest / 'flower' / '01.png').is_file())
            settings['naming'] = dict(folder='ITEM_{index:04}', image='{folder}_{scene:02}', start=12)
            dest, _ = engine.batch(manifest, source, output, settings)
            self.assertTrue((dest / 'ITEM_0012' / 'ITEM_0012_01.png').is_file())

    def test_numbering_allows_same_stem_with_different_extensions(self):
        with tempfile.TemporaryDirectory() as td:
            manifest, source, output, settings = make_batch(Path(td), ('same.png', 'same.jpg'))
            dest, state = engine.batch(manifest, source, output, settings)
            self.assertEqual({Path(r['outputs'][0]).parts[0] for r in state['records'].values()}, {'001', '002'})

    def test_legacy_settings_keep_existing_naming_and_resume(self):
        with tempfile.TemporaryDirectory() as td:
            manifest, source, output, settings = make_batch(Path(td), ('flower.png',))
            del settings['naming']
            dest, state = engine.batch(manifest, source, output, settings)
            self.assertTrue((dest / 'flower' / 'flower_01.png').is_file())
            self.assertEqual(state['identity']['naming_schema'], 'source_sequence_v1')
            engine.batch(manifest, source, output, settings, resume=dest)

    def test_invalid_rules_and_collisions_fail_before_publishing(self):
        for folder, image in [('../{index}', '{scene:02}'), ('{unknown}', '{scene}'), ('{name}', '{scene.__class__}'), ('{name}', '{scene:10000}')]:
            with self.subTest(folder=folder, image=image), self.assertRaises(ValueError):
                engine.settings_checked(dict(width=0, height=0, ppi=72, quality=95, fit='auto', format='png', naming=dict(folder=folder, image=image, start=1)))
        with tempfile.TemporaryDirectory() as td:
            manifest, source, output, settings = make_batch(Path(td))
            settings['naming']['image'] = '{name}'
            with self.assertRaisesRegex(ValueError, '重名'):
                engine.batch(manifest, source, output, settings)
            self.assertEqual(list(output.iterdir()), [])

    def test_scene_order_is_saved_and_kept_after_reimport(self):
        from psd_tools import PSDImage
        from psd_tools.api.layers import Group, PixelLayer
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            psd = PSDImage.new('RGB', (4, 4))
            for name in ('1', '2', '3'):
                group = Group.new(parent=psd, name=name)
                PixelLayer.frompil(Image.new('RGB', psd.size, 'blue'), group)
            path = root / 'template.psd'
            psd.save(path)
            app = Service(root / 'data')
            template = catalog.inspect(path, app.root / 'thumbs')
            app.templates = [template]
            reordered = [template['scenes'][i] for i in (2, 0, 1)]
            app.configure(template['id'], reordered)
            self.assertEqual([s['name'] for s in Service(app.root).templates[0]['scenes']], ['3', '1', '2'])
            app.scan([path])
            for _ in range(200):
                if app.task['status'] not in ('running', 'paused', 'stopping'): break
                time.sleep(.01)
            self.assertEqual(app.task['status'], 'done', app.task['error'])
            self.assertEqual([s['name'] for s in app.templates[0]['scenes']], ['3', '1', '2'])
