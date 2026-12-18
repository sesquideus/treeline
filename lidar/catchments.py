"""
Prominence, key cols and TreeLine's parents from a grid too large to hold, by catchments: a
proof of concept for 1 m lidar (Poland's NMT is 1.25 TB).

    uv run --group lidar python lidar/catchments.py window --center LAT,LON --size 10000 --tile 2500
    cd lidar && uv run --project .. --group lidar python catchments.py dmr5 [--bbox S,N,W,E] --out P10.json
    CATCHMENTS=P10.json OUT=DIR uv run python manage.py shell < lidar/catchments_db.py

`window` checks the engine on a square of DMR 5.0 against the flood in one piece; `dmr5` runs it
over all of Slovakia (about 47 minutes on 10 workers, the disk the limit) or a box of it, spikes
filtered; `catchments_db.py` turns the result into changesets against the database.

The idea. Every cell climbs to its highest neighbour (in the strict order: by height, a tie by
the smaller position), and the cells that climb to the same top are its catchment: the finest
tessellation of the ground into peaks. Every cell climbs to its top without ever going below
itself, so the highest route between two tops over the grid is exactly as high as the highest
route over the graph of catchments, where two neighbouring catchments meet at their pass (the
lower cell of the highest pair of neighbouring cells, one on each side). So the flood can run on
the graph: one linear pass over a tile builds it, and the tile is not needed again.

Tiles. A cell on a tile's edge does not know its neighbours across, so it is made a top of its
own (a node), and a pass on the edge settles nothing. Within a tile the graph is flooded from
the highest pass down. A top whose surroundings close at its key col without touching the edge
is settled for good: its key col, prominence, and the catchment across the col it climbs to
(which is what the parent walk follows). Below P10 it is merged into that catchment and
forgotten, its catchment with it. What touches the edge goes up, 2×2, with the tile's outer two
rows of cells; at a seam the edge cells see their neighbours at last, and an edge cell that
only looked like a top climbs on across it.

The parent. Partition the ground into peaks more prominent than the summit; its parent is the
peak whose part holds the catchment across its key col — the walk of `tiled.walk_parents`, from
the summit across its key col and on across each lesser top's, to the first more prominent one.
A top of equal prominence is walked past, and noted.

Everything is checked against `tiled.flood_core` in one piece: lidar/test_catchments.py.
"""
import argparse
import json
import math
import os
import resource
import sys
import time

import numpy as np
from numba import njit, types
from numba.typed import Dict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from data import path  # noqa: E402
from tiled import JOIN, NO_DATA, SEA, _above, _find  # noqa: E402

THRESHOLD = 10.0


# ------------------------------------------------------------------ the data

SPIKE = 2.0         # m above the second-highest neighbour: not ground


@njit(cache=True)
def despike(z, spike=SPIKE):
    """
    DMR 5.0 has spikes: single cells (or pairs) 5-20 m above the ground around them, many in
    straight lines along its own grid (in Vihorlat, 75 of 813 tops of P10 were such). No ground
    at 1 m stands metres above all but one of its neighbours, so such a cell is lowered to its
    second-highest neighbour; a pair, each the other's highest, goes down together. Slopes,
    ridges and real tops always have two neighbours near their own height and are untouched.
    Edge cells are left as they are: read the window a cell wider. Returns a copy and the count.
    """
    h, w = z.shape
    out = z.copy()
    n = 0
    for y in range(1, h - 1):
        for x in range(1, w - 1):
            v = z[y, x]
            if v <= NO_DATA:
                continue
            a = -np.inf
            b = -np.inf
            for dy in range(-1, 2):
                for dx in range(-1, 2):
                    if dy == 0 and dx == 0:
                        continue
                    q = z[y + dy, x + dx]
                    if q > a:
                        b = a
                        a = q
                    elif q > b:
                        b = q
            if b > NO_DATA and v > b + spike:
                out[y, x] = b
                n += 1
    return out, n


# ------------------------------------------------------------------ one tile

@njit(cache=True)
def label_tile(z, w, h, r0, c0, W, H, jedge):
    """
    Each cell's top, by steepest ascent within the tile. `ptr`: -2 no data (z <= NO_DATA), the cell
    itself for a top. Cells on the tile's edge (not the window's) are tops of their own, and so are
    the cells beside another region's ground (`jedge`, one per cell, or one False for none).
    """
    n = w * h
    ptr = np.full(n, -2, np.int64)
    edge = np.zeros(n, np.bool_)
    joined = len(jedge) == n
    for v in range(n):
        if z[v] <= NO_DATA:
            continue
        y = v // w
        x = v - y * w
        if ((y == 0 and r0 > 0) or (y == h - 1 and r0 + h < H) or (x == 0 and c0 > 0) or (x == w - 1 and c0 + w < W)
                or (joined and jedge[v])):
            edge[v] = True
            ptr[v] = v
            continue
        best = v
        gb = (r0 + y) * W + c0 + x
        for dy in range(-1, 2):
            for dx in range(-1, 2):
                if dy == 0 and dx == 0:
                    continue
                yy = y + dy
                xx = x + dx
                if yy < 0 or yy >= h or xx < 0 or xx >= w:
                    continue
                q = yy * w + xx
                if z[q] <= NO_DATA:
                    continue
                gq = (r0 + yy) * W + c0 + xx
                if _above(z[q], gq, z[best], gb):
                    best = q
                    gb = gq
        ptr[v] = best
    lab = np.full(n, -1, np.int64)
    stack = np.empty(n, np.int64)
    for v in range(n):
        if ptr[v] == -2 or lab[v] >= 0:
            continue
        sp = 0
        p = v
        while lab[p] < 0 and ptr[p] != p:
            stack[sp] = p
            sp += 1
            p = ptr[p]
        t = lab[p] if lab[p] >= 0 else p
        lab[p] = t
        for i in range(sp):
            lab[stack[i]] = t
    return ptr, lab, edge


@njit(cache=True)
def _slot_insert(nb, lab, sz, sg, m, zq, gq, node, label):
    """
    A pass's higher neighbours kept highest first (in the strict order), so that the first one
    met in a ground is that ground's highest neighbour of the pass: the walk across a col goes on
    from the highest cell beside it on the far side, whatever order the neighbours are scanned in.
    """
    i = m
    while i > 0 and _above(zq, gq, sz[i - 1], sg[i - 1]):
        sz[i] = sz[i - 1]
        sg[i] = sg[i - 1]
        nb[i] = nb[i - 1]
        lab[i] = lab[i - 1]
        i -= 1
    sz[i] = zq
    sg[i] = gq
    nb[i] = node
    lab[i] = label
    return m + 1


PASS_SLOTS = 8      # pairs of catchments kept per node in `tile_passes`' table, the rest in a Dict


@njit(cache=True)
def tile_passes(z, ptr, lab, labg, node_of, nnodes, w, h, r0, c0, W):
    """
    The passes: for every pair of neighbouring catchments the highest cell at which they meet,
    with, for each, the catchments of its higher neighbours in the scan order (node, label: `labg`,
    the gid its climb leads to), its own node if it is a top, and the label of its steepest
    higher neighbour.

    A pair (a < b) is kept in a's bucket of PASS_SLOTS slots (partner, best cell): on flat ground a
    tile has some 31 million meetings of 4 million pairs, and the buckets of the nodes near the row
    being scanned stay in the cache, where a hash table of all pairs missed it at every meeting. The
    rare node with more partners spills into a Dict.
    """
    n = w * h
    bk = np.full(nnodes * PASS_SLOTS, -1, np.int32)     # partner node, -1 an empty slot
    bv = np.empty(nnodes * PASS_SLOTS, np.int32)        # the best cell so far
    over = Dict.empty(key_type=types.int64, value_type=types.int64)
    lst = np.empty(9, np.int64)
    for v in range(n):
        if ptr[v] == -2:
            continue
        y = v // w
        x = v - y * w
        gv = (r0 + y) * W + c0 + x
        zv = z[v]
        m = 0
        if ptr[v] == v:
            lst[0] = node_of[v]
            m = 1
        interior = y > 0 and y < h - 1 and x > 0 and x < w - 1
        for dy in range(-1, 2):
            for dx in range(-1, 2):
                if dy == 0 and dx == 0:
                    continue
                yy = y + dy
                xx = x + dx
                if not interior and (yy < 0 or yy >= h or xx < 0 or xx >= w):
                    continue
                q = yy * w + xx
                zq = z[q]
                if zq <= NO_DATA or not _above(zq, gv + dy * W + dx, zv, gv):
                    continue
                a = node_of[lab[q]]
                dup = False
                for i in range(m):
                    if lst[i] == a:
                        dup = True
                if not dup:
                    lst[m] = a
                    m += 1
        if m < 2:
            continue
        for i in range(m):
            for j in range(i + 1, m):
                a, b = lst[i], lst[j]
                if a > b:
                    a, b = b, a
                base = a * PASS_SLOTS
                placed = False
                for sl in range(PASS_SLOTS):
                    p = bk[base + sl]
                    if p == b:
                        u = bv[base + sl]
                        yu = u // w
                        if _above(zv, gv, z[u], (r0 + yu) * W + c0 + (u - yu * w)):
                            bv[base + sl] = v
                        placed = True
                        break
                    if p == -1:
                        bk[base + sl] = b
                        bv[base + sl] = v
                        placed = True
                        break
                if placed:
                    continue
                key = a * nnodes + b
                if key in over:
                    u = over[key]
                    yu = u // w
                    if not _above(zv, gv, z[u], (r0 + yu) * W + c0 + (u - yu * w)):
                        continue
                over[key] = v
    mark = np.zeros(n, np.bool_)
    for sl in range(nnodes * PASS_SLOTS):
        if bk[sl] >= 0:
            mark[bv[sl]] = True
    for v in over.values():
        mark[v] = True
    cells = np.flatnonzero(mark)
    k = len(cells)
    p_gid = np.empty(k, np.int64)
    p_own = np.full(k, -1, np.int64)
    p_nb = np.full((k, 8), -1, np.int64)
    p_lab = np.full((k, 8), -1, np.int64)
    p_steep = np.full(k, -1, np.int64)
    sz = np.empty(8, np.float32)
    sg = np.empty(8, np.int64)
    for i in range(k):
        v = cells[i]
        y = v // w
        x = v - y * w
        gv = (r0 + y) * W + c0 + x
        p_gid[i] = gv
        if ptr[v] == v:
            p_own[i] = node_of[v]
        m = 0
        for dy in range(-1, 2):
            for dx in range(-1, 2):
                if dy == 0 and dx == 0:
                    continue
                yy = y + dy
                xx = x + dx
                if yy < 0 or yy >= h or xx < 0 or xx >= w:
                    continue
                q = yy * w + xx
                gq = (r0 + yy) * W + c0 + xx
                if z[q] <= NO_DATA or not _above(z[q], gq, z[v], gv):
                    continue
                m = _slot_insert(p_nb[i], p_lab[i], sz, sg, m, z[q], gq, node_of[lab[q]], labg[q])
        if m > 0:
            p_steep[i] = p_lab[i, 0]
    return cells, p_gid, p_own, p_nb, p_lab, p_steep


# ------------------------------------------------------------------ the flood on a graph

@njit(cache=True)
def reduce_core(node_gid, node_z, node_open, node_bz, node_bg, order, p_gid, p_z, p_edge, p_own, p_ptr, p_nb, p_lab,
                p_steep, node_thr, top_level):
    """
    The flood of a graph of catchments, highest pass first (`order`). Returns the settled tops of
    prominence >= `thr` (top, key col, heights, the label across the col, whether their ground
    touched the window's edge), the forwarding of the tops settled below `thr` (to the label
    across their col; -1 for none) and of edge cells that turned out no tops (to the label
    their steepest neighbour climbs to), which nodes go up unsettled, and each node's next
    root (`up`), from which a node's representative among those going up is read.
    """
    nn = len(node_gid)
    uf = np.arange(nn)
    rtop = np.arange(nn)
    copen = node_open.copy()
    cbz = node_bz.copy()           # when the ground first reached the window's edge, as a pass
    cbg = node_bg.copy()           # (height, gid); -inf never, +inf from the top
    uz = np.full(nn, -np.inf, np.float32)
    ug = np.zeros(nn, np.int64)
    carried = np.zeros(nn, np.bool_)
    up = np.full(nn, -1, np.int64)
    r_top = np.empty(nn, np.int64)
    r_col = np.empty(nn, np.int64)
    r_hz = np.empty(nn, np.float32)
    r_cz = np.empty(nn, np.float32)
    r_far = np.empty(nn, np.int64)
    r_bord = np.empty(nn, np.bool_)
    r_cont = np.zeros(nn, np.bool_)    # another higher ground at the col reached the edge of the data
    nr = 0
    f_key = np.empty(nn, np.int64)
    f_val = np.empty(nn, np.int64)
    nf = 0
    w_key = np.empty(nn, np.int64)      # the weak forwarding: tops below the threshold whose ground
    w_val = np.empty(nn, np.int64)      # reached the edge of the data before their col
    nw = 0
    # each pass's higher neighbours: p_nb[p_ptr[k]:p_ptr[k + 1]] (node, -1 none), highest first, labels in p_lab;
    # 8 a pass on a grid, any number at a join of grids
    nbw = 1
    for k in range(len(p_ptr) - 1):
        nbw = max(nbw, p_ptr[k + 1] - p_ptr[k])
    roots = np.empty(nbw + 1, np.int64)
    vias = np.empty(nbw + 1, np.int64)
    for k in order:
        m = 0
        own = p_own[k]
        ownroot = -1
        if own >= 0:
            ownroot = _find(uf, own)
            roots[0] = ownroot
            vias[0] = -1
            m = 1
        for j in range(p_ptr[k], p_ptr[k + 1]):
            a = p_nb[j]
            if a < 0:
                continue
            r = _find(uf, a)
            dup = False
            for i in range(m):
                if roots[i] == r:
                    dup = True
            if not dup:
                roots[m] = r
                vias[m] = j
                m += 1
        if m < 2:
            continue
        bj = 0
        for i in range(1, m):
            a = rtop[roots[i]]
            b = rtop[roots[bj]]
            if _above(node_z[a], node_gid[a], node_z[b], node_gid[b]):
                bj = i
        best = roots[bj]
        final = not p_edge[k]
        if final:
            for i in range(m):
                r = roots[i]
                if r != best and r != ownroot and copen[r]:
                    final = False
        across = p_lab[vias[bj] if vias[bj] >= 0 else p_ptr[k + 1] - 1]
        # which of the higher grounds the label across is read from: beyond the edge of the data,
        # a ground that reached it may yet turn out higher than `best`, or one with it
        ntouch = 0
        for i in range(m):
            r = roots[i]
            if r != best and r != ownroot and _above(cbz[r], cbg[r], p_z[k], p_gid[k]):
                ntouch += 1
        for i in range(m):
            r = roots[i]
            if r == best:
                continue
            t = rtop[r]
            touched = r != ownroot and _above(cbz[r], cbg[r], p_z[k], p_gid[k])
            contested = ntouch - (1 if touched else 0) > 0
            if r == ownroot:
                # an edge cell that is no top: it climbs on, as its steepest neighbour does
                if p_edge[k]:
                    carried[t] = True
                elif not _above(p_z[k], p_gid[k], cbz[r], cbg[r]):
                    w_key[nw] = node_gid[t]        # beside no data: its climb may go elsewhere
                    w_val[nw] = p_steep[k]
                    nw += 1
                else:
                    f_key[nf] = node_gid[t]
                    f_val[nf] = p_steep[k]
                    nf += 1
            elif final:
                prom = node_z[t] - p_z[k]
                if prom >= node_thr[t]:
                    r_top[nr] = node_gid[t]
                    r_col[nr] = p_gid[k]
                    r_hz[nr] = node_z[t]
                    r_cz[nr] = p_z[k]
                    r_far[nr] = across
                    r_bord[nr] = touched
                    r_cont[nr] = contested
                    nr += 1
                elif touched or contested:
                    w_key[nw] = node_gid[t]
                    w_val[nw] = across
                    nw += 1
                else:
                    f_key[nf] = node_gid[t]
                    f_val[nf] = across
                    nf += 1
            else:
                carried[t] = True
            up[t] = rtop[best]
            uz[t] = p_z[k]
            ug[t] = p_gid[k]
        for i in range(m):
            r = roots[i]
            if r != best:
                uf[r] = best
                copen[best] = copen[best] or copen[r]
                if _above(cbz[r], cbg[r], cbz[best], cbg[best]):
                    cbz[best] = cbz[r]
                    cbg[best] = cbg[r]
    for i in range(nn):
        if uf[i] != i:
            continue
        t = rtop[i]
        if copen[i]:            # open at the top level only beside another region: until the join
            carried[t] = True
        elif node_z[t] >= node_thr[t]:           # an island: its key col is the sea
            r_top[nr] = node_gid[t]
            r_col[nr] = -1
            r_hz[nr] = node_z[t]
            r_cz[nr] = np.nan
            r_far[nr] = -1
            r_bord[nr] = cbz[i] > -np.inf
            nr += 1
        elif cbz[i] > -np.inf:
            w_key[nw] = node_gid[t]
            w_val[nw] = -1
            nw += 1
        else:
            f_key[nf] = node_gid[t]
            f_val[nf] = -1
            nf += 1
    return (r_top[:nr], r_col[:nr], r_hz[:nr], r_cz[:nr], r_far[:nr], r_bord[:nr],
            f_key[:nf], f_val[:nf], carried, up, uz, ug, w_key[:nw], w_val[:nw], r_cont[:nr])


@njit(cache=True)
def edge_times(carried, up, uz, ug, bz, bg):
    """
    For each node going up, when its ground first reaches the window's edge: a node merged into
    it brings its own time, but no earlier than the pass at which it merged.
    """
    az = bz.copy()
    ag = bg.copy()
    idx = np.flatnonzero(up >= 0)
    # the earliest merge first: by the pass's height, down, a tie by its gid, up
    idx = idx[np.argsort(ug[idx], kind='mergesort')]
    keys = np.empty(len(idx), np.float64)
    for i in range(len(idx)):
        keys[i] = -uz[idx[i]]
    srt = idx[np.argsort(keys, kind='mergesort')]
    for i in srt:
        if carried[i]:
            continue
        j = up[i]
        ez, eg = az[i], ag[i]
        if _above(ez, eg, uz[i], ug[i]):
            ez, eg = uz[i], ug[i]
        if _above(ez, eg, az[j], ag[j]):
            az[j] = ez
            ag[j] = eg
    return az, ag


@njit(cache=True)
def representatives(carried, up):
    """Each node's representative among the carried nodes (-1: settled with all its ground)."""
    nn = len(carried)
    rep = np.full(nn, -2, np.int64)
    stack = np.empty(nn, np.int64)
    for i in range(nn):
        if rep[i] != -2:
            continue
        sp = 0
        p = i
        while rep[p] == -2 and not carried[p] and up[p] >= 0:
            stack[sp] = p
            sp += 1
            p = up[p]
        if rep[p] == -2:
            rep[p] = p if carried[p] else -1
        r = rep[p]
        for s in range(sp):
            rep[stack[s]] = r
    return rep


@njit(cache=True)
def resolve(labels, keys, vals):
    """Labels through the forwarding (sorted `keys`), as far as it goes."""
    out = labels.copy()
    for i in range(len(out)):
        x = out[i]
        for _ in range(len(keys) + 1):      # a chain passes each key at most once
            if x < 0:
                break
            j = np.searchsorted(keys, x)
            if j < len(keys) and keys[j] == x:
                x = vals[j]
            else:
                break
        else:
            raise ValueError('a cycle in the forwarding')
        out[i] = x
    return out


@njit(cache=True)
def resolve_table(keys, vals):
    """
    The forwarding (sorted `keys` -> `vals`) resolved onto itself: each key to the end of its
    chain, as `resolve(vals, keys, vals)` gives it, but walking each chain once and writing its end
    into every key on it (path compression). On flat terrain a tile forwards a million tops in long
    chains, and following every chain from every key was most of the flood's time.
    """
    n = len(keys)
    out = vals.copy()
    done = np.zeros(n, np.bool_)
    stack = np.empty(n, np.int64)
    for i in range(n):
        if done[i]:
            continue
        sp = 0
        j = i
        end = -1
        for _ in range(n + 1):
            stack[sp] = j
            sp += 1
            x = out[j]
            if x < 0:
                end = x
                break
            k = np.searchsorted(keys, x)
            if k < n and keys[k] == x:
                if done[k]:
                    end = out[k]
                    break
                j = k
            else:
                end = x
                break
        else:
            raise ValueError('a cycle in the forwarding')
        for t in range(sp):
            out[stack[t]] = end
            done[stack[t]] = True
    return out


@njit(cache=True)
def keep_passes(order, own, nb, nnodes):
    """Of the passes, those that are the highest between some pair of distinct representatives."""
    seen = Dict.empty(key_type=types.int64, value_type=types.boolean)
    keep = np.zeros(len(own), np.bool_)
    nbw = nb.shape[1]
    lst = np.empty(nbw + 1, np.int64)
    for k in order:
        m = 0
        if own[k] >= 0:
            lst[0] = own[k]
            m = 1
        for j in range(nbw):
            a = nb[k, j]
            if a < 0:
                continue
            dup = False
            for i in range(m):
                if lst[i] == a:
                    dup = True
            if not dup:
                lst[m] = a
                m += 1
        for i in range(m):
            for j in range(i + 1, m):
                a, b = lst[i], lst[j]
                if a > b:
                    a, b = b, a
                key = a * nnodes + b
                if key not in seen:
                    seen[key] = True
                    keep[k] = True
    return keep


@njit(cache=True)
def remap_keep(order, own, nb, rep, newidx, nnodes):
    """
    `keep_passes` over the passes remapped to the nodes going up (`rep`: each node's
    representative, -1 none; `newidx`: a carried node's new index), remapping each pass on the fly
    rather than building the remapped arrays for every pass, nearly all of which are dropped; then
    `own` and `nb` remapped for the kept passes only. A cell's own node stays its own only while it
    is carried as itself.
    """
    seen = Dict.empty(key_type=types.int64, value_type=types.boolean)
    keep = np.zeros(len(own), np.bool_)
    nbw = nb.shape[1]
    lst = np.empty(nbw + 1, np.int64)
    for k in order:
        m = 0
        o = own[k]
        if o >= 0 and rep[o] == o:
            lst[0] = newidx[o]
            m = 1
        for j in range(nbw):
            a = nb[k, j]
            if a < 0 or rep[a] < 0:
                continue
            a = newidx[rep[a]]
            dup = False
            for i in range(m):
                if lst[i] == a:
                    dup = True
            if not dup:
                lst[m] = a
                m += 1
        for i in range(m):
            for j in range(i + 1, m):
                a, b = lst[i], lst[j]
                if a > b:
                    a, b = b, a
                key = a * nnodes + b
                if key not in seen:
                    seen[key] = True
                    keep[k] = True
    idx = np.flatnonzero(keep)
    k_own = np.full(len(idx), -1, np.int64)
    k_nb = np.full((len(idx), nbw), -1, np.int64)
    for t in range(len(idx)):
        k = idx[t]
        o = own[k]
        if o >= 0 and rep[o] == o:
            k_own[t] = newidx[o]
        for j in range(nbw):
            a = nb[k, j]
            if a >= 0 and rep[a] >= 0:
                k_nb[t, j] = newidx[rep[a]]
    return keep, k_own, k_nb


def pass_order(p_z, p_gid):
    return np.lexsort((p_gid, -p_z.astype(np.float64)))


def is_edge(gid, bounds, W, H):
    """On the block's edge, where it is not the window's: a cell with neighbours unknown."""
    r0, r1, c0, c1 = bounds
    r, c = np.divmod(gid, W)
    return (((r == r0) & (r0 > 0)) | ((r == r1 - 1) & (r1 < H)) |
            ((c == c0) & (c0 > 0)) | ((c == c1 - 1) & (c1 < W)))


def in_ring(gid, bounds, W, depth=2):
    r0, r1, c0, c1 = bounds
    r, c = np.divmod(gid, W)
    return (r < r0 + depth) | (r >= r1 - depth) | (c < c0 + depth) | (c >= c1 - depth)


def reduce_block(nodes, passes, ring, bounds, W, H, thr, top_level, persist, weak=None, join=None):
    """
    Flood a block's graph and hand up what is left. `nodes`: gid (sorted), z, and when its ground
    first reaches the window's edge (bz, bg: a pass's height and gid); `thr` (per node, else `thr`).
    `passes`: gid, z, own and nb as node indices, lab, steep. `ring`: gid (sorted), z, rep
    (node index or -1), lab, edge_node. `join`: the cells beside another region's ground (edge) and
    within two of it (ring), sorted gids: open, and in the ring, at every level until `join`.
    """
    if join is None:
        join = dict(edge=np.empty(0, np.int64), ring=np.empty(0, np.int64))
    node_open = is_edge(nodes['gid'], bounds, W, H) | np.isin(nodes['gid'], join['edge'])
    p_edge = is_edge(passes['gid'], bounds, W, H) | np.isin(passes['gid'], join['edge'])
    node_thr = nodes['thr'] if 'thr' in nodes else np.full(len(nodes['gid']), thr, np.float32)
    order = pass_order(passes['z'], passes['gid'])
    (r_top, r_col, r_hz, r_cz, r_far, r_bord, f_key, f_val, carried, up, uz, ug, w_key, w_val, r_cont) = reduce_core(
        nodes['gid'], nodes['z'], node_open, nodes['bz'], nodes['bg'], order, passes['gid'], passes['z'], p_edge,
        passes['own'], np.arange(len(passes['gid']) + 1, dtype=np.int64) * passes['nb'].shape[1],
        np.ascontiguousarray(passes['nb']).ravel(), np.ascontiguousarray(passes['lab']).ravel(), passes['steep'],
        node_thr, top_level)
    srt = np.argsort(f_key)
    f_key, f_val = f_key[srt], f_val[srt]
    f_val = resolve_table(f_key, f_val)
    if weak is not None:
        w_key, w_val = np.concatenate([w_key, weak[0]]), np.concatenate([w_val, weak[1]])
    w_val = resolve(w_val, f_key, f_val)       # a tile's own forwarding is not kept
    rep = representatives(carried, up)
    kept = np.flatnonzero(carried)
    newidx = np.full(len(carried), -1, np.int64)
    newidx[kept] = np.arange(len(kept))
    az, ag = edge_times(carried, up, uz, ug, nodes['bz'], nodes['bg'])
    out_nodes = dict(gid=nodes['gid'][kept], z=nodes['z'][kept], bz=az[kept], bg=ag[kept], thr=node_thr[kept])

    def remap(a):
        if not len(rep):
            return np.full(a.shape, -1, np.int64)
        b = np.where(a >= 0, rep[np.maximum(a, 0)], -1)
        return np.where(b >= 0, newidx[np.maximum(b, 0)], -1)

    # A cell's own node stays its own only while it is carried as itself: an edge cell found
    # to be no top has climbed on into a neighbour's ground, which `nb` already holds.
    if len(rep):
        keep, own, nb = remap_keep(order, passes['own'], passes['nb'], rep, newidx, max(len(kept), 1))
    else:
        none = np.full(passes['own'].shape, -1, np.int64)
        keep = keep_passes(order, none, np.full(passes['nb'].shape, -1, np.int64), 1)
        own, nb = np.full(int(keep.sum()), -1, np.int64), np.full((int(keep.sum()), passes['nb'].shape[1]), -1, np.int64)
    out_passes = dict(gid=passes['gid'][keep], z=passes['z'][keep], own=own, nb=nb,
                      lab=resolve(passes['lab'][keep].ravel(), f_key, f_val).reshape(-1, passes['lab'].shape[1]),
                      steep=resolve(passes['steep'][keep], f_key, f_val))
    sel = in_ring(ring['gid'], bounds, W) | np.isin(ring['gid'], join['ring'])
    out_ring = dict(gid=ring['gid'][sel], z=ring['z'][sel], rep=remap(ring['rep'][sel]),
                    lab=resolve(ring['lab'][sel], f_key, f_val), edge_node=is_edge(ring['gid'][sel], bounds, W, H))
    records = dict(top=r_top, col=r_col, hz=r_hz, cz=r_cz, far=resolve(r_far, f_key, f_val), border=r_bord,
                   contested=r_cont)
    # a tile's forwarding is used up within it; the weak forwarding is applied only at the end,
    # so that a walk can tell where it went through ground the data does not settle
    fwd = dict(key=f_key, val=f_val) if persist else dict(key=f_key[:0], val=f_val[:0])
    fwd.update(wkey=w_key, wval=w_val)
    return dict(nodes=out_nodes, passes=out_passes, ring=out_ring, records=records, fwd=fwd, bounds=bounds,
                join=join)


@njit(cache=True)
def fragile_labels(ptr, near, w, r0, c0, W):
    """
    Each cell's label, as a gid: the top its climb reaches, unless on the way it passes a cell
    next to no data (`near`) that is no top — there it stops, at that cell, whose steepest climb
    data beyond the edge may yet change. Those cells are forwarded on to their climb's label as
    weak forwarding (keys, values), which `resolve_weak` reports a label went through.
    """
    n = len(ptr)
    labg = np.full(n, -1, np.int64)
    stack = np.empty(n, np.int64)
    for v in range(n):
        if ptr[v] == -2 or labg[v] >= 0:
            continue
        sp = 0
        p = v
        while labg[p] < 0:
            if ptr[p] == p or near[p]:
                y = p // w
                labg[p] = (r0 + y) * W + c0 + p - y * w
                break
            stack[sp] = p
            sp += 1
            p = ptr[p]
        for i in range(sp):
            labg[stack[i]] = labg[p]
    k = 0
    for v in range(n):
        if ptr[v] >= 0 and ptr[v] != v and near[v]:
            k += 1
    wk = np.empty(k, np.int64)
    wv = np.empty(k, np.int64)
    k = 0
    for v in range(n):
        if ptr[v] >= 0 and ptr[v] != v and near[v]:
            y = v // w
            wk[k] = (r0 + y) * W + c0 + v - y * w
            wv[k] = labg[ptr[v]]
            k += 1
    return labg, wk, wv


@njit(cache=True)
def climb_labels(ptr, lab, near, has_hole, w, r0, c0, W):
    """ `fragile_labels`; with no hole in the tile's reach, simply each cell's top as a gid. """
    if has_hole:
        return fragile_labels(ptr, near, w, r0, c0, W)
    n = len(lab)
    labg = np.full(n, -1, np.int64)
    for v in range(n):
        t = lab[v]
        if t >= 0:
            y = t // w
            labg[v] = (r0 + y) * W + c0 + t - y * w
    return labg, np.empty(0, np.int64), np.empty(0, np.int64)


@njit(cache=True)
def tile_nodes(zf, ptr, lab, near, has_hole, w, h, r0, c0, W, H):
    """
    The tile's nodes (its tops, edge cells included) in raster order: their cells, each cell's
    node (`node_of`, -1 none), their gid and height, and when each one's ground first reaches the
    edge of the data (bz, bg: its highest cell, in the strict order, on the window's edge or next
    to no data). One pass, no array of gids over the tile.
    """
    n = w * h
    nt = 0
    for v in range(n):
        if ptr[v] == v:
            nt += 1
    tops = np.empty(nt, np.int64)
    node_of = np.full(n, -1, np.int64)
    ng = np.empty(nt, np.int64)
    nz = np.empty(nt, np.float32)
    k = 0
    for v in range(n):
        if ptr[v] == v:
            tops[k] = v
            node_of[v] = k
            y = v // w
            ng[k] = (r0 + y) * W + c0 + v - y * w
            nz[k] = zf[v]
            k += 1
    bz = np.full(nt, -np.inf, np.float32)
    bg = np.zeros(nt, np.int64)
    for v in range(n):
        if lab[v] < 0:
            continue
        y = v // w
        x = v - y * w
        rr = r0 + y
        cc = c0 + x
        if not (rr == 0 or rr == H - 1 or cc == 0 or cc == W - 1 or (has_hole and near[v])):
            continue
        g = rr * W + cc
        nd = node_of[lab[v]]
        if _above(zf[v], g, bz[nd], bg[nd]):
            bz[nd] = zf[v]
            bg[nd] = g
    return tops, node_of, ng, nz, bz, bg


@njit(cache=True)
def ring_cells(zf, lab, labg, node_of, edge, w, h, r0, c0, W, jring):
    """
    The tile's ring (`in_ring`: two cells deep along its edge), and the cells within two of another
    region's ground (`jring`, one per cell, or one False for none), in raster order: gid, z, rep,
    lab, edge_node (on the tile's edge: `edge` holds the join edges too, which `jedge` tells apart).
    """
    joined = len(jring) == w * h
    cnt = 0
    for y in range(h):
        for x in range(w):
            if y < 2 or y >= h - 2 or x < 2 or x >= w - 2 or (joined and jring[y * w + x]):
                cnt += 1
    gid = np.empty(cnt, np.int64)
    z = np.empty(cnt, np.float32)
    rep = np.empty(cnt, np.int64)
    lb = np.empty(cnt, np.int64)
    en = np.empty(cnt, np.bool_)
    k = 0
    for y in range(h):
        for x in range(w):
            if not (y < 2 or y >= h - 2 or x < 2 or x >= w - 2 or (joined and jring[y * w + x])):
                continue
            v = y * w + x
            gid[k] = (r0 + y) * W + c0 + x
            z[k] = zf[v]
            rep[k] = node_of[lab[v]] if lab[v] >= 0 else -1
            lb[k] = labg[v]
            en[k] = edge[v]
            k += 1
    return gid[:k], z[:k], rep[:k], lb[:k], en[:k]


def near_mask(mask, t, l, h, w, depth):
    """ The tile's cells (h × w; `mask` is the padded window, offset t, l) within `depth` cells of `mask`. """
    pad = np.zeros((h + 2 * depth, w + 2 * depth), np.bool_)
    y0, x0 = depth - t, depth - l
    ys0, xs0 = max(0, -y0), max(0, -x0)
    ys1, xs1 = min(mask.shape[0], pad.shape[0] - y0), min(mask.shape[1], pad.shape[1] - x0)
    pad[y0 + ys0:y0 + ys1, x0 + xs0:x0 + xs1] = mask[ys0:ys1, xs0:xs1]
    out = np.zeros((h, w), np.bool_)
    for dy in range(2 * depth + 1):
        for dx in range(2 * depth + 1):
            out |= pad[dy:dy + h, dx:dx + w]
    return out


def flood_tile(zp, bounds, W, H, thr, top_level=False, join_pad=None):
    """
    One tile from its heights (2-D, float32, z <= NO_DATA no data), with a ring of one cell around it
    where the window has one: the edge of the data — the window's, or a hole — is known per cell.
    """
    r0, r1, c0, c1 = bounds
    h, w = r1 - r0, c1 - c0
    t, l = int(r0 > 0), int(c0 > 0)
    zf = np.ascontiguousarray(zp[t:t + h, l:l + w], dtype=np.float32).ravel()
    # beside another region's ground (JOIN): open edges until the join, kept with two cells' ring.
    # `join_pad` (jz, tj, lj): the JOIN cells read two cells round the tile (`read_tile`); else this ring's.
    jz = zp == JOIN
    jm, tj, lj = join_pad if join_pad is not None else ((jz, t, l) if jz.any() else (None, 0, 0))
    jedge = jring = np.zeros(1, np.bool_)
    jedge_gid = jring_gid = np.empty(0, np.int64)
    if jm is not None:
        jedge, jring = (near_mask(jm, tj, lj, h, w, d) & (zf > NO_DATA).reshape(h, w) for d in (1, 2))
        rr, cc = np.nonzero(jedge)
        jedge_gid = np.sort((r0 + rr) * W + c0 + cc)
        rr, cc = np.nonzero(jring)
        jring_gid = np.sort((r0 + rr) * W + c0 + cc)
        jedge, jring = jedge.ravel(), jring.ravel()
    ptr, lab, edge = label_tile(zf, w, h, r0, c0, W, H, jedge)
    # next to unknown ground (a hole in the data, not the sea, not another region): beyond it the key
    # col may lie as well
    holes = (zp <= NO_DATA) & (zp > SEA) & ~jz
    has_hole = bool(holes.any())
    near = np.zeros(1, np.bool_)
    if has_hole:
        hole = np.zeros((h + 2, w + 2), np.bool_)
        hole[1 - t:1 - t + zp.shape[0], 1 - l:1 - l + zp.shape[1]] = holes
        near = np.zeros((h, w), np.bool_)
        for dy in (0, 1, 2):
            for dx in (0, 1, 2):
                near |= hole[dy:dy + h, dx:dx + w]
        near = near.ravel()
    # A catchment reaches the window's edge at its highest cell there: from then on its ground does.
    tops, node_of, ng, nz, bz, bg = tile_nodes(zf, ptr, lab, near, has_hole, w, h, r0, c0, W, H)
    nodes = dict(gid=ng, z=nz, bz=bz, bg=bg)
    labg, wk, wv = climb_labels(ptr, lab, near, has_hole, w, r0, c0, W)
    cells, p_gid, p_own, p_nb, p_lab, p_steep = tile_passes(zf, ptr, lab, labg, node_of, max(len(tops), 1), w, h,
                                                            r0, c0, W)
    passes = dict(gid=p_gid, z=zf[cells], own=p_own, nb=p_nb, lab=p_lab, steep=p_steep)
    rg, rz, rrep, rlab, ren = ring_cells(zf, lab, labg, node_of, edge, w, h, r0, c0, W, jring)
    ring = dict(gid=rg, z=rz, rep=rrep, lab=rlab, edge_node=ren & ~np.isin(rg, jedge_gid))
    del ptr, lab, labg, node_of
    out = reduce_block(nodes, passes, ring, bounds, W, H, thr, top_level, persist=False, weak=(wk, wv),
                       join=dict(edge=jedge_gid, ring=jring_gid))
    ne = int(edge.sum())
    out['stats'] = dict(cells=int(len(zf)), tops=int(len(tops) - ne), edge_nodes=ne, passes=int(len(cells)))
    return out


# ------------------------------------------------------------------ stitching

@njit(cache=True)
def seam_passes(cells, W, H, rg, rz, rrep, rlab):
    """The passes at cells that were on a tile's edge, now with all their neighbours."""
    k = len(cells)
    p_z = np.empty(k, np.float32)
    p_own = np.full(k, -1, np.int64)
    p_nb = np.full((k, 8), -1, np.int64)
    p_lab = np.full((k, 8), -1, np.int64)
    p_steep = np.full(k, -1, np.int64)
    sz = np.empty(8, np.float32)
    sg = np.empty(8, np.int64)
    for i in range(k):
        v = cells[i]
        iv = np.searchsorted(rg, v)
        zv = rz[iv]
        p_z[i] = zv
        p_own[i] = rrep[iv]
        if zv <= NO_DATA:            # a hole on the seam joins nothing: across it no ground connects
            continue
        r = v // W
        c = v - r * W
        m = 0
        for dy in range(-1, 2):
            for dx in range(-1, 2):
                if dy == 0 and dx == 0:
                    continue
                rr = r + dy
                cc = c + dx
                if rr < 0 or rr >= H or cc < 0 or cc >= W:
                    continue
                q = rr * W + cc
                iq = np.searchsorted(rg, q)
                if iq >= len(rg) or rg[iq] != q:
                    continue
                if rz[iq] <= NO_DATA or not _above(rz[iq], q, zv, v):
                    continue
                m = _slot_insert(p_nb[i], p_lab[i], sz, sg, m, rz[iq], q, rrep[iq], rlab[iq])
        if m > 0:
            p_steep[i] = p_lab[i, 0]
    return p_z, p_own, p_nb, p_lab, p_steep


def widen(a, nbw):
    """ A pass table (k × its width) padded with -1 to `nbw` columns. """
    if a.shape[1] == nbw:
        return a
    out = np.full((a.shape[0], nbw), -1, a.dtype)
    out[:, :a.shape[1]] = a
    return out


def merge(children, bounds, W, H, thr, top_level):
    """Stitch up to four blocks' leftovers into one block and flood its graph."""
    gids = np.concatenate([c['nodes']['gid'] for c in children])
    srt = np.argsort(gids)
    for c in children:              # blocks stored before the threshold per node: their run's
        c['nodes'].setdefault('thr', np.full(len(c['nodes']['gid']), thr, np.float32))
    nodes = {k: np.concatenate([c['nodes'][k] for c in children])[srt] for k in ('gid', 'z', 'bz', 'bg', 'thr')}
    join = {k: np.sort(np.concatenate([c.get('join', {}).get(k, np.empty(0, np.int64)) for c in children]))
            for k in ('edge', 'ring')}

    def to_global(c, a):            # node indices of a child to gids
        g = c['nodes']['gid']
        if not len(g):
            return np.full(a.shape, -1, np.int64)
        return np.where(a >= 0, g[np.maximum(a, 0)], -1)

    ring = {k: np.concatenate([c['ring'][k] for c in children]) for k in ('gid', 'z', 'lab', 'edge_node')}
    ring['rep'] = np.concatenate([to_global(c, c['ring']['rep']) for c in children])
    rs = np.argsort(ring['gid'])
    ring = {k: v[rs] for k, v in ring.items()}
    seam = ring['gid'][ring['edge_node']]
    p_gid = np.concatenate([c['passes']['gid'] for c in children])
    old = ~np.isin(p_gid, seam)
    nbw = max([8] + [c['passes']['nb'].shape[1] for c in children])
    passes = dict(gid=p_gid[old],
                  z=np.concatenate([c['passes']['z'] for c in children])[old],
                  own=np.concatenate([to_global(c, c['passes']['own']) for c in children])[old],
                  nb=np.concatenate([widen(to_global(c, c['passes']['nb']), nbw) for c in children])[old],
                  lab=np.concatenate([widen(c['passes']['lab'], nbw) for c in children])[old],
                  steep=np.concatenate([c['passes']['steep'] for c in children])[old])
    s_z, s_own, s_nb, s_lab, s_steep = seam_passes(seam, W, H, ring['gid'], ring['z'], ring['rep'], ring['lab'])
    passes = dict(gid=np.concatenate([passes['gid'], seam]), z=np.concatenate([passes['z'], s_z]),
                  own=np.concatenate([passes['own'], s_own]), nb=np.concatenate([passes['nb'], widen(s_nb, nbw)]),
                  lab=np.concatenate([passes['lab'], widen(s_lab, nbw)]),
                  steep=np.concatenate([passes['steep'], s_steep]))

    def to_index(a):
        i = np.searchsorted(nodes['gid'], np.maximum(a, 0))
        i = np.minimum(i, max(len(nodes['gid']) - 1, 0))
        ok = (a >= 0) & (nodes['gid'][i] == a) if len(nodes['gid']) else np.zeros(a.shape, np.bool_)
        return np.where(ok, i, -1)

    passes['own'] = to_index(passes['own'])
    passes['nb'] = to_index(passes['nb'])
    ring['rep'] = to_index(ring['rep'])
    out = reduce_block(nodes, passes, ring, bounds, W, H, thr, top_level, persist=True, join=join)
    out['stats'] = dict(nodes=int(len(nodes['gid'])), passes=int(len(passes['gid'])), seam=int(len(seam)))
    return out


# ------------------------------------------------------------------ the whole

_READ = None        # the reader, handed to the workers by fork


def read_tile(read, b, W, H):
    """
    A tile's heights with the ring of one cell `flood_tile` needs, and the other region's cells (JOIN)
    within two of it (the cells two from another region are kept in the ring: a tile edge between
    them would hide the one from the other): (zp, (jz, tj, lj)), jz None where there is no JOIN.
    """
    h2 = (max(b[0] - 2, 0), min(b[1] + 2, H), max(b[2] - 2, 0), min(b[3] + 2, W))
    z2 = np.asarray(read(*h2), dtype=np.float32)
    h1 = (max(b[0] - 1, 0), min(b[1] + 1, H), max(b[2] - 1, 0), min(b[3] + 1, W))
    zp = z2[h1[0] - h2[0]:z2.shape[0] - (h2[1] - h1[1]), h1[2] - h2[2]:z2.shape[1] - (h2[3] - h1[3])]
    jz = z2 == JOIN
    return zp, ((jz, b[0] - h2[0], b[2] - h2[2]) if jz.any() else None)


def _tile_job(args):
    b, W, H, thr, top = args
    zp, jp = read_tile(_READ, b, W, H)
    return flood_tile(zp, b, W, H, thr, top_level=top, join_pad=jp)


class Checkpoint:
    """
    `run`'s finished blocks on disk (see its docstring): one file per block, `L_i_j.pkl`, with
    its settled tops and forwarding, and the whole block while it waits for its siblings.
    When a parent is merged its own file is written first and only then are its children's
    cut down to their tops; a child still whole whose parent's file exists was merged, so a
    run cut off at any moment resumes consistently. `run.json` records what the run is (grid,
    tile, threshold): a directory left by another run is refused rather than mixed in.
    """

    def __init__(self, path, identity):
        import pickle
        self.pickle = pickle
        self.path = path
        os.makedirs(path, exist_ok=True)
        meta = os.path.join(path, 'run.json')
        identity = [int(v) if float(v).is_integer() else float(v) for v in identity]
        if os.path.exists(meta):
            with open(meta) as f:
                held = json.load(f)
            if held != identity:
                raise ValueError(f'{path} holds another run ({held}, not {identity})')
        else:
            with open(meta, 'w') as f:
                json.dump(identity, f)

    def _file(self, level, k):
        return os.path.join(self.path, f'{level}_{k[0]}_{k[1]}.pkl')

    def exists(self, level, k):
        return os.path.exists(self._file(level, k))

    def save(self, level, k, block, whole=True):
        tmp = self._file(level, k) + '.tmp'
        with open(tmp, 'wb') as f:
            self.pickle.dump(dict(records=block['records'], fwd=block['fwd'], block=block if whole else None),
                             f, protocol=5)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self._file(level, k))

    def merged(self, level, k, block):
        """Its parent is on disk: keep only the tops."""
        self.save(level, k, block, whole=False)

    def load(self):
        """(level, key, records, fwd, block or None) for every block on disk."""
        for name in os.listdir(self.path):
            if not name.endswith('.pkl'):
                continue
            level, i, j = (int(v) for v in name[:-4].split('_'))
            with open(os.path.join(self.path, name), 'rb') as f:
                d = self.pickle.load(f)
            yield level, (i, j), d['records'], d['fwd'], d['block']


def run(read, H, W, tile, thr=THRESHOLD, log=None, jobs=1, checkpoint=None, keep=False):
    """
    `read(r0, r1, c0, c1)` gives a window's heights. Returns the settled tops of P >= thr
    (sorted by top), the forwarding, and per-level statistics. With `jobs` > 1 the tiles are
    flooded in forked workers: `read` must then open its own file in each.

    `checkpoint`: a directory where every finished tile and merged block is kept, so that a
    run broken off (a crash, a power cut, ^C) resumes where it stopped when started again
    with the same arguments: the settled tops of every block (small, kept), and the whole of
    each block still waiting for its siblings (deleted once merged into its parent). Files
    are written to a temporary name and renamed, so a cut-off write leaves nothing half-done.
    """
    global _READ
    ti, tj = -(-H // tile), -(-W // tile)
    top = ti == 1 and tj == 1
    stats = {'tiles': [], 'levels': []}
    t0 = time.time()
    # Tiles go out in Z-order and each 2×2 block is merged the moment its last child arrives,
    # and so on up: only the unfinished front is ever held. Collecting every tile first and
    # merging afterwards held all of them at once, which for the world (33 800 tiles) did not
    # fit in memory. The merges themselves are the same, so the result is too.
    def levels_grid(level):
        size = tile << level
        return -(-H // size), -(-W // size)

    depth = 0
    while levels_grid(depth) != (1, 1):
        depth += 1

    def morton(k):
        bi, bj = k
        code = 0
        for bit in range(32):
            code |= ((bi >> bit) & 1) << (2 * bit + 1) | ((bj >> bit) & 1) << (2 * bit)
        return code

    keys = sorted(((bi, bj) for bi in range(ti) for bj in range(tj)), key=morton)
    args = [((bi * tile, min((bi + 1) * tile, H), bj * tile, min((bj + 1) * tile, W)), W, H, thr, top)
            for bi, bj in keys]
    _READ = read
    records, fwds = [], []
    pending = [dict() for _ in range(depth + 1)]       # per level: block key -> block
    final = {}
    store = Checkpoint(checkpoint, (H, W, tile, thr)) if checkpoint else None
    done_tiles = set()
    if store:
        for level, k, recs, fwd, block in store.load():
            records.append(recs)
            fwds.append(fwd)
            if level == 0:
                done_tiles.add(k)
            if level == depth:
                final['block'] = block
            elif block is not None and not store.exists(level + 1, (k[0] // 2, k[1] // 2)):
                pending[level][k] = block
    level_stats = [dict(level=lv, blocks=0, nodes=0, passes=0, seam=0, seconds=0.0) for lv in range(1, depth + 1)]

    def children(level, bi, bj):
        ni, nj = levels_grid(level)
        return [(2 * bi + a, 2 * bj + b) for a in (0, 1) for b in (0, 1) if 2 * bi + a < ni and 2 * bj + b < nj]

    def arrive(level, k, block):
        """A finished block at `level`: merge its parent once all the parent's children are in."""
        if level == depth:
            final['block'] = block
            return
        pending[level][k] = block
        merge_if_complete(level, (k[0] // 2, k[1] // 2))

    def merge_if_complete(level, parent):
        kids = children(level, *parent)
        if not all(c in pending[level] for c in kids):
            return
        t1 = time.time()
        size = tile << (level + 1)
        bi, bj = parent
        b = (bi * size, min((bi + 1) * size, H), bj * size, min((bj + 1) * size, W))
        kid_blocks = [pending[level].pop(c) for c in kids]
        merged = merge(kid_blocks, b, W, H, thr, top_level=(level + 1 == depth))
        records.append(merged['records'])
        fwds.append(merged['fwd'])
        if store:
            # the parent first; only then are its children cut down to their tops
            store.save(level + 1, parent, merged)
            for c, kb in zip(kids, kid_blocks):
                store.merged(level, c, kb)
        st = level_stats[level]
        ms = merged['stats']
        st['blocks'] += 1
        st['nodes'] += ms['nodes']
        st['passes'] += ms['passes']
        st['seam'] += ms['seam']
        st['seconds'] = round(st['seconds'] + time.time() - t1, 2)
        arrive(level + 1, parent, merged)

    # A run cut off in the middle of a merge left all four children waiting: merge them now.
    for level in range(depth):
        for k in list(pending[level]):
            if k in pending[level]:
                merge_if_complete(level, (k[0] // 2, k[1] // 2))
    todo = [(k, a) for k, a in zip(keys, args) if k not in done_tiles]
    if store and done_tiles and log:
        log(f'resuming: {len(done_tiles)} of {len(keys)} tiles already done')

    def tiles():
        if jobs > 1:
            import multiprocessing
            with multiprocessing.get_context('fork').Pool(jobs) as pool:
                yield from pool.imap(_tile_job, [a for _, a in todo], chunksize=1)
        else:
            for _, a in todo:
                yield _tile_job(a)

    bar = None
    if log:
        # a line on stdout after every tile: done, rate, time left, the tops found so far
        from tqdm import tqdm
        bar = tqdm(total=len(keys), initial=len(done_tiles), unit='tile', file=sys.stdout, mininterval=0,
                   smoothing=0.05, dynamic_ncols=True)
    tops = 0
    for (k, _), o in zip(todo, tiles()):
        stats['tiles'].append(o['stats'])
        records.append(o['records'])
        fwds.append(o['fwd'])
        if store:
            store.save(0, k, o)
        arrive(0, k, o)
        if bar:
            tops += len(o['records']['top'])
            bar.set_postfix_str(f'{tops} tops settled', refresh=False)
            bar.update(1)
    if bar:
        bar.close()
    stats['tile_seconds'] = time.time() - t0
    for st in level_stats:
        stats['levels'].append(st)
        if log:
            log(f'level {st["level"]}: {st}')
    rec, stats['forward'] = _gather(records, fwds)
    if keep:        # for `join`: what is still open beside another region, the labels leading there unresolved
        return dict(rec=rec, block=final.get('block'), W=W, H=H), stats
    return rec, stats


def _shift(part, off):
    """ A region's run (`run(..., keep=True)`) with every gid moved by `off`, node indices kept. """
    sh = lambda a: np.where(a >= 0, a + off, a)
    r = part['rec']
    rec = dict(r, top=r['top'] + off, col=sh(r['col']), far=sh(r['far']))
    b = part['block']
    block = None
    if b is not None:
        n = b['nodes']
        nodes = dict(n, gid=n['gid'] + off, bg=np.where(n['bz'] > -np.inf, n['bg'] + off, n['bg']))
        passes = dict(b['passes'], gid=b['passes']['gid'] + off, lab=sh(b['passes']['lab']),
                      steep=sh(b['passes']['steep']))
        ring = dict(b['ring'], gid=b['ring']['gid'] + off, lab=sh(b['ring']['lab']))
        join = {k: v + off for k, v in b.get('join', {}).items()}
        block = dict(nodes=nodes, passes=passes, ring=ring, join=join)
    return rec, block


@njit(cache=True)
def join_passes(seam, offs, Ws, Hs, rg, rz, rrep, rlab, cptr, cnbr):
    """
    The passes at the cells beside another region (`seam`, global gids, sorted), now with all their
    neighbours: the eight of their own region's grid (region k: gids offs[k] + r * Ws[k] + c) and those
    across (`cnbr[cptr[i]:cptr[i + 1]]`, global gids), each as the ring has it. Each pass's higher
    neighbours highest first, one per node (a lower one of a node already there changes nothing):
    (z, own, ptr, nb, lab, steep), nb and lab flat, pass i's at ptr[i]:ptr[i + 1].
    """
    k = len(seam)
    p_z = np.empty(k, np.float32)
    p_own = np.full(k, -1, np.int64)
    p_steep = np.full(k, -1, np.int64)
    p_ptr = np.zeros(k + 1, np.int64)
    wmax = 8
    for i in range(k):
        wmax = max(wmax, 8 + cptr[i + 1] - cptr[i])
    sz = np.empty(wmax, np.float32)
    sg = np.empty(wmax, np.int64)
    snb = np.empty(wmax, np.int64)
    slab = np.empty(wmax, np.int64)
    cand = np.empty(wmax, np.int64)
    out_nb = np.empty(0, np.int64)
    out_lab = np.empty(0, np.int64)
    for sweep in range(2):          # count, then fill
        tot = 0
        for i in range(k):
            v = seam[i]
            iv = np.searchsorted(rg, v)
            zv = rz[iv]
            if sweep == 0:
                p_z[i] = zv
                p_own[i] = rrep[iv]
            m = 0
            if zv > NO_DATA:
                reg = np.searchsorted(offs, v, side='right') - 1
                loc = v - offs[reg]
                W = Ws[reg]
                r = loc // W
                c = loc - r * W
                nc = 0
                for dy in range(-1, 2):
                    for dx in range(-1, 2):
                        if dy == 0 and dx == 0:
                            continue
                        rr = r + dy
                        cc = c + dx
                        if rr < 0 or rr >= Hs[reg] or cc < 0 or cc >= W:
                            continue
                        cand[nc] = offs[reg] + rr * W + cc
                        nc += 1
                for j in range(cptr[i], cptr[i + 1]):
                    cand[nc] = cnbr[j]
                    nc += 1
                for j in range(nc):
                    q = cand[j]
                    iq = np.searchsorted(rg, q)
                    if iq >= len(rg) or rg[iq] != q:
                        continue
                    if rz[iq] <= NO_DATA or not _above(rz[iq], q, zv, v):
                        continue
                    m = _slot_insert(snb, slab, sz, sg, m, rz[iq], q, rrep[iq], rlab[iq])
                # one slot per node, its highest; nodes -1 (no node) all kept
                u = 0
                for j in range(m):
                    dup = False
                    if snb[j] >= 0:
                        for t in range(u):
                            if snb[t] == snb[j]:
                                dup = True
                                break
                    if not dup:
                        snb[u] = snb[j]
                        slab[u] = slab[j]
                        u += 1
                m = u
            if sweep == 0:
                tot += m
                p_ptr[i + 1] = tot
            else:
                o = p_ptr[i]
                for j in range(m):
                    out_nb[o + j] = snb[j]
                    out_lab[o + j] = slab[j]
                if m > 0:
                    p_steep[i] = slab[0]
        if sweep == 0:
            out_nb = np.empty(tot, np.int64)
            out_lab = np.empty(tot, np.int64)
    return p_z, p_own, p_ptr, out_nb, out_lab, p_steep


def reduce_final(nodes, gid, z, own, ptr, nb, lab, steep):
    """ The last flood of a joined graph, nothing left open (`join`): its records and forwarding, as
    `reduce_block` gives them. Passes as `reduce_core` takes them (nb, lab flat at ptr). """
    order = pass_order(z, gid)
    n = len(nodes['gid'])
    (r_top, r_col, r_hz, r_cz, r_far, r_bord, f_key, f_val, carried, up, uz, ug, w_key, w_val, r_cont) = reduce_core(
        nodes['gid'], nodes['z'], np.zeros(n, np.bool_), nodes['bz'], nodes['bg'], order, gid, z,
        np.zeros(len(gid), np.bool_), own, ptr, nb, lab, steep, nodes['thr'], True)
    if carried.any():
        raise AssertionError('a node left open after the join')
    srt = np.argsort(f_key)
    f_key, f_val = f_key[srt], f_val[srt]
    f_val = resolve_table(f_key, f_val)
    w_val = resolve(w_val, f_key, f_val)
    records = dict(top=r_top, col=r_col, hz=r_hz, cz=r_cz, far=resolve(r_far, f_key, f_val), border=r_bord,
                   contested=r_cont)
    return dict(records=records, fwd=dict(key=f_key, val=f_val, wkey=w_key, wval=w_val))


def join(parts, cross):
    """
    Regions run each on its own grid (`run(..., keep=True)`, the other regions' cells JOIN in it),
    joined into one flood: `parts` [(run, offset)], each region's gids moved by its offset (the
    ranges apart, increasing); `cross` (a, b): pairs of neighbouring cells of different regions, as
    global gids. Every pass at a cell beside another region is made again with its neighbours across,
    and the joined graph is flooded whole, each node at its own region's threshold. Returns what
    `run` does, every gid global. Exact for the graph: grids plus the pairs across; what the pairs
    mean (which cells of two grids touch) is the caller's.
    """
    offs = np.array([o for _, o in parts], np.int64)
    if (np.diff(offs) <= 0).any():
        raise ValueError('offsets must increase')
    recs, blocks = [], []
    for part, off in parts:
        r, b = _shift(part, off)
        recs.append(r)
        if b is not None and len(b['nodes']['gid']):
            blocks.append((b, part))
    fwd = {}
    a, b = (np.asarray(x, np.int64) for x in cross)
    a, b = np.concatenate([a, b]), np.concatenate([b, a])
    if blocks:
        nodes = {k: np.concatenate([bl['nodes'][k] for bl, _ in blocks]) for k in ('gid', 'z', 'bz', 'bg', 'thr')}
        srt = np.argsort(nodes['gid'])
        nodes = {k: v[srt] for k, v in nodes.items()}

        def to_global(bl, x):
            g = bl['nodes']['gid']
            if not len(g):
                return np.full(x.shape, -1, np.int64)
            return np.where(x >= 0, g[np.maximum(x, 0)], -1)

        ring = {k: np.concatenate([bl['ring'][k] for bl, _ in blocks]) for k in ('gid', 'z', 'lab')}
        ring['rep'] = np.concatenate([to_global(bl, bl['ring']['rep']) for bl, _ in blocks])
        rs = np.argsort(ring['gid'])
        ring = {k: v[rs] for k, v in ring.items()}
        seam = np.sort(np.concatenate([bl['join'].get('edge', np.empty(0, np.int64)) for bl, _ in blocks]))
        seam = seam[np.isin(seam, ring['gid'])]
        ok = np.isin(a, seam)
        a, b = a[ok], b[ok]
        o = np.lexsort((b, a))
        a, b = a[o], b[o]
        keepab = np.ones(len(a), np.bool_)
        keepab[1:] = (a[1:] != a[:-1]) | (b[1:] != b[:-1])
        a, b = a[keepab], b[keepab]
        idx = np.searchsorted(seam, a)
        cptr = np.zeros(len(seam) + 1, np.int64)
        np.add.at(cptr, idx + 1, 1)
        cptr = np.cumsum(cptr)
        # the passes each region kept, as flat lists (their -1 slots skipped by the flood), the seam's made again
        Ws = np.array([p['W'] for p, _ in parts], np.int64)
        Hs = np.array([p['H'] for p, _ in parts], np.int64)
        s_z, s_own, s_ptr, s_nb, s_lab, s_steep = join_passes(seam, offs, Ws, Hs, ring['gid'], ring['z'], ring['rep'],
                                                              ring['lab'], cptr, b)
        g_, z_, own_, nb_, lab_, st_, wd_ = [], [], [], [], [], [], []
        for bl, _ in blocks:
            P = bl['passes']
            keep_ = ~np.isin(P['gid'], seam)
            g_.append(P['gid'][keep_])
            z_.append(P['z'][keep_])
            own_.append(to_global(bl, P['own'])[keep_])
            nb_.append(to_global(bl, P['nb'])[keep_].ravel())
            lab_.append(P['lab'][keep_].ravel())
            st_.append(P['steep'][keep_])
            wd_.append(np.full(int(keep_.sum()), P['nb'].shape[1], np.int64))
        p_gid = np.concatenate(g_ + [seam])
        p_z = np.concatenate(z_ + [s_z])
        widths = np.concatenate(wd_ + [np.diff(s_ptr)])
        p_ptr = np.zeros(len(p_gid) + 1, np.int64)
        np.cumsum(widths, out=p_ptr[1:])

        def to_index(x):
            i = np.searchsorted(nodes['gid'], np.maximum(x, 0))
            i = np.minimum(i, max(len(nodes['gid']) - 1, 0))
            ok = (x >= 0) & (nodes['gid'][i] == x) if len(nodes['gid']) else np.zeros(x.shape, np.bool_)
            return np.where(ok, i, -1)

        p_own = np.concatenate([to_index(o) for o in own_] + [to_index(s_own)])
        p_nb = np.concatenate([to_index(x) for x in nb_] + [to_index(s_nb)])
        p_lab = np.concatenate(lab_ + [s_lab])
        p_steep = np.concatenate(st_ + [s_steep])
        out = reduce_final(nodes, p_gid, p_z, p_own, p_ptr, p_nb, p_lab, p_steep)
        jr = dict(out['records'])
        jr['weak'] = jr.pop('contested')
        recs.append(jr)
        fwd = out['fwd']
    keys = ('top', 'col', 'hz', 'cz', 'far', 'border', 'weak')
    rec = {k: np.concatenate([r[k] for r in recs]) for k in keys}
    # the labels each region left at its open edges, and the join's own, on to the tops they lead to
    none = np.empty(0, np.int64)
    key = np.concatenate([fwd.get('key', none), fwd.get('wkey', none)])
    val = np.concatenate([fwd.get('val', none), fwd.get('wval', none)])
    weak = np.concatenate([np.zeros(len(fwd.get('key', none)), np.bool_), np.ones(len(fwd.get('wkey', none)), np.bool_)])
    srt = np.argsort(key)
    rec['far'], hit = resolve_weak(rec['far'], key[srt], val[srt], weak[srt])
    rec['weak'] = rec['weak'] | hit
    srt = np.argsort(rec['top'])
    return {k: v[srt] for k, v in rec.items()}, dict(forward=int(len(key)))


def _gather(records, fwds):
    """ Every block's settled tops as one record, sorted by top, each label across a col
    resolved through the forwarding to the top it leads to; and how many were forwarded. """
    keys = ('top', 'col', 'hz', 'cz', 'far', 'border', 'contested')
    if not records:
        records = [dict(top=np.empty(0, np.int64), col=np.empty(0, np.int64), hz=np.empty(0, np.float32),
                        cz=np.empty(0, np.float32), far=np.empty(0, np.int64), border=np.empty(0, np.bool_),
                        contested=np.empty(0, np.bool_))]
    rec = {k: np.concatenate([r[k] for r in records]) for k in keys}
    cat = lambda name: np.concatenate([f[name] for f in fwds if name in f] or [np.empty(0, np.int64)])
    key, wkey = cat('key'), cat('wkey')
    weak = np.concatenate([np.zeros(len(key), np.bool_), np.ones(len(wkey), np.bool_)])
    key, val = np.concatenate([key, wkey]), np.concatenate([cat('val'), cat('wval')])
    srt = np.argsort(key)
    key, val, weak = key[srt], val[srt], weak[srt]
    rec['far'], rec['weak'] = resolve_weak(rec['far'], key, val, weak)
    rec['weak'] |= rec.pop('contested')
    srt = np.argsort(rec['top'])
    return {k: v[srt] for k, v in rec.items()}, int(len(key))


def _gather_store(st, hashes, tile, W, tile_stats, log=None, cache_bytes=8 << 30):
    """
    `_gather` over the blocks kept in `st` (`hashes[level][(bi, bj)]`), without holding every block's
    forwarding at once: a run's forwarding can be billions of entries (ground full of holes, as the
    Netherlands' ditches and buildings, forwards weakly nearly every lesser top). A forwarding key is a
    cell of the block that wrote it, so a label is looked for only in the tile that holds its cell and
    that tile's blocks above it, each block's tables loaded when a label needs them (`cache_bytes` of
    them kept). The records are read first, each block's statistics with them (`tile_stats`, level 0).
    """
    from collections import OrderedDict
    keys = ('top', 'col', 'hz', 'cz', 'far', 'border', 'contested')
    records, nfwd = [], 0
    for level, hs in enumerate(hashes):
        for h in hs.values():
            r = st.rec(h)
            if r is None:
                continue
            records.append(r['records'])
            nfwd += sum(len(r['fwd'][k]) for k in ('key', 'wkey') if k in r['fwd'])
            if level == 0:
                tile_stats.append(r['stats'])
    if not records:
        records = [dict(top=np.empty(0, np.int64), col=np.empty(0, np.int64), hz=np.empty(0, np.float32),
                        cz=np.empty(0, np.float32), far=np.empty(0, np.int64), border=np.empty(0, np.bool_),
                        contested=np.empty(0, np.bool_))]
    rec = {k: np.concatenate([r[k] for r in records]) for k in keys}
    del records
    if log:
        log(f'{len(rec["top"])} tops, {nfwd} forwards in the blocks: resolving')

    cache, held = OrderedDict(), [0]
    none = np.empty(0, np.int64)

    def table(h):
        if h in cache:
            cache.move_to_end(h)
            return cache[h]
        r = st.rec(h)
        f = r['fwd'] if r is not None else {}
        k = np.concatenate([f.get('key', none), f.get('wkey', none)])
        v = np.concatenate([f.get('val', none), f.get('wval', none)])
        w = np.concatenate([np.zeros(len(f.get('key', none)), np.bool_), np.ones(len(f.get('wkey', none)), np.bool_)])
        s = np.argsort(k, kind='stable')
        t = cache[h] = (k[s], v[s], w[s])
        held[0] += sum(a.nbytes for a in t)
        while held[0] > cache_bytes and len(cache) > 1:
            _, old = cache.popitem(last=False)
            held[0] -= sum(a.nbytes for a in old)
        return t

    out, hit = _resolve_store(table, hashes, tile, W, rec['far'], nfwd, log)
    rec['far'], rec['weak'] = out, hit | rec.pop('contested')
    srt = np.argsort(rec['top'])
    return {k: v[srt] for k, v in rec.items()}, nfwd


def _resolve_store(table, hashes, tile, W, far, nfwd, log=None):
    """
    Follows each label of `far` through the blocks' forwarding (`table(h)`: a block's keys sorted, their
    values, weak flags) to its end: in the tile holding its cell, else in that tile's blocks above it, level
    by level; found, on from the new label's tile. Returns the ends and whether any step was weak.

    Block by block, not label by label: the labels waiting at a block are looked up together, and in a tile
    followed on while they stay in it, so each block's table is loaded about once a sweep however long the
    chains are (round by round, a chain of a thousand steps loaded the tables of a thousand rounds).
    """
    depth = len(hashes) - 1
    out = far.copy()
    hit = np.zeros(len(out), np.bool_)
    pend = [dict() for _ in hashes]          # level -> (bi, bj) -> [arrays of indices into out]

    def push(level, idx):
        if not len(idx):
            return
        r, c = np.divmod(out[idx], W)
        size = tile << level
        bi, bj = r // size, c // size
        order = np.lexsort((bj, bi))
        idx, bi, bj = idx[order], bi[order], bj[order]
        cut = np.flatnonzero(np.diff(bi) | np.diff(bj)) + 1
        for grp, i, j in zip(np.split(idx, cut), bi[np.r_[0, cut]], bj[np.r_[0, cut]]):
            pend[level].setdefault((int(i), int(j)), []).append(grp)

    push(0, np.flatnonzero(out >= 0))
    steps = sweeps = loads = 0
    while any(pend):
        sweeps += 1
        for level in range(depth + 1):
            for key in sorted(pend[level]):
                idx = np.concatenate(pend[level].pop(key))
                h = hashes[level].get(key)
                if h is None:
                    if level < depth:
                        push(level + 1, idx)
                    continue
                k, v, w = table(h)
                loads += 1
                if not len(k):
                    if level < depth:
                        push(level + 1, idx)
                    continue
                local = 0
                while len(idx):
                    x = out[idx]
                    i = np.minimum(np.searchsorted(k, x), len(k) - 1)
                    found = k[i] == x
                    if level < depth:
                        push(level + 1, idx[~found])
                    idx, i = idx[found], i[found]
                    out[idx] = v[i]
                    hit[idx] |= w[i]
                    steps += len(idx)
                    if steps > nfwd + len(out):
                        raise ValueError('a cycle in the forwarding')
                    idx = idx[out[idx] >= 0]
                    if level:                       # a merged block: on from the new label's tile
                        push(0, idx)
                        break
                    r, c = np.divmod(out[idx], W)
                    here = (r // tile == key[0]) & (c // tile == key[1])
                    push(0, idx[~here])
                    idx = idx[here]
                    local += 1
                    if local > len(k) + 1:
                        raise ValueError('a cycle in the forwarding')
        if log and not sweeps & (sweeps - 1):     # sweeps 1, 2, 4, 8, …
            log(f'sweep {sweeps}: {sum(len(g) for p in pend for gs in p.values() for g in gs)} labels on, '
                f'{loads} tables loaded, {steps} steps')
    if log:
        log(f'resolved in {sweeps} sweeps, {loads} tables loaded')
    return out, hit


# ------------------------------------------------------------------ kept blocks: runs that grow

class Store:
    """
    `run_store`'s blocks, each named by a hash of everything that decides it: a tile's of the
    engine's code, the grid, the threshold, its place and the reader's fingerprint of its data; a
    merged block's of its children's hashes. A block whose hash is here is not computed again,
    so a run with more data (another country, a bigger box) floods only the tiles the new data
    reaches and merges only the blocks above them. Two files a block, zlib-compressed pickles:
    `.blk`, what is left open, which its parent merges; `.rec`, its settled tops, forwarding and
    statistics. Each is written to a temporary name and renamed, the `.rec` last: a block is
    either here whole or not at all, so a run cut off anywhere resumes. `runs/` holds each run's
    list of the blocks it used (`gc` keeps those and deletes the rest).
    """

    def __init__(self, root):
        self.root = root
        os.makedirs(root, exist_ok=True)

    def _path(self, h, kind):
        return os.path.join(self.root, h[:2], f'{h}.{kind}')

    def has(self, h):
        return os.path.exists(self._path(h, 'rec'))

    def _write(self, h, kind, obj):
        import pickle
        import zlib
        path = self._path(h, kind)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f'{path}.{os.getpid()}.tmp'
        with open(tmp, 'wb') as f:
            f.write(zlib.compress(pickle.dumps(obj, protocol=5), 1))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def _read(self, h, kind):
        import pickle
        import zlib
        with open(self._path(h, kind), 'rb') as f:
            return pickle.loads(zlib.decompress(f.read()))

    def save(self, h, block, keep_open=True):
        """ `block` None: no data. `keep_open` False for the root, which nothing merges. """
        if keep_open:
            self._write(h, 'blk', None if block is None else {k: block[k] for k in ('nodes', 'passes', 'ring', 'bounds', 'join')
                                                                 if k in block})
        self._write(h, 'rec', None if block is None else dict(records=block['records'], fwd=block['fwd'],
                                                               stats=block.get('stats')))

    def block(self, h):
        return self._read(h, 'blk')

    def rec(self, h):
        return self._read(h, 'rec')

    def record_run(self, name, info, hashes):
        os.makedirs(os.path.join(self.root, 'runs'), exist_ok=True)
        path = os.path.join(self.root, 'runs', f'{name}.json')
        with open(path + '.tmp', 'w') as f:
            json.dump(dict(info, blocks=sorted(hashes)), f)
        os.replace(path + '.tmp', path)

    def gc(self, dry_run=True):
        """ Blocks no recorded run uses: (count, bytes), deleted unless `dry_run`. """
        keep = set()
        runs = os.path.join(self.root, 'runs')
        for n in os.listdir(runs) if os.path.isdir(runs) else ():
            if n.endswith('.json'):
                keep.update(json.load(open(os.path.join(runs, n)))['blocks'])
        count = size = 0
        for d in os.listdir(self.root):
            if len(d) != 2 or not os.path.isdir(os.path.join(self.root, d)):
                continue
            for n in os.listdir(os.path.join(self.root, d)):
                if n.split('.')[0] not in keep:
                    p = os.path.join(self.root, d, n)
                    count += 1
                    size += os.path.getsize(p)
                    if not dry_run:
                        os.remove(p)
        return count, size


def engine_fingerprint():
    """ The engine's code that decides a tile, hashed into every block's name: a change makes every kept block
    stale. The code only merges run is `merge_fingerprint`'s. """
    import hashlib
    import inspect
    fs = (label_tile, tile_passes, fragile_labels, reduce_core, edge_times, representatives, resolve, keep_passes, pass_order,
          is_edge, in_ring, reduce_block, flood_tile, _above, _find, _store_tile_job, _ring_mask, resolve_table,
          remap_keep, climb_labels, tile_nodes, ring_cells)
    parts = [inspect.getsource(getattr(f, 'py_func', f)) for f in fs] + [f'PASS_SLOTS = {PASS_SLOTS}']
    return hashlib.sha256('\n'.join(parts).encode()).hexdigest()[:16]


def merge_fingerprint():
    """ The code only merges run, hashed into the merged blocks' names and not the tiles': a change to it merges
    again (minutes) without flooding a tile again (hours). Until 2026-12-02 it was in `engine_fingerprint`; the
    tiles kept then were given their new names as hard links (products/alps-de-nl-2026-12-01/rekey.py). """
    import hashlib
    import inspect
    fs = (merge, seam_passes, _store_merge_job)
    return hashlib.sha256('\n'.join(inspect.getsource(getattr(f, 'py_func', f)) for f in fs).encode()).hexdigest()[:16]


#: the eight neighbours of a tile, in the order of the mask `run_store` hands a tile
NEIGHBOURS = tuple((dy, dx) for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dy or dx)


def _ring_mask(zp, b, halo, mask):
    """ The cells of the ring around a tile that lie in tiles not flooded become no data. """
    t, bot = b[0] - halo[0], halo[1] - b[1]
    l, rgt = b[2] - halo[2], halo[3] - b[3]
    h, w = b[1] - b[0], b[3] - b[2]
    rows = {-1: slice(0, t), 0: slice(t, t + h), 1: slice(t + h, t + h + bot)}
    cols = {-1: slice(0, l), 0: slice(l, l + w), 1: slice(l + w, l + w + rgt)}
    for (dy, dx), m in zip(NEIGHBOURS, mask):
        if m == '0':            # the other region's cells stay its own: open edges until the join
            v = zp[rows[dy], cols[dx]]
            zp[rows[dy], cols[dx]] = np.where(v == JOIN, JOIN, NO_DATA)
    return zp


def _store_tile_job(args):
    b, W, H, thr, top, h, root, mask, keep = args
    halo = (max(b[0] - 1, 0), min(b[1] + 1, H), max(b[2] - 1, 0), min(b[3] + 1, W))
    zp, jp = read_tile(_READ, b, W, H)
    zp = _ring_mask(np.array(zp, dtype=np.float32), b, halo, mask)
    t, l = b[0] - halo[0], b[2] - halo[2]
    if not (zp[t:t + b[1] - b[0], l:l + b[3] - b[2]] > NO_DATA).any():
        Store(root).save(h, None, keep)
        return None
    o = flood_tile(zp, b, W, H, thr, top_level=top, join_pad=jp)
    Store(root).save(h, o, keep)
    return o['stats']


def _store_merge_job(args):
    b, kids, W, H, thr, top, h, root, keep = args
    st = Store(root)
    blocks = [k for k in (st.block(c) for c in kids) if k is not None]
    if not blocks:
        st.save(h, None, keep)
        return None
    m = merge(blocks, b, W, H, thr, top_level=top)
    st.save(h, m, keep)
    return m['stats']


def run_store(read, fingerprint, store, H, W, tile, thr=THRESHOLD, tiles=None, salt='', log=None, jobs=1,
              name=None, keep=False):
    """
    `run`, every tile and merged block kept in `store` (a `Store` or its folder) under a hash of
    what decides it: what is there already is not computed again. The blocks are the ones `run`
    has, merged the same way, so the result is the same; merges of one level go in parallel.

    `fingerprint(r0, r1, c0, c1)`: for the window `read` is asked for, a string that changes
    whenever what `read` gives there could (its files, their sizes and times), None where it
    gives no data at all. `tiles`: the (bi, bj) to flood, all by default; the rest are no data,
    and so are the cells of the ring around a tile that fall in them. `salt`: what else decides
    what `read` gives (its code, its settings). `name`: the run, recorded in the store's `runs/`.

    A top in the result is settled — the data proves its key col — unless it is flagged
    `border`: its ground reached the edge of the data before its col, and beyond that edge a
    higher col may turn up. `walk_settled` says which parents are proven.

    `keep`: for `join`, as `run(..., keep=True)`: the root's open block is stored too (its hash says so).
    """
    import hashlib
    st = store if isinstance(store, Store) else Store(store)
    ti, tj = -(-H // tile), -(-W // tile)
    depth = 0
    while (-(-H // (tile << depth)), -(-W // (tile << depth))) != (1, 1):
        depth += 1
    top = depth == 0
    sel = set(tiles) if tiles is not None else {(i, j) for i in range(ti) for j in range(tj)}
    base = f'{engine_fingerprint()}|{salt}|{H}|{W}|{tile}|{float(thr)!r}'
    mbase = merge_fingerprint()
    sha = lambda s: hashlib.sha256(s.encode()).hexdigest()[:32]

    def bounds(level, k):
        size = tile << level
        return (k[0] * size, min((k[0] + 1) * size, H), k[1] * size, min((k[1] + 1) * size, W))

    def morton(k):
        code = 0
        for bit in range(32):
            code |= ((k[0] >> bit) & 1) << (2 * bit + 1) | ((k[1] >> bit) & 1) << (2 * bit)
        return code

    t0 = time.time()
    hashes = [dict() for _ in range(depth + 1)]
    masks = {}
    keys = sorted(sel, key=morton)
    bar = None
    if log:
        from tqdm import tqdm
        bar = tqdm(keys, unit='tile', desc='fingerprints', file=sys.stdout, dynamic_ncols=True, mininterval=1)
    for k in bar if bar is not None else keys:
        b = bounds(0, k)
        fp = fingerprint(max(b[0] - 1, 0), min(b[1] + 1, H), max(b[2] - 1, 0), min(b[3] + 1, W))
        if fp is None:
            continue
        masks[k] = ''.join('1' if (k[0] + dy, k[1] + dx) in sel else '0' for dy, dx in NEIGHBOURS)
        hashes[0][k] = sha(f'T|{base}|{k}|{masks[k]}|{fp}' + ('|open' if keep and top else ''))
    children = [dict() for _ in range(depth + 1)]
    for level in range(1, depth + 1):
        groups = {}
        for k, h in hashes[level - 1].items():
            groups.setdefault((k[0] // 2, k[1] // 2), []).append((k, h))
        for p, kids in groups.items():
            kids.sort()
            children[level][p] = [h for _, h in kids]
            hashes[level][p] = sha(f'B|{base}|{mbase}|{level}|{p}|' + ' '.join(f'{k}:{h}' for k, h in kids)
                                   + ('|open' if keep and level == depth else ''))
    stats = dict(tiles=[], levels=[], selected=len(sel), with_data=len(hashes[0]))
    todo = [k for k in keys if k in hashes[0] and not st.has(hashes[0][k])]
    stats['flooded'] = len(todo)
    if log:
        log(f'{len(sel)} tiles, {len(hashes[0])} with data: {len(todo)} to flood, '
            f'{len(hashes[0]) - len(todo)} kept already')

    global _READ
    _READ = read
    pool = None
    if jobs > 1:
        import multiprocessing
        pool = multiprocessing.get_context('fork').Pool(jobs)

    def each(fn, args):
        if pool:
            yield from pool.imap_unordered(fn, args, chunksize=1)
        else:
            for x in args:
                yield fn(x)

    try:
        args = [(bounds(0, k), W, H, thr, top, hashes[0][k], st.root, masks[k], keep or not top) for k in todo]
        if log:
            from tqdm import tqdm
            bar = tqdm(total=len(args), unit='tile', file=sys.stdout, mininterval=0, smoothing=0.05,
                       dynamic_ncols=True)
        tops = 0
        for o in each(_store_tile_job, args):
            if o is not None:
                tops += o['tops']
            if log:
                bar.set_postfix_str(f'{tops} tops', refresh=False)
                bar.update(1)
        if log:
            bar.close()
        stats['tile_seconds'] = time.time() - t0
        for level in range(1, depth + 1):
            t1 = time.time()
            work = [(bounds(level, p), children[level][p], W, H, thr, level == depth, h, st.root, keep or level < depth)
                    for p, h in sorted(hashes[level].items(), key=lambda x: morton(x[0])) if not st.has(h)]
            lv = dict(level=level, blocks=len(hashes[level]), merged=len(work), nodes=0, passes=0, seam=0)
            for o in each(_store_merge_job, work):
                if o is not None:
                    for k in ('nodes', 'passes', 'seam'):
                        lv[k] += o[k]
            lv['seconds'] = round(time.time() - t1, 2)
            stats['levels'].append(lv)
            if log:
                log(f'level {level}: {lv}')
    finally:
        if pool:
            pool.close()
            pool.join()

    rec, stats['forward'] = _gather_store(st, hashes, tile, W, stats['tiles'], log)
    if name:
        st.record_run(name, dict(H=H, W=W, tile=tile, threshold=thr, salt=salt, time=time.strftime('%Y-%m-%d %H:%M')),
                      [h for lv in hashes for h in lv.values()])
    if keep:
        root = next(iter(hashes[depth].values()), None)
        block = st.block(root) if root is not None else None
        return dict(rec=rec, block=block, W=W, H=H), stats
    return rec, stats


@njit(cache=True)
def walk(tops, col, hz, cz, far):
    """
    Each top's parent: across its key col and on across each lesser top's, to the first more
    prominent one. Returns the parents (gid, -1 none) and the pairs walked past at equal
    prominence.
    """
    n = len(tops)
    prom = np.where(col >= 0, hz - cz, hz)
    out = np.full(n, -1, np.int64)
    tie_a = np.empty(0, np.int64)
    tie_b = np.empty(0, np.int64)
    ta = []
    tb = []
    for s in range(n):
        p = far[s]
        for _ in range(n + 1):           # each step reaches another top
            if p < 0:
                break
            i = np.searchsorted(tops, p)
            if i >= n or tops[i] != p:       # cannot happen: every label resolves to a settled top
                p = -2
                break
            if prom[i] > prom[s]:
                break
            if prom[i] == prom[s]:
                ta.append(tops[s])
                tb.append(p)
            p = far[i]
        else:
            raise ValueError('a cycle in the walk')
        out[s] = p
    if len(ta):
        tie_a = np.array(ta)
        tie_b = np.array(tb)
    return out, tie_a, tie_b


@njit(cache=True)
def resolve_weak(labels, keys, vals, weak):
    """ `resolve`, and whether each label went through a weak forward on the way. """
    out = labels.copy()
    hit = np.zeros(len(out), np.bool_)
    for i in range(len(out)):
        x = out[i]
        for _ in range(len(keys) + 1):      # a chain passes each key at most once
            if x < 0:
                break
            j = np.searchsorted(keys, x)
            if j < len(keys) and keys[j] == x:
                hit[i] |= weak[j]
                x = vals[j]
            else:
                break
        else:
            raise ValueError('a cycle in the forwarding')
        out[i] = x
    return out, hit


@njit(cache=True)
def walk_settled(tops, col, hz, cz, far, border, weak):
    """
    Whether each top's parent, as `walk` finds it, is proven by the data: the top is settled and
    so is every top the walk passes, the parent included. A top flagged `border` (its ground
    reached the edge of the data before its col) may yet get a higher col from beyond the edge,
    and with it a lower prominence and another way on; a walk through one may end elsewhere
    once the data reaches further. So may a walk on from a top across its col whose way there
    went through a lesser top unsettled in the same way (`weak`, from `_gather`).
    """
    n = len(tops)
    prom = np.where(col >= 0, hz - cz, hz)
    out = np.zeros(n, np.bool_)
    for s in range(n):
        ok = not border[s] and not weak[s]
        p = far[s]
        for _ in range(n + 1):           # each step reaches another top
            if not ok or p < 0:
                break
            i = np.searchsorted(tops, p)
            if i >= n or tops[i] != p or border[i]:
                ok = False
                break
            if prom[i] > prom[s]:
                break
            if weak[i]:
                ok = False
                break
            p = far[i]
        else:
            raise ValueError('a cycle in the walk')
        out[s] = ok
    return out


def walk_line(tops, col, hz, cz, far, cutoff):
    """
    Each top's line parent (Helman): across its key col and on across each top passed, to the
    first top strictly higher (by height, a tie by the smaller gid) of prominence at least
    `cutoff`. The records hold only the tops of at least the threshold, the lesser ones
    already passed on to whatever is across their cols, so `cutoff` below the threshold is
    the threshold. -1 for none (an island high point).
    """
    n = len(tops)
    prom = np.where(col >= 0, hz - cz, hz)
    out = np.full(n, -1, np.int64)
    for s in range(n):
        p = far[s]
        for _ in range(1 << 30):
            if p < 0:
                break
            i = np.searchsorted(tops, p)
            if i >= n or tops[i] != p:       # cannot happen: every label resolves to a settled top
                p = -2
                break
            if (hz[i] > hz[s] or (hz[i] == hz[s] and tops[i] < tops[s])) and prom[i] >= cutoff:
                break
            p = far[i]
        out[s] = p
    return out


# ------------------------------------------------------------------ the reference

def reference(z2d, thr=THRESHOLD, line_cutoffs=()):
    """
    `tiled.flood_core` in one piece and `tiled.walk_parents`: deaths and parents of P >= thr,
    and with `line_cutoffs` their line parents at each (`tiled.walk_line_parents`).
    """
    from tiled import flood_core, walk_line_parents, walk_parents
    h, w = z2d.shape
    z = np.ascontiguousarray(z2d, dtype=np.float32).ravel()
    gid = np.arange(len(z), dtype=np.int64)
    order = np.argsort(-z, kind='stable')
    d_top, d_col, d_isle, d_far, *_ = flood_core(order, z, gid, np.zeros(len(z), np.bool_),
                                                 np.empty(1, np.int64), np.empty(1, np.int64), w, h)
    srt = np.argsort(d_top)
    d_top, d_col, d_isle, d_far = d_top[srt], d_col[srt], d_isle[srt], d_far[srt]
    hz = z[d_top]
    cz = np.where(d_col >= 0, z[np.maximum(d_col, 0)], np.nan).astype(np.float32)
    prom = np.where(d_col >= 0, hz - cz, hz)
    sel = np.flatnonzero(prom >= thr)
    parents = walk_parents(z.reshape(h, w), h, w, d_top, d_col, d_isle, hz, cz, d_far, d_top[sel])
    line = {c: walk_line_parents(z.reshape(h, w), h, w, d_top, d_col, d_isle, hz, cz, d_far, d_top[sel], c)
            for c in line_cutoffs}
    return dict(top=d_top[sel], col=d_col[sel], hz=hz[sel], cz=cz[sel], parent=parents, line=line,
                all=len(d_top))


# ------------------------------------------------------------------ a window of DMR 5.0

def window(center, size, tile, thr, out, check):
    import rasterio
    from pyproj import Transformer
    from rasterio.windows import Window
    from prominence import SOURCE
    lat, lon = center
    with rasterio.open(SOURCE) as d:
        x, y = Transformer.from_crs('EPSG:4326', d.crs, always_xy=True).transform(lon, lat)
        row, colm = d.index(x, y)
        r0, c0 = row - size // 2, colm - size // 2
        z = heights(d, d.read(1, window=Window(c0, r0, size, size), boundless=True, fill_value=d.nodata))
        transform = d.window_transform(Window(c0, r0, size, size))
        crs = d.crs
    z[np.isnan(z)] = NO_DATA
    H, W = z.shape
    print(f'window {H}×{W} at row {r0}, col {c0}; no data: {(z <= NO_DATA).sum()} cells', flush=True)
    t0 = time.time()
    rec, stats = run(lambda a, b, c, e: z[a:b, c:e], H, W, tile, thr, log=lambda s: print(s, flush=True))
    t_run = time.time() - t0
    parents, ta, tb = walk(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'])
    t_walk = time.time() - t0 - t_run
    tiles = stats['tiles']
    summary = dict(cells=H * W, km2=H * W / 1e6, tile=tile, tops=sum(t['tops'] for t in tiles),
                   edge_nodes=sum(t['edge_nodes'] for t in tiles), tile_passes=sum(t['passes'] for t in tiles),
                   p_thr=len(rec['top']), forward=stats['forward'], levels=stats['levels'],
                   tile_seconds=round(stats['tile_seconds'], 1), seconds=round(t_run, 1), walk_seconds=round(t_walk, 2),
                   ties=len(ta), border=int(rec['border'].sum()),
                   max_rss_gb=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6, 2))
    print(json.dumps(summary, indent=1), flush=True)
    to_ll = Transformer.from_crs(crs, 'EPSG:4326', always_xy=True)

    def ll(g):
        r, c = divmod(int(g), W)
        xx, yy = transform * (c + 0.5, r + 0.5)
        lo, la = to_ll.transform(xx, yy)
        return [round(la, 6), round(lo, 6)]

    prom = np.where(rec['col'] >= 0, rec['hz'] - rec['cz'], rec['hz'])
    res = []
    for i in range(len(rec['top'])):
        r = dict(top=ll(rec['top'][i]), h=round(float(rec['hz'][i]), 2), prom=round(float(prom[i]), 2),
                 border=bool(rec['border'][i]))
        if rec['col'][i] >= 0:
            r.update(col=ll(rec['col'][i]), col_h=round(float(rec['cz'][i]), 2))
        if parents[i] >= 0:
            r['parent'] = ll(parents[i])
        res.append(r)
    ties = [[ll(a), ll(b)] for a, b in zip(ta, tb)]
    json.dump(dict(summary=summary, summits=res, ties=ties), open(out, 'w'), indent=0)
    print(f'{len(res)} tops of P >= {thr} -> {out}', flush=True)
    if check:
        t1 = time.time()
        ref = reference(z, thr)
        print(f'reference: {ref["all"]} deaths in one piece, {time.time() - t1:.0f}s; '
              f'max RSS {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6:.1f} GB', flush=True)
        report = compare(rec, parents, ref)
        print(json.dumps(report, indent=1), flush=True)


# ------------------------------------------------------------------ DMR 5.0, any part or all of it

_DS = {}


def heights(ds, v, nodata=None):
    """
    Stored values of `ds` as metres, float32, NaN for no data. The integer copies `compact.py`
    writes carry their unit as the GDAL scale and their own nodata, which wins over `nodata`
    (the float originals' no-data value where their file does not declare it).
    """
    v = np.asarray(v)
    if np.issubdtype(v.dtype, np.integer):
        out = v.astype(np.float64) * ds.scales[0] + ds.offsets[0]
        out[v == ds.nodata] = np.nan
        return out.astype(np.float32)
    out = v.astype(np.float32)
    for nd in (ds.nodata, nodata):
        if nd is not None:
            out[out == nd] = np.nan
    out[~np.isfinite(out) | (out > 1e30)] = np.nan
    return out


def dmr5_reader(source, r0, c0):
    """Windows of the raster from (r0, c0), spikes filtered: each forked worker opens its own file."""
    import rasterio
    from rasterio.windows import Window

    def read(a, b, c, e):
        ds = _DS.get(os.getpid()) or _DS.setdefault(os.getpid(), rasterio.open(source))
        # a cell wider all round for the spike filter, then trimmed
        z = heights(ds, ds.read(1, window=Window(c0 + c - 1, r0 + a - 1, e - c + 2, b - a + 2),
                                boundless=True, fill_value=ds.nodata))
        z[np.isnan(z)] = NO_DATA
        z, n = despike(z)
        if n:
            print(f'  {n} spikes in rows {a}-{b}, cols {c}-{e}', flush=True)
        return np.ascontiguousarray(z[1:-1, 1:-1])
    return read


FABDEM = path('fabdem', 'zip', env='TREELINE_FABDEM')
ARC = 3600                     # cells a degree: FABDEM (and Copernicus GLO-30) at 1″


#: The 1″ model `world` reads (and `burn_match.py` checks against): GEDTM30 v1.2 (OpenGeoHub, CC BY 4.0) from the
#: tiles `gedtm30.py fetch` wrote, laid out as FABDEM's; TREELINE_MODEL=fabdem for FABDEM (non-commercial: dropped,
#: its download deleted 2026-11-27).
MODEL = os.environ.get('TREELINE_MODEL', 'gedtm30')


def model_tile(lat, lon):
    """ The path of the world model's 1° tile whose south-west corner is (lat, lon): see MODEL. """
    if MODEL == 'gedtm30':
        from gedtm30 import tile_path
        return tile_path(lat, lon)
    return fabdem_tile(lat, lon)


def read_model(path):
    """ A model tile as float32 metres, NaN where it has no data: applies the file's scale (GEDTM30 is kept
    in integer centimetres) and its no-data value, so a reader never sees raw centimetres. """
    import rasterio
    with rasterio.open(path) as d:
        m = d.read(1, masked=True)
        scale, offset = float(d.scales[0] or 1.0), float(d.offsets[0] or 0.0)
    return np.where(np.ma.getmaskarray(m), np.nan, m.data.astype(np.float64) * scale + offset).astype(np.float32)


def model_name():
    if MODEL == 'gedtm30':
        from gedtm30 import SOURCE
        return SOURCE
    return 'FABDEM V1-2'


def fabdem_tile(lat, lon):
    """The GDAL path of FABDEM's 1° tile whose south-west corner is (lat, lon), read in its zip."""
    ns = lambda v, w: f'{"N" if v >= 0 else "S"}{abs(v):0{w}d}'
    ew = lambda v: f'{"E" if v >= 0 else "W"}{abs(v):03d}'
    zlat, zlon = lat // 10 * 10, lon // 10 * 10
    zipname = f'{ns(zlat, 2)}{ew(zlon)}-{ns(zlat + 10, 2)}{ew(zlon + 10)}_FABDEM_V1-2.zip'
    return f'/vsizip/{FABDEM}/{zipname}/{ns(lat, 2)}{ew(lon)}_FABDEM_V1-2.tif'


def fabdem_reader(north, west):
    """
    Windows of a 1″ grid whose cell (0, 0) is centred at (north, west), from FABDEM's 1° tiles
    (pixel centres on whole arcseconds; a tile's first row is its north edge). The sea is 0
    there, and no data (NO_DATA) to the engine, as is a tile FABDEM does not have.
    """
    import rasterio

    def read(a, b, c, e):
        z = np.full((b - a, e - c), NO_DATA, np.float32)
        for ty in range(a // ARC, (b - 1) // ARC + 1):
            for tx in range(c // ARC, (e - 1) // ARC + 1):
                lat, lon = north - ty - 1, west + tx
                path = fabdem_tile(lat, lon)
                cache = _DS.setdefault(os.getpid(), {})
                if path not in cache and len(cache) >= 9:     # a window touches at most 4 tiles
                    cache.pop(next(iter(cache)))
                if path not in cache:
                    try:
                        cache[path] = rasterio.open(path).read(1)
                    except rasterio.errors.RasterioIOError:
                        cache[path] = None
                t = cache[path]
                if t is None:
                    continue
                r0, r1 = max(a, ty * ARC), min(b, (ty + 1) * ARC)
                c0, c1 = max(c, tx * ARC), min(e, (tx + 1) * ARC)
                z[r0 - a:r1 - a, c0 - c:c1 - c] = t[r0 - ty * ARC:r1 - ty * ARC, c0 - tx * ARC:c1 - tx * ARC]
        z[~np.isfinite(z) | (z <= 0)] = NO_DATA
        return z
    return read


COPERNICUS = path('copernicus', env='TREELINE_COPERNICUS')
#: GLO-90 (3″) for the few land tiles GLO-30 withholds (Armenia, Azerbaijan): coarser, but
#: without it the Caucasus has a hole that cuts the routes through it.
GLO90 = path('glo90', env='TREELINE_GLO90')
#: Added to every land cell, so that land below sea level (the Dead Sea, -430 m) stays above zero and an
#: island's prominence (its height) counts from the ocean; the ocean is no data. Taken off again in the output.
LIFT = 1000.0
#: Known summits burned in: {(lat0, lon0) of the 1° tile: [(row, col, height)]}, see `load_burns`.
_BURN = {}


def load_burns(path):
    """
    Surveyed summit heights to write into the world grid before flooding (`burn_match.py`):
    each raises the cell at its position to its height where the model reads lower, so that
    a sharp summit the 30 m model smooths away keeps its place among its neighbours.
    """
    burns = {}
    for b in json.load(open(path))['burns']:
        lat, lon = b['at']
        gr, gc = round((90 - lat) * ARC), round((lon + 180) * ARC)
        lat0, lon0 = 90 - gr // ARC - 1, gc // ARC - 180
        burns.setdefault((lat0, (lon0 + 180) % 360 - 180), []).append((gr % ARC, gc % ARC, float(b['elev'])))
    return burns


def _glo_name(lat, lon, layer):
    stem = (f'Copernicus_DSM_COG_10_{"N" if lat >= 0 else "S"}{abs(lat):02d}_00_'
            f'{"E" if lon >= 0 else "W"}{abs(lon):03d}_00')
    return (os.path.join(COPERNICUS, f'{stem}_DEM.tif') if layer == 'DEM'
            else os.path.join(COPERNICUS, 'aux', f'{stem}_{layer}.tif'))


def _glo90_name(lat, lon, layer):
    stem = (f'Copernicus_DSM_COG_30_{"N" if lat >= 0 else "S"}{abs(lat):02d}_00_'
            f'{"E" if lon >= 0 else "W"}{abs(lon):03d}_00')
    return (os.path.join(GLO90, f'{stem}_DEM.tif') if layer == 'DEM'
            else os.path.join(GLO90, 'aux', f'{stem}_{layer}.tif'))


def _from_90(t):
    """A 3″ tile repeated out to 1″, both ways (east–west first if stored coarser still)."""
    t = t[:, (np.arange(ARC // 3) * t.shape[1]) // (ARC // 3)] if t.shape[1] != ARC // 3 else t
    return np.repeat(np.repeat(t, 3, axis=0), 3, axis=1)


def _to_arc(t):
    """A tile stored coarser east-west (north of 50°) repeated out to 1″."""
    return t if t.shape[1] == ARC else t[:, (np.arange(ARC) * t.shape[1]) // ARC]


def land(lat, lon):
    """ Whether Copernicus GLO-30 has the 1° tile (land, not open ocean): its water-body mask, kept as the
    one Copernicus layer still on disk (the heights, a surface model with the canopy, went 2026-11-27). """
    return os.path.exists(_glo_name(lat, lon, 'WBM'))


def world_tile(lat, lon):
    """
    The 1° tile whose south-west corner is (lat, lon) as the engine is to read it: MODEL's (GEDTM30, which has
    every tile Copernicus GLO-30 has; where GLO-30 withholds one, GLO-90 at 3″); the ocean (Copernicus's
    water-body mask, class 1) no data, every other cell lifted by LIFT, lakes and rivers included, so
    that a canal joins what it joins. None where Copernicus has no tile (the open ocean, and
    the few land tiles it withholds and GLO-90 does not have either): the sea there.
    """
    import rasterio
    lon = (lon + 180) % 360 - 180
    coarse = not land(lat, lon)
    if coarse and not os.path.exists(_glo90_name(lat, lon, 'DEM')):
        return None
    if coarse:
        z = _from_90(rasterio.open(_glo90_name(lat, lon, 'DEM')).read(1))
    else:
        if MODEL == 'gedtm30' and not os.path.exists(model_tile(lat, lon)):
            raise FileNotFoundError(f'{model_tile(lat, lon)}: fetch it first (gedtm30.py fetch)')
        z = read_model(model_tile(lat, lon))
    z = np.where(np.isfinite(z) & (z > -1000), z + LIFT, NO_DATA).astype(np.float32)
    # The ocean (the water-body mask's class 1) is the sea: final, nothing beyond. A tile without its
    # mask cannot tell the sea from a hole in the heights, and a hole read as the sea would cut the
    # ground it lies in two: refused (2026-12-16; it was skipped, and the ocean read as land).
    wbm = (_from_90(rasterio.open(_glo90_name(lat, lon, 'WBM')).read(1)) if coarse
           else _to_arc(rasterio.open(_glo_name(lat, lon, 'WBM')).read(1)))
    z[wbm == 1] = SEA
    for r, c, h in _BURN.get((lat, lon), ()):
        if z[r, c] > NO_DATA:
            z[r, c] = max(z[r, c], h + LIFT)
    return z


def world_reader(north, west):
    """Windows of the 1″ world grid whose cell (0, 0) is centred at (north, west); see `world_tile`."""

    def read(a, b, c, e):
        z = np.full((b - a, e - c), SEA, np.float32)     # a degree Copernicus has no tile of: open ocean
        cache = _DS.setdefault(os.getpid(), {})
        for ty in range(a // ARC, (b - 1) // ARC + 1):
            for tx in range(c // ARC, (e - 1) // ARC + 1):
                lat, lon = north - ty - 1, west + tx
                if (lat, lon) not in cache:
                    if len(cache) >= 9:            # a window touches at most 4 tiles
                        cache.pop(next(iter(cache)))
                    cache[(lat, lon)] = world_tile(lat, lon)
                t = cache[(lat, lon)]
                if t is None:
                    continue
                r0, r1 = max(a, ty * ARC), min(b, (ty + 1) * ARC)
                c0, c1 = max(c, tx * ARC), min(e, (tx + 1) * ARC)
                z[r0 - a:r1 - a, c0 - c:c1 - c] = t[r0 - ty * ARC:r1 - ty * ARC, c0 - tx * ARC:c1 - tx * ARC]
        return z
    return read


def world(bbox, out, tile=5000, thr=THRESHOLD, jobs=10, line_cutoff=600.0, burn=None):
    """
    Every top of P >= thr within the box S,N,W,E (whole degrees; W may run past 180) of the
    world grid (`world_reader`), as `fabdem` writes it, heights back below the lift (EGM2008).
    """
    global _BURN
    s, n, w, e = bbox
    H, W = (n - s) * ARC, (e - w) * ARC
    _BURN = load_burns(burn) if burn else {}
    print(f'{H} × {W} cells ({H * W / 1e9:.1f} G), tiles of {tile}, {jobs} workers, '
          f'{sum(len(v) for v in _BURN.values())} summits burned in', flush=True)
    t0 = time.time()
    rec, stats = run(world_reader(n, w), H, W, tile, thr, log=lambda m: print(m, flush=True), jobs=jobs,
                     checkpoint=os.path.splitext(out)[0] + '.ckpt')
    par, ta, tb = walk(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'])
    line = walk_line(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'], line_cutoff)
    print(f'{time.time() - t0:.0f} s: {len(rec["top"])} tops of P >= {thr:g}; {len(ta)} ties', flush=True)
    np.savez_compressed(os.path.splitext(out)[0] + '.npz', **{k: v for k, v in rec.items() if isinstance(v, np.ndarray)},
                        north=n, west=w, H=H, W=W, threshold=thr, lift=LIFT)

    def ll(g):
        r, c = divmod(int(g), W)
        return [round(n - r / ARC, 7), round((w + c / ARC + 180) % 360 - 180, 7)]

    island = rec['col'] < 0
    prom = np.where(island, rec['hz'] - LIFT, rec['hz'] - rec['cz'])
    res = []
    for i in range(len(rec['top'])):
        x = dict(top=ll(rec['top'][i]), h=round(float(rec['hz'][i]) - LIFT, 2), prom=round(float(prom[i]), 2),
                 border=bool(rec['border'][i]))
        if not island[i]:
            x.update(col=ll(rec['col'][i]), col_h=round(float(rec['cz'][i]) - LIFT, 2))
        if par[i] >= 0:
            x['parent'] = ll(par[i])
        if line[i] >= 0:
            x['line'] = ll(line[i])
        res.append(x)
    st = {k: v for k, v in stats.items() if k != 'tiles'}
    st.update(tops=sum(t['tops'] for t in stats['tiles']), ties=[[ll(a), ll(b)] for a, b in zip(ta, tb)],
              line_cutoff=line_cutoff, source=f'{model_name()}, Copernicus GLO-30 where it has no tile')
    json.dump(dict(stats=st, summits=res), open(out, 'w'))
    print(f'-> {out}', flush=True)


def fabdem(bbox, out, tile=5000, thr=THRESHOLD, jobs=10, line_cutoff=100.0):
    """
    Every top of P >= thr in FABDEM within the box S,N,W,E (whole degrees), with its key col,
    parent, line parent at `line_cutoff`, and whether its ground reaches the edge of the data
    (the sea included, so on an island that flag says little). Heights EGM2008, as FABDEM's.
    """
    s, n, w, e = bbox
    H, W = (n - s) * ARC, (e - w) * ARC
    print(f'{H} × {W} cells ({H * W / 1e9:.2f} G), tiles of {tile}, {jobs} workers', flush=True)
    t0 = time.time()
    rec, stats = run(fabdem_reader(n, w), H, W, tile, thr, log=lambda m: print(m, flush=True), jobs=jobs,
                     checkpoint=os.path.splitext(out)[0] + '.ckpt')
    par, ta, tb = walk(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'])
    line = walk_line(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'], line_cutoff)
    print(f'{time.time() - t0:.0f} s: {len(rec["top"])} tops of P >= {thr:g}; {len(ta)} ties', flush=True)
    np.savez_compressed(os.path.splitext(out)[0] + '.npz', **{k: v for k, v in rec.items() if isinstance(v, np.ndarray)},
                        north=n, west=w, H=H, W=W, threshold=thr)

    def ll(g):
        r, c = divmod(int(g), W)
        return [round(n - r / ARC, 7), round(w + c / ARC, 7)]

    prom = np.where(rec['col'] >= 0, rec['hz'] - rec['cz'], rec['hz'])
    res = []
    for i in range(len(rec['top'])):
        x = dict(top=ll(rec['top'][i]), h=float(rec['hz'][i]), prom=float(prom[i]), border=bool(rec['border'][i]))
        if rec['col'][i] >= 0:
            x.update(col=ll(rec['col'][i]), col_h=float(rec['cz'][i]))
        if par[i] >= 0:
            x['parent'] = ll(par[i])
        if line[i] >= 0:
            x['line'] = ll(line[i])
        res.append(x)
    st = {k: v for k, v in stats.items() if k != 'tiles'}
    st.update(tops=sum(t['tops'] for t in stats['tiles']), ties=[[ll(a), ll(b)] for a, b in zip(ta, tb)],
              line_cutoff=line_cutoff, source='FABDEM V1-2')
    json.dump(dict(stats=st, summits=res), open(out, 'w'))
    print(f'-> {out}', flush=True)


def raster_reader(path):
    """Windows of one raster, its no data and the sea (z <= 0: a raster says nothing else of where the sea is)
    as the engine's no data."""
    import rasterio
    from rasterio.windows import Window

    def read(a, b, c, e):
        ds = _DS.get(os.getpid()) or _DS.setdefault(os.getpid(), rasterio.open(path))
        z = heights(ds, ds.read(1, window=Window(c, a, e - c, b - a), boundless=True,
                                fill_value=ds.nodata if ds.nodata is not None else 0))
        z[np.isnan(z) | (z <= 0)] = NO_DATA
        return z
    return read


def raster(path, out, crs=None, tile=5000, thr=THRESHOLD, jobs=10, line_cutoff=100.0):
    """
    Every top of P >= thr in one raster of any projection (`crs` overrides the file's own when
    its metadata is wrong), as `fabdem` writes it. Heights as the raster has them.
    """
    import rasterio
    from pyproj import Transformer
    d = rasterio.open(path)
    H, W = d.height, d.width
    back = Transformer.from_crs(crs or d.crs, 'EPSG:4326', always_xy=True)
    print(f'{H} × {W} cells ({H * W / 1e9:.2f} G) of {d.res[0]:g} m, tiles of {tile}, {jobs} workers', flush=True)
    t0 = time.time()
    rec, stats = run(raster_reader(path), H, W, tile, thr, log=lambda m: print(m, flush=True), jobs=jobs,
                     checkpoint=os.path.splitext(out)[0] + '.ckpt')
    par, ta, tb = walk(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'])
    line = walk_line(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'], line_cutoff)
    print(f'{time.time() - t0:.0f} s: {len(rec["top"])} tops of P >= {thr:g}; {len(ta)} ties', flush=True)

    def ll(g):
        r, c = divmod(int(g), W)
        x, y = d.transform * (c + 0.5, r + 0.5)
        lo, la = back.transform(x, y)
        return [round(la, 7), round(lo, 7)]

    prom = np.where(rec['col'] >= 0, rec['hz'] - rec['cz'], rec['hz'])
    res = []
    for i in range(len(rec['top'])):
        x = dict(top=ll(rec['top'][i]), h=round(float(rec['hz'][i]), 2), prom=round(float(prom[i]), 2),
                 border=bool(rec['border'][i]))
        if rec['col'][i] >= 0:
            x.update(col=ll(rec['col'][i]), col_h=round(float(rec['cz'][i]), 2))
        if par[i] >= 0:
            x['parent'] = ll(par[i])
        if line[i] >= 0:
            x['line'] = ll(line[i])
        res.append(x)
    st = {k: v for k, v in stats.items() if k != 'tiles'}
    st.update(tops=sum(t['tops'] for t in stats['tiles']), ties=[[ll(a), ll(b)] for a, b in zip(ta, tb)],
              line_cutoff=line_cutoff, source=os.path.basename(path))
    json.dump(dict(stats=st, summits=res), open(out, 'w'))
    print(f'-> {out}', flush=True)


def dmr5(bbox, out, tile=5000, thr=THRESHOLD, jobs=10, line_cutoff=30.0):
    """
    Every top of P >= thr in DMR 5.0 (all of it, or the box S,N,W,E), with its key col, its
    parent, its line parent at `line_cutoff`, and whether its ground reaches the edge of the
    data (border or window). Heights as the raster has them (ETRS89-h); `catchments_db.py`
    converts them. The records themselves go to OUT.npz beside it, with what places them, so
    that another cutoff or walk needs no new flood.
    """
    import rasterio
    from pyproj import Transformer
    from prominence import SOURCE
    d = rasterio.open(SOURCE)
    if bbox:
        s, n, w, e = bbox
        fw = Transformer.from_crs('EPSG:4326', d.crs, always_xy=True)
        xs, ys = zip(*[fw.transform(lo, la) for la in (s, n) for lo in (w, e)])
        r0, c0 = d.index(min(xs), max(ys))
        r1, c1 = d.index(max(xs), min(ys))
    else:
        r0, c0, r1, c1 = 0, 0, d.height, d.width
    H, W = r1 - r0, c1 - c0
    print(f'{H} × {W} cells ({H * W / 1e9:.1f} G), tiles of {tile}, {jobs} workers', flush=True)
    t0 = time.time()
    rec, stats = run(dmr5_reader(SOURCE, r0, c0), H, W, tile, thr, log=lambda s: print(s, flush=True), jobs=jobs,
                     checkpoint=os.path.splitext(out)[0] + '.ckpt')
    par, ta, tb = walk(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'])
    line = walk_line(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'], line_cutoff)
    print(f'{time.time() - t0:.0f} s: {len(rec["top"])} tops of P >= {thr:g}; {len(ta)} ties', flush=True)
    np.savez_compressed(os.path.splitext(out)[0] + '.npz', **{k: v for k, v in rec.items() if isinstance(v, np.ndarray)},
                        r0=r0, c0=c0, H=H, W=W, transform=np.array(tuple(d.transform)[:6]), crs=str(d.crs),
                        threshold=thr)
    back = Transformer.from_crs(d.crs, 'EPSG:4326', always_xy=True)

    def ll(g):
        r, c = divmod(int(g), W)
        x, y = d.transform * (c0 + c + 0.5, r0 + r + 0.5)
        lo, la = back.transform(x, y)
        return [round(la, 7), round(lo, 7)]

    prom = np.where(rec['col'] >= 0, rec['hz'] - rec['cz'], rec['hz'])
    res = []
    for i in range(len(rec['top'])):
        x = dict(top=ll(rec['top'][i]), h=float(rec['hz'][i]), prom=float(prom[i]), border=bool(rec['border'][i]))
        if rec['col'][i] >= 0:
            x.update(col=ll(rec['col'][i]), col_h=float(rec['cz'][i]))
        if par[i] >= 0:
            x['parent'] = ll(par[i])
        if line[i] >= 0:
            x['line'] = ll(line[i])
        res.append(x)
    st = {k: v for k, v in stats.items() if k != 'tiles'}
    st['line_cutoff'] = line_cutoff
    st.update(tops=sum(t['tops'] for t in stats['tiles']), ties=[[ll(a), ll(b)] for a, b in zip(ta, tb)])
    json.dump(dict(stats=st, summits=res), open(out, 'w'))
    print(f'-> {out}', flush=True)


def compare(rec, parents, ref):
    mine = dict(zip(rec['top'].tolist(), zip(rec['col'].tolist(), parents.tolist())))
    theirs = dict(zip(ref['top'].tolist(), zip(ref['col'].tolist(), ref['parent'].tolist())))
    both = set(mine) & set(theirs)
    return dict(mine=len(mine), reference=len(theirs), both=len(both),
                same_col=sum(mine[k][0] == theirs[k][0] for k in both),
                same_parent=sum(mine[k][1] == theirs[k][1] for k in both),
                only_mine=sorted(set(mine) - set(theirs))[:10], only_reference=sorted(set(theirs) - set(mine))[:10],
                col_differs=[(k, mine[k][0], theirs[k][0]) for k in sorted(both) if mine[k][0] != theirs[k][0]][:10],
                parent_differs=[(k, mine[k][1], theirs[k][1]) for k in sorted(both) if mine[k][1] != theirs[k][1]][:10])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('window', help='a square of DMR 5.0, tiled, against the flood in one piece')
    p.add_argument('--center', required=True, help='LAT,LON')
    p.add_argument('--size', type=int, default=10000, help='cells (metres) a side')
    p.add_argument('--tile', type=int, default=2500)
    p.add_argument('--threshold', type=float, default=THRESHOLD)
    p.add_argument('--out', default='catchments.json')
    p.add_argument('--no-check', action='store_true')
    p = sub.add_parser('raster', help='one raster of any projection: every top of P >= threshold')
    p.add_argument('path')
    p.add_argument('--crs', help="the raster's real CRS where its metadata is wrong")
    p.add_argument('--tile', type=int, default=5000)
    p.add_argument('--threshold', type=float, default=THRESHOLD)
    p.add_argument('--jobs', type=int, default=10)
    p.add_argument('--line-cutoff', type=float, default=100.0)
    p.add_argument('--out', required=True)
    p = sub.add_parser('world', help='a box of the world grid (FABDEM, else Copernicus; whole degrees)')
    p.add_argument('--bbox', required=True, help='S,N,W,E in whole degrees (W may run past 180)')
    p.add_argument('--tile', type=int, default=5000)
    p.add_argument('--threshold', type=float, default=THRESHOLD)
    p.add_argument('--jobs', type=int, default=10)
    p.add_argument('--line-cutoff', type=float, default=600.0)
    p.add_argument('--burn', help='summits to burn in (burn_match.py output)')
    p.add_argument('--out', required=True)
    p = sub.add_parser('fabdem', help='a box of FABDEM (whole degrees): every top of P >= threshold')
    p.add_argument('--bbox', required=True, help='S,N,W,E in whole degrees')
    p.add_argument('--tile', type=int, default=5000)
    p.add_argument('--threshold', type=float, default=THRESHOLD)
    p.add_argument('--jobs', type=int, default=10)
    p.add_argument('--line-cutoff', type=float, default=100.0)
    p.add_argument('--out', required=True)
    p = sub.add_parser('store-gc', help="a store's blocks no recorded run uses (deleted with --delete)")
    p.add_argument('store')
    p.add_argument('--delete', action='store_true')
    p = sub.add_parser('dmr5', help='all of DMR 5.0, or a box of it: every top of P >= threshold')
    p.add_argument('--bbox', help='S,N,W,E (default: the whole raster)')
    p.add_argument('--tile', type=int, default=5000)
    p.add_argument('--threshold', type=float, default=THRESHOLD)
    p.add_argument('--jobs', type=int, default=10)
    p.add_argument('--line-cutoff', type=float, default=30.0,
                   help='prominence of the least summit a line parent may be (default 30: what the database holds)')
    p.add_argument('--out', required=True)
    a = ap.parse_args()
    if a.cmd == 'raster':
        raster(a.path, a.out, a.crs, a.tile, a.threshold, a.jobs, a.line_cutoff)
    if a.cmd == 'world':
        world([int(v) for v in a.bbox.split(',')], a.out, a.tile, a.threshold, a.jobs, a.line_cutoff, a.burn)
    if a.cmd == 'fabdem':
        fabdem([int(v) for v in a.bbox.split(',')], a.out, a.tile, a.threshold, a.jobs, a.line_cutoff)
    if a.cmd == 'dmr5':
        dmr5([float(v) for v in a.bbox.split(',')] if a.bbox else None, a.out, a.tile, a.threshold, a.jobs,
             a.line_cutoff)
    if a.cmd == 'store-gc':
        n, size = Store(a.store).gc(dry_run=not a.delete)
        print(f'{n} files, {size / 1e9:.2f} GB {"deleted" if a.delete else "unused (--delete deletes them)"}')
    if a.cmd == 'window':
        window([float(v) for v in a.center.split(',')], a.size, a.tile, a.threshold, a.out, not a.no_check)


if __name__ == '__main__':
    main()
