"""Vectorized streamlines equivalent to matplotlib's streamplot(broken_streamlines=False).

matplotlib integrates one trajectory at a time in Python (about 7 s per Asia chart). With
broken_streamlines=False a trajectory's path never depends on other trajectories: the
density mask only decides whether a seed may start. So every seed is integrated at once
with the same adaptive Heun (RK12) scheme, step limits, boundary rules and length limits,
and seeds are then accepted in matplotlib's spiral order against the same mask.
"""
import numpy as np

MAX_ERROR = 0.003


def _seed_order(ny, nx):
    """matplotlib's _gen_starting_points: start at a corner and spiral inward."""
    xfirst, yfirst, xlast, ylast = 0, 1, nx - 1, ny - 1
    x = y = 0
    direction = "right"
    order = []
    for _ in range(nx * ny):
        order.append((x, y))
        if direction == "right":
            x += 1
            if x >= xlast:
                xlast -= 1
                direction = "up"
        elif direction == "up":
            y += 1
            if y >= ylast:
                ylast -= 1
                direction = "left"
        elif direction == "left":
            x -= 1
            if x <= xfirst:
                xfirst += 1
                direction = "down"
        else:
            y -= 1
            if y <= yfirst:
                yfirst += 1
                direction = "right"
    return order


def _interp(nodes, ny, nx, xi, yi):
    """Bilinear values at fractional grid points of the fields in nodes: (ny * nx, fields), so one
    row holds every field of a grid point. Points must lie inside the grid. Returns (points, fields)."""
    x = xi.astype(np.intp)
    y = yi.astype(np.intp)
    right = np.minimum(x + 1, nx - 1)
    row, above = y * nx, np.minimum(y + 1, ny - 1) * nx
    xt, yt = (xi - x)[:, None], (yi - y)[:, None]
    xs, ys = 1 - xt, 1 - yt
    a0 = nodes[row + x] * xs + nodes[row + right] * xt
    a1 = nodes[above + x] * xs + nodes[above + right] * xt
    return a0 * ys + a1 * yt


def _integrate(x0, y0, fields, maxds, maxlength, sign):
    """Integrate many trajectories, each in its own direction (sign: 1 or -1 per trajectory);
    return point lists, lengths and mask steps.

    fields stacks (speed, u, v) so each probe interpolates the three at once. Points are recorded
    per step as arrays and split into trajectories at the end; the result is identical to
    appending them one by one.
    """
    ny, nx = fields.shape[1:]
    nodes = np.ascontiguousarray(fields.reshape(len(fields), -1).T)
    count = len(x0)
    xi, yi = x0.astype(float).copy(), y0.astype(float).copy()
    ds = np.full(count, maxds)
    stotal = np.zeros(count)

    def inside(x, y):
        return (x >= 0) & (x <= nx - 1) & (y >= 0) & (y <= ny - 1)

    start_inside = inside(xi, yi)
    last_x, last_y = xi.copy(), yi.copy()
    # Records in time order: (trajectory, x, y, is_point, is_visited)
    records = [(np.flatnonzero(start_inside), xi[start_inside], yi[start_inside], True, False)]
    active = np.flatnonzero(start_inside)

    def velocity(x, y, direction):
        s, gu, gv = _interp(nodes, ny, nx, x, y).T
        valid = np.isfinite(s) & (s != 0)
        dt = 1.0 / s
        return direction * gu * dt, direction * gv * dt, valid

    while len(active):
        x, y, step, direction = xi[active], yi[active], ds[active], sign[active]
        k1x, k1y, ok1 = velocity(x, y, direction)
        tx, ty = x + step * k1x, y + step * k1y
        probe = ok1 & inside(tx, ty)
        out = ok1 & ~probe
        safe_x, safe_y = np.where(probe, tx, x), np.where(probe, ty, y)
        k2x, k2y, ok2 = velocity(safe_x, safe_y, direction)
        if out.any():
            # matplotlib: an off-grid probe ends with an Euler step to the boundary.
            index = active[out]
            px, py = last_x[index], last_y[index]
            cx, cy, okc = velocity(px, py, sign[index])
            index, px, py, cx, cy = index[okc], px[okc], py[okc], cx[okc], cy[okc]
            dsx = np.where(cx == 0, np.inf, np.where(cx < 0, px / -cx, (nx - 1 - px) / cx))
            dsy = np.where(cy == 0, np.inf, np.where(cy < 0, py / -cy, (ny - 1 - py) / cy))
            boundary = np.minimum(dsx, dsy)
            records.append((index, px + cx * boundary, py + cy * boundary, True, False))
            stotal[index] += boundary
        stop = ~ok1 | out | ~ok2
        dx1, dy1 = step * k1x, step * k1y
        dx2, dy2 = step * .5 * (k1x + k2x), step * .5 * (k1y + k2y)
        error = np.hypot((dx2 - dx1) / (nx - 1), (dy2 - dy1) / (ny - 1))
        accept = ~stop & (error < MAX_ERROR)
        nx_, ny_ = x + dx2, y + dy2
        landed = accept & inside(nx_, ny_)
        stop |= accept & ~landed  # matplotlib: an accepted step leaving the grid ends the line
        over = landed & (stotal[active] + step > maxlength)
        kept = landed & ~over
        if landed.any():
            records.append((active[over], nx_[over], ny_[over], False, True))
            records.append((active[kept], nx_[kept], ny_[kept], True, True))
            last_x[active[kept]], last_y[active[kept]] = nx_[kept], ny_[kept]
        stotal[active[kept]] += step[kept]
        xi[active[landed]], yi[active[landed]] = nx_[landed], ny_[landed]
        stop |= over
        resized = np.where(error == 0, maxds, np.minimum(maxds, .85 * step * np.sqrt(MAX_ERROR / error)))
        ds[active] = np.where(np.isfinite(resized), resized, maxds)
        active = active[~stop]
    owner = np.concatenate([r[0] for r in records])
    px = np.concatenate([r[1] for r in records])
    py = np.concatenate([r[2] for r in records])
    is_point = np.concatenate([np.full(len(r[0]), r[3]) for r in records])
    is_visit = np.concatenate([np.full(len(r[0]), r[4]) for r in records])
    order = np.argsort(owner, kind="stable")
    owner, px, py, is_point, is_visit = owner[order], px[order], py[order], is_point[order], is_visit[order]
    bounds = np.searchsorted(owner, np.arange(count + 1))
    points, visited = [], []
    for number in range(count):
        part = slice(bounds[number], bounds[number + 1])
        xs, ys, p, v = px[part], py[part], is_point[part], is_visit[part]
        points.append(np.column_stack((xs[p], ys[p])))
        visited.append(np.column_stack((xs[v], ys[v])))
    return points, stotal, visited


# Seeds go in this many batches; a seed whose mask cell an earlier accepted line already covers is
# skipped before integration (about 89% of seeds end up unused on the Asia map). More batches skip
# more seeds but repeat the step loop; two was fastest on GFS, ICON and AIFS charts.
SEED_BATCHES = 2


LOOP_STRIDE = 4   # every 4th point of a path is enough to see it turn


def _loop_start(path):
    """Index in ``path`` (points from its seed outward) where it first goes all the way round a centre, or None.

    A loop is a full turn of the line's direction that also comes back near where it began; a line that only
    bends a full turn on its way across the map is not one."""
    points = path[::LOOP_STRIDE]
    if len(points) < 8:
        return None
    steps = np.diff(points, axis=0)
    keep = np.hypot(steps[:, 0], steps[:, 1]) > 1e-9
    where = np.flatnonzero(keep)
    if len(where) < 7:
        return None
    turned = np.unwrap(np.arctan2(steps[keep, 1], steps[keep, 0]))
    if np.ptp(turned) < 2 * np.pi:
        return None
    for end in range(1, len(turned)):
        starts = np.flatnonzero(np.abs(turned[end] - turned[:end]) >= 2 * np.pi)
        if len(starts):
            first, last = where[starts[-1]], where[end]
            loop = points[first:last + 1]
            if np.hypot(*(loop[-1] - loop[0])) < .5 * np.hypot(*np.ptp(loop, axis=0)):
                return int(first) * LOOP_STRIDE
    return None


def _trim_loops(path, taken, cells):
    """``path`` until its loops run into a line already drawn, or into their own earlier turns."""
    start = _loop_start(path)
    if start is None:
        return path
    index = np.rint(path[:, ::-1] * cells).astype(int)
    moved = np.concatenate(([True], np.any(np.diff(index, axis=0) != 0, axis=1)))
    own = set(map(tuple, index[:start][moved[:start]]))
    for number in range(start, len(path)):
        if not moved[number]:
            continue
        cell = tuple(index[number])
        if taken[cell] or cell in own:
            return path[:number]
        own.add(cell)
    return path


def _length(path, shape):
    """Length of a grid path in axes units, as matplotlib measures minlength."""
    if len(path) < 2:
        return 0.
    steps = np.diff(path, axis=0) / (shape[1] - 1, shape[0] - 1)
    return float(np.hypot(steps[:, 0], steps[:, 1]).sum())


def streamlines(x, y, u, v, *, density=1.0, minlength=.1, maxlength=4.0, step_scale=1.0, loop_gap=None):
    """Return trajectories as (n, 2) arrays in data coordinates, in matplotlib's seed order.

    step_scale < 1 shortens matplotlib's longest integration step, so curves get more vertices
    and are drawn as smooth arcs instead of visible polygon corners; 1 reproduces matplotlib.

    Seeds go in batches in matplotlib's spiral order. Acceptance depends only on lines accepted
    earlier in that order, so skipping seeds already covered before integrating them gives the
    same lines as integrating every seed.

    ``loop_gap`` (a fraction of the mask cell): once a line circles a centre it ends where it comes this
    close to a line already drawn or to its own earlier turns. Otherwise every line drawn into a low or a
    high keeps circling and they fill it with solid colour. Lines that do not circle are never cut, so
    those gathering along a convergence zone stay.
    """
    x, y = np.asarray(x, float), np.asarray(y, float)
    if x.ndim == 2:  # meshgrid input, as matplotlib's Grid accepts
        x, y = x[0], y[:, 0]
    u, v = np.asarray(u, float), np.asarray(v, float)
    ny, nx = u.shape
    dx, dy = x[1] - x[0], y[1] - y[0]
    mask_ny, mask_nx = (30 * np.broadcast_to(density, 2)).astype(int)[::-1]
    gu, gv = u / dx, v / dy
    speed = np.hypot(gu / (nx - 1), gv / (ny - 1))
    fields = np.stack((speed, gu, gv))
    maxds = min(1. / mask_nx, 1. / mask_ny, .1) * step_scale
    half = maxlength / 2.
    order = _seed_order(mask_ny, mask_nx)
    # Same floating-point path as matplotlib's DomainMap, including its edge seeds that land a
    # hair outside the grid and are therefore rejected.
    to_mask_x, to_mask_y = (mask_nx - 1) / (nx - 1), (mask_ny - 1) / (ny - 1)
    to_grid_x, to_grid_y = 1. / to_mask_x, 1. / to_mask_y
    seeds = np.array([(xm * to_grid_x, ym * to_grid_y) for xm, ym in order])
    occupied = np.zeros((mask_ny, mask_nx), bool)
    result = []
    if loop_gap:
        cells = np.array([(mask_ny - 1) / (ny - 1), (mask_nx - 1) / (nx - 1)]) / loop_gap
        taken = np.zeros(tuple(np.ceil(np.array([ny - 1, nx - 1]) * cells).astype(int) + 1), bool)
    size = -(-len(order) // SEED_BATCHES)
    for start in range(0, len(order), size):
        batch = [index for index in range(start, min(start + size, len(order)))
                 if not occupied[order[index][1], order[index][0]]]
        if not batch:
            continue
        # Both directions in one step loop: a trajectory never depends on the others, and half as
        # many numpy calls carry the same steps.
        count = len(batch)
        with np.errstate(divide="ignore", invalid="ignore"):
            both = _integrate(np.tile(seeds[batch, 0], 2), np.tile(seeds[batch, 1], 2), fields, maxds, half,
                              np.repeat((-1., 1.), count))
        backward, forward = (tuple(part[:count] for part in both), tuple(part[count:] for part in both))
        for local, index in enumerate(batch):
            xm, ym = order[index]
            if occupied[ym, xm]:
                continue
            if backward[1][local] + forward[1][local] <= minlength:
                continue
            back, ahead = backward[0][local], forward[0][local]
            steps = np.concatenate((backward[2][local], forward[2][local]))
            if loop_gap:
                trimmed = [_trim_loops(part, taken, cells) for part in (back, ahead)]
                if len(trimmed[0]) < len(back) or len(trimmed[1]) < len(ahead):
                    if sum(_length(part, (ny, nx)) for part in trimmed) <= minlength:
                        continue
                    back, ahead = trimmed
                    steps = np.concatenate((back, ahead))
                for part in (back, ahead):
                    taken[tuple(np.rint(part[:, ::-1] * cells).astype(int).T)] = True
            occupied[ym, xm] = True
            if len(steps):
                # np.rint rounds halves to even, like Python's round in matplotlib's DomainMap.
                occupied[np.rint(steps[:, 1] * to_mask_y).astype(int), np.rint(steps[:, 0] * to_mask_x).astype(int)] = True
            path = np.concatenate((back[::-1], ahead[1:]))
            result.append(np.column_stack((x[0] + path[:, 0] * dx, y[0] + path[:, 1] * dy)))
    return result
