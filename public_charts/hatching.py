"""Hatch lines that stay equally dark after the 160 dpi drawing is resampled to KMA's canvas.

The lines are 5 canvas pixels apart but 8.9 pixels apart in the drawing, so each one falls differently on the
pixel grid. A plain line then came out up to 17/255 lighter or darker in a cycle of nine lines, which the
256-colour palette turned into visible bands (12-29, user). A line with a triangular cross-section carries the
same ink and comes out the same wherever it falls.
"""
from contextlib import contextmanager

import numpy as np
from matplotlib import hatch
from matplotlib.path import Path

STRANDS = 12    # thin lines that make up one hatch line; its line width is divided by this
_BASE = 2/160   # width of the triangle's base: two pixels of the 160-pixel hatch tile
_share = (np.arange(STRANDS)+.5)/STRANDS
_OFFSETS = _BASE*np.where(_share < .5, np.sqrt(_share/2)-.5, .5-np.sqrt((1-_share)/2))


def _even(pattern, across):
    """``pattern`` (a matplotlib hatch class) with every line split into strands along axis ``across``."""
    class Even(pattern):
        def __init__(self, text, density):
            super().__init__(text, density)
            self.num_vertices *= STRANDS

        def set_vertices_and_codes(self, vertices, codes):
            places = ((np.arange(self.num_lines)+.5)/self.num_lines)[:, None]+_OFFSETS
            vertices[0::2, across] = vertices[1::2, across] = places.ravel()
            vertices[0::2, 1-across], vertices[1::2, 1-across] = 0, 1
            codes[0::2], codes[1::2] = Path.MOVETO, Path.LINETO
    return Even


_EVEN = {hatch.HorizontalHatch: _even(hatch.HorizontalHatch, 1), hatch.VerticalHatch: _even(hatch.VerticalHatch, 0)}


@contextmanager
def even_hatches():
    """Draw "---" and "|||" hatches with even lines inside this block. matplotlib keeps hatch paths in a cache."""
    kept = list(hatch._hatch_types)
    hatch._hatch_types[:] = [_EVEN.get(kind, kind) for kind in kept]
    Path.hatch.cache_clear()
    try:
        yield
    finally:
        hatch._hatch_types[:] = kept
        Path.hatch.cache_clear()
