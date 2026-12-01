"""Build normalized artwork UVs for Photoshop perspective-warp panel filters."""
from dataclasses import dataclass

import numpy as np

from quilt_warp import ALGORITHM_VERSION, _coverage_bbox, _homography, save_map


@dataclass
class Panel:
    target: np.ndarray
    to_unit: np.ndarray
    to_source: np.ndarray


def _points(vertices):
    points = np.asarray([[float(point[b'Hrzn']), float(point[b'Vrtc'])] for point in vertices])
    if not np.isfinite(points).all():
        raise ValueError('透视变形顶点坐标无效')
    return points


def parse_panels(parameters):
    source = parameters.get(b'vertices', [])
    target = parameters.get(b'warpedVertices', [])
    quads = parameters.get(b'quads', [])
    if len(source) < 4 or len(source) != len(target) or not 1 <= len(quads) <= 64:
        raise ValueError('透视变形网格数据不完整或面板数量超过 64')
    source, target = _points(source), _points(target)
    panels = []
    for quad in quads:
        indices = [float(index) for index in quad.get(b'indices', [])]
        if (len(indices) != 4 or len(set(indices)) != 4
                or any(not index.is_integer() or not 0 <= index < len(source) for index in indices)):
            raise ValueError('透视变形面板索引无效')
        indices = [int(index) for index in indices]
        corners = target[indices]
        try:
            inverse = np.linalg.inv(_homography(corners))
            to_source = _homography(source[indices]) @ inverse
        except (ValueError, np.linalg.LinAlgError) as exc:
            raise ValueError('透视变形面板必须是非退化凸四边形') from exc
        panels.append(Panel(corners, inverse, to_source))
    return panels


def _coordinates(matrix, x, y):
    denominator = matrix[2, 0] * x + matrix[2, 1] * y + matrix[2, 2]
    with np.errstate(divide='ignore', invalid='ignore'):
        return ((matrix[0, 0] * x + matrix[0, 1] * y + matrix[0, 2]) / denominator,
                (matrix[1, 0] * x + matrix[1, 1] * y + matrix[1, 2]) / denominator)


def build_map(panels, quad, canvas, native, path):
    """Project document panels back into the shared placed-artwork coordinate system."""
    width, height = canvas
    inverse_placed = np.linalg.inv(_homography(np.asarray(quad, dtype=np.float64)))
    transforms = []
    for panel in panels:
        left, top = np.floor(panel.target.min(axis=0))
        right, bottom = np.ceil(panel.target.max(axis=0))
        bounds = max(0, int(left)), max(0, int(top)), min(width, int(right)), min(height, int(bottom))
        if bounds[0] < bounds[2] and bounds[1] < bounds[3]:
            transforms.append((bounds, panel.to_unit, inverse_placed @ panel.to_source))
    u_map = np.zeros((height, width), np.uint16)
    v_map = np.zeros_like(u_map)
    coverage = np.zeros((height, width), np.uint8)
    # Four subpixel samples give shared edges a single owner. Strip processing
    # bounds the float work arrays independently of the full document height.
    for start in range(0, height, 128):
        end = min(start + 128, height)
        intersecting = [entry for entry in transforms if entry[0][1] < end and entry[0][3] > start]
        if not intersecting:
            continue
        u_sum = np.zeros((end - start, width), np.float32)
        v_sum = np.zeros_like(u_sum)
        count = np.zeros(u_sum.shape, np.uint8)
        for dx, dy in ((.25, .25), (.75, .25), (.25, .75), (.75, .75)):
            owned = np.zeros(count.shape, bool)
            for (left, top, right, bottom), to_unit, to_art in intersecting:
                top, bottom = max(top, start), min(bottom, end)
                region = np.s_[top-start:bottom-start, left:right]
                x = np.arange(left, right, dtype=np.float64)[None, :] + dx
                y = np.arange(top, bottom, dtype=np.float64)[:, None] + dy
                a, b = _coordinates(to_unit, x, y)
                u, v = _coordinates(to_art, x, y)
                valid = ((a >= 0) & (a <= 1) & (b >= 0) & (b <= 1)
                         & (u >= 0) & (u <= 1) & (v >= 0) & (v <= 1) & ~owned[region])
                u_sum[region][valid] += u[valid]
                v_sum[region][valid] += v[valid]
                count[region][valid] += 1
                owned[region] |= valid
        divisor = np.maximum(count, 1)
        u_map[start:end] = np.rint(u_sum / divisor * 65535).astype(np.uint16)
        v_map[start:end] = np.rint(v_sum / divisor * 65535).astype(np.uint16)
        coverage[start:end] = np.rint(count.astype(np.float32) * (255 / 4)).astype(np.uint8)
    bbox = _coverage_bbox(coverage)
    if bbox[2] == 0:
        raise ValueError('透视变形面板没有映射到画布内的产品图')
    mapping = {
        'u': u_map, 'v': v_map, 'coverage': coverage,
        'metadata': {'algorithm': ALGORITHM_VERSION, 'canvas': list(canvas), 'native': list(native),
                     'type': 'perspective_filter', 'project_controls_first': True, 'coverage_bbox': bbox},
    }
    save_map(path, mapping)
