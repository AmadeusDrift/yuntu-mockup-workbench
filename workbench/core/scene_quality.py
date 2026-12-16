"""Shared PSD conventions for output that depends on the replacement artwork."""

DIMENSION_AXES = {'横尺寸': 'horizontal', '竖尺寸': 'vertical'}


def dimension_groups(layers):
    named = [layer for layer in layers if layer.is_group() and layer.name.strip() in DIMENSION_AXES]
    if {layer.name.strip() for layer in named} != DIMENSION_AXES.keys():
        return {}
    if len(named) != 2:
        raise ValueError('同一级只可有一组横尺寸和一组竖尺寸，请核对重名的标注组')
    return {id(layer): DIMENSION_AXES[layer.name.strip()] for layer in named}


def artwork_axis(artwork):
    image = artwork['center'] if isinstance(artwork, dict) else artwork
    alpha = image.getchannel('A') if 'A' in image.getbands() else None
    bounds = alpha.point(lambda value: 255 if value >= 16 else 0).getbbox() if alpha is not None else (0, 0, *image.size)
    if not bounds:
        raise ValueError('印花没有可见轮廓，无法选择横竖尺寸标注')
    return 'vertical' if bounds[3] - bounds[1] > bounds[2] - bounds[0] else 'horizontal'


def label_content(ops):
    return all(op['kind'] in ('group', 'static') and op.get('blend', 'normal') == 'normal'
               and not op.get('blend_if') and label_content(op.get('ops', ())) for op in ops)


def depends_on_artwork(op):
    return (op['kind'] in ('slot', 'hanging_chain', 'bottom_hook') or bool(op.get('dimension_axis'))
            or any(depends_on_artwork(child) for child in op.get('ops', ()))
            or bool(op.get('base_op') and depends_on_artwork(op['base_op'])))
