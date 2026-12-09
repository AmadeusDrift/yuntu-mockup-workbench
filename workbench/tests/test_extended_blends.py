"""Independent source-over checks for newly supported Photoshop blend modes."""
import unittest
from PIL import Image
from blend_modes import composite_rgba
from psd_tools.constants import BlendMode
import test_effects as fixtures


def blend(b, s, mode):
    if mode == 'lighten': return max(b, s)
    if mode == 'overlay': return 2*b*s if b <= .5 else 1-2*(1-b)*(1-s)
    if mode == 'hard_light': return 2*b*s if s <= .5 else 1-2*(1-b)*(1-s)
    if mode == 'difference': return abs(b-s)
    if mode == 'exclusion': return b+s-2*b*s
    if mode == 'linear_dodge': return min(1, b+s)
    if mode == 'linear_burn': return max(0, b+s-1)
    if mode == 'color_dodge': return 0 if b == 0 else 1 if s == 1 else min(1, b/(1-s))
    if mode == 'color_burn': return 1 if b == 1 else 0 if s == 0 else 1-min(1, (1-b)/s)
    if mode == 'linear_light': return min(1, max(0, b + 2*s - 1))
    if mode == 'vivid_light':
        if s == 0: return 0
        if s == 1: return 1
        return 1 - min(1, (1 - b) / (2 * s)) if s <= .5 else min(1, b / (2 * (1 - s)))
    if mode == 'pin_light': return min(b, 2*s) if s <= .5 else max(b, 2*s - 1)
    if mode == 'hard_mix':
        bi, si = round(b * 255), round(s * 255)
        return 1 if (bi + si > 255 or (bi + si == 255 and bi > 127)) else 0
    if mode == 'subtract': return max(0, b - s)
    if mode == 'divide': return 0 if b == 0 else 1 if s == 0 else min(1, b / s)
    raise AssertionError(mode)


SEPARABLE_MODES = ['lighten','overlay','hard_light','difference','exclusion',
                   'linear_dodge','linear_burn','color_dodge','color_burn',
                   'linear_light','vivid_light','pin_light','hard_mix','subtract','divide']
NON_SEPARABLE_MODES = ['darker_color','lighter_color','hue','saturation','color','luminosity']
MODES = SEPARABLE_MODES + NON_SEPARABLE_MODES


class ExtendedBlendTests(unittest.TestCase):
    def test_color_and_transparency_against_scalar_reference(self):
        pairs = [((0,128,255,255),(255,128,0,255)),
                 ((0,127,255,255),(0,128,255,255)),
                 ((43,180,92,133),(180,53,217,197)),
                 ((92,83,200,0),(31,199,100,72))]
        for mode in SEPARABLE_MODES:
            for back, src in pairs:
                with self.subTest(mode=mode, back=back, src=src):
                    b, s = Image.new('RGBA',(3,4),back),Image.new('RGBA',(3,4),src)
                    out = composite_rgba(b,s,mode,chunk_rows=1)
                    ab, a = back[3]/255,src[3]/255
                    alpha = a+ab*(1-a)
                    rgb = [round(255*((1-a)*ab*(cb/255)+(1-ab)*a*(cs/255)+a*ab*blend(cb/255,cs/255,mode))/alpha)
                           for cb,cs in zip(back[:3],src[:3])]
                    self.assertEqual(out.getpixel((1,3)),tuple(rgb+[round(alpha*255)]))
                    self.assertEqual(b.getpixel((0,0)),back)
                    self.assertEqual(s.getpixel((0,0)),src)

    def test_hard_mix_vivid_light_and_divide_boundaries(self):
        # Exact complementary tie b + s == 255 in hard_mix: 1 only where b > 127.
        hm = composite_rgba(Image.new('RGBA', (2, 2), (127, 128, 100, 255)),
                            Image.new('RGBA', (2, 2), (128, 127, 155, 255)), 'hard_mix')
        self.assertEqual(hm.getpixel((0, 0)), (0, 255, 0, 255))
        # Vivid light source extremes win: cs=0 -> 0 even on white, cs=1 -> 255 even on black.
        vl = composite_rgba(Image.new('RGBA', (2, 2), (255, 0, 100, 255)),
                            Image.new('RGBA', (2, 2), (0, 255, 155, 255)), 'vivid_light')
        self.assertEqual(vl.getpixel((0, 0)), (0, 255, 128, 255))
        # Divide: 0/0 -> 0, positive/0 -> 255.
        dv = composite_rgba(Image.new('RGBA', (2, 2), (0, 10, 100, 255)),
                            Image.new('RGBA', (2, 2), (0, 0, 200, 255)), 'divide')
        self.assertEqual(dv.getpixel((0, 0)), (0, 255, 128, 255))

    def test_non_separable_modes_match_psd_tools_reference(self):
        import numpy as np
        from psd_tools.composite import blend as ref_blend
        pairs = [((220, 40, 90, 255), (30, 190, 240, 255)),
                 ((128, 128, 128, 255), (200, 200, 60, 255)),
                 ((200, 60, 60, 255), (120, 120, 120, 255)),
                 ((43, 180, 92, 133), (180, 53, 217, 197)),
                 ((255, 255, 0, 200), (0, 255, 255, 160)),
                 ((92, 83, 200, 0), (31, 199, 100, 72))]
        for mode in NON_SEPARABLE_MODES:
            ref_fn = getattr(ref_blend, mode)
            for back, src in pairs:
                with self.subTest(mode=mode, back=back, src=src):
                    b_im, s_im = Image.new('RGBA', (2, 3), back), Image.new('RGBA', (2, 3), src)
                    out = composite_rgba(b_im, s_im, mode, chunk_rows=1)
                    cb = np.array([[[c / 255.0 for c in back[:3]]]], dtype=np.float32)
                    cs = np.array([[[c / 255.0 for c in src[:3]]]], dtype=np.float32)
                    ab, a = back[3] / 255.0, src[3] / 255.0
                    alpha = a + ab * (1.0 - a)
                    blended = ref_fn(cb, cs)[0, 0]
                    premult = cb[0, 0] * ab * (1.0 - a) + cs[0, 0] * a * (1.0 - ab) + blended * a * ab
                    expected_rgb = [round(255.0 * float(v) / alpha) for v in premult]
                    actual = out.getpixel((1, 2))
                    for ch in range(3):
                        self.assertAlmostEqual(actual[ch], expected_rgb[ch], delta=1)
                    self.assertEqual(actual[3], round(alpha * 255))

    def test_transparent_source_and_empty_backdrop(self):
        for mode in MODES:
            back=Image.new('RGBA',(2,2),(13,81,123,177))
            empty=Image.new('RGBA',(2,2),(230,20,77,0))
            self.assertEqual(composite_rgba(back,empty,mode).tobytes(),back.tobytes())
            self.assertEqual(composite_rgba(empty,back,mode).tobytes(),Image.alpha_composite(empty,back).tobytes())


class ExtendedCompilerTests(unittest.TestCase):
    setUp = fixtures.EffectsTests.setUp
    tearDown = fixtures.EffectsTests.tearDown
    def test_extended_modes_are_not_flattened_as_normal(self):
        import engine
        for mode in MODES:
            with self.subTest(mode=mode):
                compiler=engine.Compiler(self.folder,'PRODUCT')
                ops=compiler.compile_layers([fixtures.Layer('base'),fixtures.Layer('effect',mode=getattr(BlendMode,mode.upper()))],(4,4),'scene')
                self.assertEqual(ops[-1]['blend'],mode)
