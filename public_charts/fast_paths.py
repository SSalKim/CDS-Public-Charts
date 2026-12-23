"""Faster equivalents of matplotlib and scipy helpers a chart calls thousands of times.

Everything here returns exactly what the replaced call returns, so charts stay byte-identical; see
tests/test_public_charts_fast_paths.py, which compares each one with the original.
"""
import numpy as np
from matplotlib.path import Path
from matplotlib.transforms import Bbox
from scipy.ndimage import gaussian_filter, gaussian_filter1d


def smooth(value, sigma, *, mode="reflect", output=None):
    """scipy.ndimage.gaussian_filter for a 2-D field, filtering columns on a transposed copy.

    scipy walks each column of a row-major array one cache line per value. On the 721 x 1601 Asia
    grids (ICON, CMC, UKMO) that made smoothing the largest single cost of a lead. Filtering the
    contiguous rows of the transposed array runs the same arithmetic on the same numbers.
    """
    value = np.asarray(value)
    if value.ndim != 2 or np.iscomplexobj(value):
        return gaussian_filter(value, sigma, mode=mode, output=output)
    row_sigma, column_sigma = np.broadcast_to(sigma, 2)
    dtype = value.dtype if output is None else np.dtype(output)
    result = value
    if row_sigma > 1e-15:
        result = np.ascontiguousarray(gaussian_filter1d(np.ascontiguousarray(result.T), row_sigma, axis=1,
                                                        mode=mode, output=dtype).T)
    if column_sigma > 1e-15:
        result = gaussian_filter1d(result, column_sigma, axis=1, mode=mode, output=dtype)
    return result.astype(dtype) if result is value else result


def path_extents(path):
    """Path.get_extents() of a glyph outline, evaluating only curves that can reach past its end points.

    A Bezier curve stays inside the hull of its control points, so a curve whose inner control points
    lie strictly inside the box of all end points cannot move that box.
    """
    codes = path.codes
    if codes is None or not np.isin(codes, (Path.CURVE3, Path.CURVE4)).any():
        return path.get_extents()
    segments, ends = [], []
    for curve, _ in path.iter_bezier():
        points = curve.control_points
        ends.append(points[0])
        ends.append(points[-1])
        if len(points) > 2:
            segments.append(curve)
    ends = np.array(ends)
    low, high = ends.min(axis=0), ends.max(axis=0)
    margin = 1e-6 * (1 + np.abs(ends).max())
    reach = []
    for curve in segments:
        inner = curve.control_points[1:-1]
        if (inner <= low + margin).any() or (inner >= high - margin).any():
            _, zeros = curve.axis_aligned_extrema()
            reach.append(curve([0, *zeros, 1]))
    points = np.concatenate([ends, *reach])
    return Bbox([points.min(axis=0), points.max(axis=0)])


class NearestContour:
    """ContourSet._find_nearest_contour(point, indices) for many points of one contour set.

    matplotlib transforms every contour line and searches it separately for every label. Here the line
    pieces of all levels are searched as one screen-space array, in matplotlib's order so that ties
    resolve alike; placing a label replaces its level's path, and only that level is read again.
    """

    def __init__(self, contours, indices):
        self.contours, self.indices = contours, list(indices)
        self.paths, self.parts, self.joined = {}, {}, None

    def _level(self, index):
        starts, deltas, vertices = [], [], []
        first = 0
        for part in self.contours._paths[index]._iter_connected_components():
            count = len(part.vertices)
            if not count:
                continue
            screen = self.contours.get_transform().transform(part.vertices)
            if count == 1:
                starts.append(screen)
                deltas.append(np.zeros((1, 2)))
                vertices.append(np.array([first]))
            else:
                starts.append(screen[:-1])
                deltas.append(screen[1:] - screen[:-1])
                vertices.append(np.arange(first + 1, first + count))
            first += count
        if not starts:
            return None
        delta = np.concatenate(deltas)
        norm = (delta ** 2).sum(axis=1)
        norm[norm == 0] = 1
        return np.concatenate(starts), delta, norm, np.concatenate(vertices), np.full(len(delta), index)

    def find(self, point):
        for index in self.indices:
            path = self.contours._paths[index]
            if self.paths.get(index) is not path:
                self.paths[index], self.parts[index], self.joined = path, self._level(index), None
        if self.joined is None:
            parts = [part for part in map(self.parts.get, self.indices) if part is not None]
            self.joined = [np.concatenate(column) for column in zip(*parts)]
        if not self.joined:
            return None, None, None
        start, delta, norm, vertices, levels = self.joined
        along = np.clip(((point - start) * delta).sum(axis=1) / norm, 0, 1)[:, None]
        nearest = start + along * delta
        at = np.argmin(((nearest - point) ** 2).sum(axis=1))
        return int(levels[at]), int(vertices[at]), nearest[at]


def _pillow_hash_length(count):
    """Buckets of Pillow's QuantHash table once it holds count colours (it grows as they arrive)."""
    length = 11
    while length * 3 < count:
        length = length * 2 + 1
        while length & 15 not in (1, 3, 7, 9, 11, 13):  # its "prime" test only looks at the last hex digit
            length += 1
    return length


def spread_colours(colours, weights, size):
    """The palette of Image.quantize(size, method=MAXCOVERAGE) for an image holding each distinct colour
    (uint8 RGB rows, the first one being the image's first pixel) weights times: (size, 3).

    Pillow's quantize2 starts from the colour farthest from the mean and keeps adding the colour farthest
    from all chosen ones, taking the first one of a tie in its hash table's order. It walks the hash
    table once per palette entry and then maps every pixel, which the caller does not use: ~0.15 s a chart.
    """
    colours = np.asarray(colours, dtype=np.int64)
    weights = np.asarray(weights, dtype=np.int64)
    red, green, blue = colours.T
    mask = 0xffffffff
    hashed = (red * 463) ^ ((green << 8) * 10069 & mask) ^ ((blue << 16) * 64997 & mask)
    order = np.lexsort((blue, green, red, hashed % _pillow_hash_length(len(colours))))
    ordered = colours[order]
    # Squared distances stay under 2 ** 18, so float32 products are exact.
    points = ordered.astype(np.float32)
    norms = (ordered ** 2).sum(1).astype(np.float32)

    def distances(colour, out):
        np.dot(points, -2 * colour.astype(np.float32), out=out)
        out += norms
        out += np.float32((colour ** 2).sum())
        return out

    mean = (.5 + (colours * weights[:, None]).sum(0) / weights.sum()).astype(np.int64)
    palette = np.empty((size, 3), dtype=np.int64)
    distance, latest = np.empty_like(norms), np.empty_like(norms)
    distances(mean, distance)
    for index in range(size):
        if index == 1:
            distances(palette[0], distance)
        elif index:
            np.minimum(distance, distances(palette[index - 1], latest), out=distance)
        farthest = int(np.argmax(distance))
        palette[index] = ordered[farthest] if distance[farthest] > 0 else colours[0]
    return palette
