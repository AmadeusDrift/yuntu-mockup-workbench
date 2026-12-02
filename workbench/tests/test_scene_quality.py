import hashlib
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw
from psd_tools import PSDImage
from psd_tools.api.layers import Group, PixelLayer

import catalog
import compatibility
import engine
from cache import DiskCache, cache_key
from service import Service


class SceneQualityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.options = dict(width=0, height=0, ppi=72, quality=95, fit='contain', format='png')

    def test_real_psd_groups_use_visible_shape_in_preview_and_export(self):
        psd = PSDImage.new('RGBA', (64, 64))
        for name, color in [('横尺寸', 'red'), ('竖尺寸', 'blue')]:
            group = Group.new(psd, name)
            PixelLayer.frompil(Image.new('RGBA', (5, 5), color), group, '标注')
            group.visible = name == '横尺寸'
        path = self.root / 'dimensions.psd'
        psd.save(path,encoding='utf-8')
        original = path.read_bytes()
        document = PSDImage.open(path,encoding='utf-8')
        compiler = engine.Compiler(self.root, 'PRODUCT')
        compiler.target_layer_ids = {1}  # Dynamic slot is supplied below.
        ops = compiler.compile_layers(document, document.size, '尺寸图')
        slot = dict(kind='slot', native_size=[64,64], quad=[[0,0],[64,0],[64,64],[0,64]])
        ops = catalog.freeze_static_prefixes(compiler, ops + [slot], document.size)
        self.assertEqual([op.get('dimension_axis') for op in ops[:2]], ['horizontal','vertical'])
        scene = dict(name='尺寸图', quality_key='q', width=64, height=64, ops=ops)
        manifest = self.root / 'template.json'
        engine.write_json(manifest, dict(version=4,workbench=True,scenes=[scene]))
        r = engine.Renderer(manifest)
        for box, expected in [((6,26,56,38),'red'),((29,4,34,57),'blue'),((20,20,40,40),'red')]:
            art = Image.new('RGBA', (64,64))
            ImageDraw.Draw(art).rectangle(box,fill='white')
            art.putpixel((63,63),(255,255,255,1))
            target = self.root / '印花.png'
            art.save(target)
            full = dict(r.render(target, self.options))['尺寸图']
            self.assertEqual(full.getpixel((2,2)),Image.new('RGBA',(1,1),expected).getpixel((0,0)))
            small = dict(r.scaled_preview(32).render(target,self.options))['尺寸图']
            sample = small.getpixel((1,1))
            self.assertEqual(sample[0]>sample[2], expected=='red')
        compiler.target_layer_ids = set()
        self.assertFalse(any(op.get('dimension_axis') for op in compiler.compile_layers(document,document.size,'固定页')))
        self.assertEqual(path.read_bytes(),original)

    def test_scene_settings_follow_original_source_through_workers_reorder_and_resume(self):
        source = self.root/'in';source.mkdir()
        slot = dict(kind='slot',native_size=[40,40],quad=[[0,0],[40,0],[40,40],[0,40]])
        scenes = [dict(name=name,quality_key='template/version/'+name,width=40,height=40,ops=[slot]) for name in ('B','A')]
        manifest = self.root/'template.json'
        engine.write_json(manifest,dict(version=4,workbench=True,scenes=scenes))
        for name in ('one','two'):
            Image.new('RGBA',(40,40),'red').save(source/(name+'.png'))
        settings = engine.settings_checked(dict(self.options, artwork_placements={str(source/'one.png'):{'scale':80}},
            artwork_scene_placements={str(source/'one.png'):{'template/version/B':{'scale':50,'offset_x':10},
                                                               'other/version/B':{'scale':20}}}))
        renderer=engine.Renderer(manifest)
        expected=dict(renderer.render(source/'one.png',settings))
        self.assertNotEqual(expected['A'].tobytes(),expected['B'].tobytes())
        other=dict(renderer.render(source/'two.png',settings))
        self.assertEqual(other['A'].tobytes(),other['B'].tobytes())
        dest,state=engine.batch(manifest,source,self.root/'out',settings,workers=2)
        for name, images in [('one',expected),('two',other)]:
            for index, image in enumerate(images.values(),1):
                with Image.open(dest/name/f'{name}_{index:02}.png') as exported:
                    self.assertEqual(exported.tobytes(),image.tobytes())
        _,resumed=engine.batch(manifest,source,self.root/'out',settings,resume=dest)
        self.assertEqual(resumed['records'],state['records'])

    def test_cached_old_batch_uses_original_manifest_even_with_new_compile_available(self):
        from types import SimpleNamespace
        template=dict(id='a',digest='content',scenes=[])
        cache=DiskCache(self.root)
        def lookup(candidate):
            return cache.root/cache_key(candidate)/'template.json'
        old=lookup(dict(template,_legacy_compiler=True));old.parent.mkdir()
        new=lookup(template);new.parent.mkdir()
        old.write_bytes(b'old manifest');new.write_bytes(b'new manifest')
        service=SimpleNamespace(cache=cache,manifest=lookup)
        digest=hashlib.sha256(old.read_bytes()).hexdigest()
        self.assertEqual(Service.batch_manifest(service,template,digest),old)
        with self.assertRaisesRegex(ValueError,'原批次'):
            Service.batch_manifest(service,template,'x'*64)
        previous=dict(version=3,key=compatibility.key(template),status='blocked')
        self.assertIsNone(compatibility.current(dict(template,compatibility=previous)))

    def test_pinned_legacy_resume_can_rebuild_after_current_audit_rejects_layer(self):
        from types import SimpleNamespace
        template = dict(id='old', digest='same-psd', scenes=[])
        template['compatibility'] = compatibility.report(template, [{'message':'复杂滤镜'}])
        cache = DiskCache(self.root / 'cache')
        original = b'original frozen compositor output'
        digest = hashlib.sha256(original).hexdigest()

        def build(candidate):
            compatibility.require(candidate)
            self.assertTrue(candidate.get('_legacy_compiler'))
            manifest = cache.root / cache_key(candidate) / 'template.json'
            manifest.parent.mkdir(exist_ok=True)
            manifest.write_bytes(original)
            return manifest

        service = SimpleNamespace(cache=cache, manifest=build)
        with self.assertRaisesRegex(ValueError, '复杂滤镜'):
            Service.batch_manifest(service, template, None)
        self.assertEqual(Service.batch_manifest(service, template, digest).read_bytes(), original)
        self.assertEqual(template['compatibility']['status'], 'blocked')

    def test_archive_restore_and_reject_active_entries(self):
        cache=DiskCache(self.root)
        template=dict(id='a',digest='xyz',scenes=[],name='模板')
        def build(folder): (folder/'template.json').write_bytes(b'original')
        manifest=cache.ensure(template,build)
        key=manifest.parent.name
        with cache.use(manifest),self.assertRaisesRegex(ValueError,'使用中'):
            cache.change_archive('archive',key)
        archive=cache.change_archive('archive',key)
        self.assertEqual(archive[0]['name'],'模板')
        self.assertFalse(manifest.exists())
        with self.assertRaises(ValueError):cache.change_archive('restore','../bad')
        cache.change_archive('restore',key)
        self.assertEqual(manifest.read_bytes(),b'original')
        self.assertEqual(cache.archived(),[])
        cache.change_archive('archive',key)
        cache.change_archive('purge',key)
        self.assertEqual(cache.archived(),[])
