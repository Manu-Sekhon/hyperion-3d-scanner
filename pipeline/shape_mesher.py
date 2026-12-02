"""Shape-adaptive cylindrical surface reconstruction -> watertight binary STL (pure Python).
Hook into POST /api/mesh in main.py:
    from shape_mesher import build_smooth_stl
    stats = build_smooth_stl(self.points, stl_path, shape=body.get("shape"), snap=body.get("snap", True))
Points are [x, y, z] mm around the turntable axis (0,0).
Pipeline: cylindrical grid -> trim roof spill (straight walls only) -> EITHER snap each ring to a fitted ideal circle / rectangle
(boxes, cylinders, vases: removes noise and restores sharp corners) OR edge-preserving smoothing (everything else) -> flat floor/roof."""
import math, os, struct, statistics
from pathlib import Path
_med = statistics.median

def _fill_ring(row):
    n = len(row); idx = [i for i, v in enumerate(row) if v is not None]
    if not idx: return None
    out = row[:]
    for a, b in zip(idx, idx[1:] + [idx[0] + n]):
        va, vb = row[a], row[b % n]
        for j in range(a + 1, b): out[j % n] = va + (vb - va) * (j - a) / (b - a)
    return out

# ---------- shiny objects: dents and glints ----------
def _remove_dips(row, thr=4.0, maxw=3):
    """Specular dips: 1 to 3 neighbouring bins that sit well BELOW both flanks. Marks them None so the ring is re-interpolated.
    Only for convex objects: a real notch or hole looks the same and would be filled in."""
    n = len(row); d = [row[i] - row[i - 1] for i in range(n)]
    t = max(thr, 3 * 1.4826 * _med([abs(x - _med(d)) for x in d]) / 1.414); bad = set()
    for w in range(1, maxw + 1):
        for i in range(n):
            idx = [(i + k) % n for k in range(w)]
            if all(row[j] < min(row[(i - 1) % n], row[(i + w) % n]) - t for j in idx): bad.update(idx)
    if len(bad) > n // 4: return row[:], 0                  # too much flagged: do not trust the detector on this ring
    return [None if i in bad else v for i, v in enumerate(row)], len(bad)

def _vmedian(R):
    """Median over three neighbouring layers at each angle: a glint that exists on one layer only disappears."""
    K = len(R)
    if K < 3: return R
    return [R[0]] + [[_med((R[k - 1][i], R[k][i], R[k + 1][i])) for i in range(len(R[k]))] for k in range(1, K - 1)] + [R[-1]]

# ---------- freeform: Taubin fairing of the radius field ----------
def _taubin(R, iters=6, lam=0.5, mu=-0.53):
    """Low-pass the radius field r(layer, angle) with a shrink step (lam) followed by an un-shrink step (mu): removes noise
    in both directions without making the object smaller. Wraps around in angle; layers are clamped at the top and bottom."""
    K, n = len(R), len(R[0])
    for _ in range(iters):
        for f in (lam, mu):
            R = [[R[k][i] + f * ((R[k][(i - 1) % n] + R[k][(i + 1) % n] + R[max(k - 1, 0)][i] + R[min(k + 1, K - 1)][i]) / 4.0 - R[k][i])
                  for i in range(n)] for k in range(K)]
    return R

def _ring_noise(R):
    """Noise level of the scan itself (mm): robust spread of the second difference around each ring, median over rings."""
    out = []
    for row in R:
        n = len(row); d2 = [row[(i - 1) % n] - 2 * row[i] + row[(i + 1) % n] for i in range(n)]
        out.append(1.4826 * _med([abs(x - _med(d2)) for x in d2]) / math.sqrt(6))
    return _med(out)

# ---------- circle ----------
def _kasa(pts):
    n = len(pts); sx = sy = sxx = syy = sxy = sz = sxz = syz = 0.0
    for x, y in pts:
        z = x * x + y * y; sx += x; sy += y; sxx += x * x; syy += y * y; sxy += x * y; sz += z; sxz += x * z; syz += y * z
    det = lambda a, b, c, d, e, f, g, h, i: a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    A = [sxx, sxy, sx, sxy, syy, sy, sx, sy, n]; B = [sxz, syz, sz]; D = det(*A)
    if abs(D) < 1e-9: return None
    col = lambda k: det(*[B[i // 3] if i % 3 == k else A[i] for i in range(9)]) / D
    cx, cy = col(0) / 2, col(1) / 2
    return cx, cy, math.sqrt(max(0.0, col(2) + cx * cx + cy * cy))

def _circle_robust(pts):
    c = _kasa(pts)
    for _ in range(2):                                   # drop outliers (cone blur, dropouts) and refit
        if not c: return None
        cx, cy, R = c; res = [abs(math.hypot(x - cx, y - cy) - R) for x, y in pts]
        lim = max(2.5 * 1.4826 * (_med(res) or .1), 1.0); keep = [p for p, r in zip(pts, res) if r <= lim]
        if len(keep) < 12: break
        c = _kasa(keep)
    return c

def _circle_r(c, a):                                     # distance from the axis to the circle along direction a
    cx, cy, R = c; e = math.hypot(cx, cy); t = a - math.atan2(cy, cx)
    return e * math.cos(t) + math.sqrt(max(R * R - (e * math.sin(t)) ** 2, 0.0))

# ---------- rectangle ----------
def _rot(p, phi): c, s = math.cos(phi), math.sin(phi); return (p[0] * c + p[1] * s, -p[0] * s + p[1] * c)

def _edges(uv):
    u = sorted(p[0] for p in uv); v = sorted(p[1] for p in uv); q = lambda a, f: a[min(len(a) - 1, int(len(a) * f))]
    u0, u1, v0, v1 = q(u, .03), q(u, .97), q(v, .03), q(v, .97)
    for _ in range(2):                                   # take each edge from the middle of its face, away from blurred corners
        mu, mv = (u0 + u1) / 2, (v0 + v1) / 2; A, B = (u1 - u0) / 2, (v1 - v0) / 2
        L = [p[0] for p in uv if p[0] < mu and abs(p[1] - mv) < .6 * B]; Rr = [p[0] for p in uv if p[0] > mu and abs(p[1] - mv) < .6 * B]
        Bm = [p[1] for p in uv if p[1] < mv and abs(p[0] - mu) < .6 * A]; T = [p[1] for p in uv if p[1] > mv and abs(p[0] - mu) < .6 * A]
        if min(len(L), len(Rr), len(Bm), len(T)) < 3: break
        u0, u1, v0, v1 = _med(L), _med(Rr), _med(Bm), _med(T)
    return [u0, u1, v0, v1]

def _rect_rms(uv, E):
    u0, u1, v0, v1 = E; mu, mv, A, B = (u0 + u1) / 2, (v0 + v1) / 2, (u1 - u0) / 2, (v1 - v0) / 2
    return math.sqrt(sum(min(abs(abs(p[0] - mu) - A), abs(abs(p[1] - mv) - B)) ** 2 for p in uv) / len(uv))

def _rect_phi(pts):
    cost = lambda a: (lambda uv: _rect_rms(uv, _edges(uv)))([_rot(p, math.radians(a)) for p in pts])
    best = min(range(0, 90, 2), key=cost); fine = [best + d * .5 for d in range(-3, 4)]
    return math.radians(min(fine, key=cost))

def _rect_r(E, phi, a):
    c, s = math.cos(a - phi), math.sin(a - phi); u0, u1, v0, v1 = E
    tx = u1 / c if c > 1e-9 else (u0 / c if c < -1e-9 else 1e9); ty = v1 / s if s > 1e-9 else (v0 / s if s < -1e-9 else 1e9)
    return min(tx, ty)

def _smooth_params(P, w=5):                              # running median down the layers, per parameter
    K = len(P); h = w // 2
    return [[_med([P[min(K - 1, max(0, k + d))][j] for d in range(-h, h + 1)]) for j in range(len(P[0]))] for k in range(K)]

def _fill_none(P):
    if all(p is None for p in P): return None
    for k in range(len(P)):
        if P[k] is None: P[k] = next((P[j] for j in sorted(range(len(P)), key=lambda j: abs(j - k)) if P[j] is not None))
    return P

def _bias(table, x):
    """Size-dependent correction learned from scanning cylinders of known diameter: [[measured radius, true radius], ...].
    Used for CIRCLES only: in simulation it fixed cylinders but did not generalise to boxes. Returns how much to add to a measured radius x. Constant offset beyond the measured range."""
    if not table: return 0.0
    t = sorted(table)
    if any(b[0] <= a[0] or b[1] <= a[1] for a, b in zip(t, t[1:])): return 0.0     # blur so strong the table is not monotonic: do not trust it
    if x <= t[0][0]: return t[0][1] - t[0][0]
    if x >= t[-1][0]: return t[-1][1] - t[-1][0]
    for (m1, r1), (m2, r2) in zip(t, t[1:]):
        if m1 <= x <= m2: return (r1 - m1) + ((r2 - m2) - (r1 - m1)) * (x - m1) / (m2 - m1)
    return 0.0

def _snap(R, centers, shape, n_out, bias=None):
    K = len(R); rings = [[(r * math.cos(t), r * math.sin(t)) for r, t in zip(row, centers)] for row in R]
    ang = [2 * math.pi * j / n_out for j in range(n_out)]
    if shape == "circle":
        P = _fill_none([_circle_robust(p) for p in rings])
        if not P: return None
        P = _smooth_params(P)
        if any(c[2] >= 3 and math.hypot(c[0], c[1]) >= .95 * c[2] for c in P): return None      # axis must be inside the object (tiny tip rings are allowed)
        rms = _med([math.sqrt(sum((math.hypot(x - c[0], y - c[1]) - c[2]) ** 2 for x, y in p) / len(p)) for p, c in zip(rings, P)])
        if rms > 2.5: return None
        P = [(c[0], c[1], c[2] + _bias(bias, c[2])) for c in P]
        return {"S": [[_circle_r(c, a) for a in ang] for c in P], "angles": ang, "rms": rms}
    phi = _rect_phi([p for k in range(0, K, max(1, K // 12)) for p in rings[k]])
    uvs = [[_rot(p, phi) for p in ring] for ring in rings]; E = _smooth_params([_edges(uv) for uv in uvs])
    if any(not (e[0] < 0 < e[1] and e[2] < 0 < e[3]) or min(e[1] - e[0], e[3] - e[2]) < 6 for e in E): return None
    rms = _med([_rect_rms(uv, e) for uv, e in zip(uvs, E)])
    if rms > 3.0: return None
    return {"S": [[_rect_r(e, phi, a) for a in ang] for e in E], "angles": ang, "rms": rms}

# ---------- main reconstruction ----------
def _remove_ring_dents(row, max_dev=1.8):
    """Removes isolated inward dents and outward glints along a circular ring."""
    n = len(row)
    if n < 5:
        return row[:]
    out = row[:]
    for i in range(n):
        window = [row[(i + d) % n] for d in (-2, -1, 1, 2)]
        local_med = _med(window)
        if abs(row[i] - local_med) > max_dev:
            out[i] = local_med
    return out


def reconstruct(points, dz=None, n_theta=72, min_fill=4, sigma_s=1.5, sigma_r=4.5, trim_top=True, shape=None, snap=True, n_out=144, bias=None, glossy=False, fair=None, shiny=None):
    if shiny is not None:
        glossy = bool(shiny)
    if shape in ("circle", "round") and not snap: sigma_r = max(sigma_r, 15.0)
    pts = [p for p in points if len(p) >= 3]
    if len(pts) < 30: raise ValueError("not enough points to build a solid")
    zs = sorted({round(p[2], 2) for p in pts})
    if dz is None:
        gaps = [b - a for a, b in zip(zs, zs[1:]) if b - a > 0.05]; dz = max(0.25, _med(gaps)) if gaps else 1.0
    zmin = zs[0]; cells = {}
    for p in pts:
        k = int(round((p[2] - zmin) / dz)); i = int((math.atan2(p[1], p[0]) % (2 * math.pi)) / (2 * math.pi) * n_theta) % n_theta
        cells.setdefault((k, i), []).append(math.hypot(p[0], p[1]))
    K = max(k for k, _ in cells) + 1
    rows = [[_med(cells[(k, i)]) if (k, i) in cells else None for i in range(n_theta)] for k in range(K)]
    valid = [k for k in range(K) if sum(v is not None for v in rows[k]) >= min_fill]
    if not valid: raise ValueError("no layer has enough points")
    k0, k1 = valid[0], valid[-1]; rows = rows[k0:k1 + 1]; z0 = zmin + k0 * dz; K = len(rows)
    R = [_fill_ring(r) for r in rows]
    for k in range(K):
        if R[k] is None:
            lo = max(j for j in range(k) if R[j] is not None); hi = min(j for j in range(k + 1, K) if R[j] is not None)
            t = (k - lo) / (hi - lo); R[k] = [a + (b - a) * t for a, b in zip(R[lo], R[hi])]
    dips = 0
    if glossy:
        cleaned = []
        for row in R:
            c, k = _remove_dips(row); dips += k; cleaned.append(_fill_ring(c) or row)
        R = _vmedian(cleaned)
    ring = [_med(r) for r in R]; trimmed = 0
    body = ring[1:max(2, K // 2)] if K >= 4 else ring
    straight = (max(body) - min(body)) <= 0.08 * _med(body)
    if trim_top and straight and K >= 6:
        body_r = _med(body)
        while K - trimmed > 3 and ring[K - 1 - trimmed] < 0.84 * body_r and trimmed < 0.4 * K: trimmed += 1
        if trimmed: R = R[:K - trimmed]; K -= trimmed
    centers = [2 * math.pi * (i + .5) / n_theta for i in range(n_theta)]     # a bin's median belongs at its CENTRE angle
    if shape == "auto":                                    # decide from the WHOLE scan: whichever ideal shape fits every ring, else freeform
        noise = _ring_noise(R)                              # a real match leaves almost nothing beyond the noise of the scan itself
        ok = {sh: r for sh, r in ((sh, _snap(R, centers, sh, n_out, bias)) for sh in ("circle", "rectangle"))
              if r and math.sqrt(max(r["rms"] ** 2 - noise ** 2, 0.0)) <= 1.2}
        shape = min(ok, key=lambda sh: ok[sh]["rms"]) if ok else "irregular"
    snapped = _snap(R, centers, shape, n_out, bias) if snap and shape in ("circle", "rectangle") and K >= 3 else None
    if fair is None: fair = False                           # Taubin fairing is available (fair=True) but tested slightly WORSE than the ring smoothing below, so it is off by default
    if snapped: S, ang = snapped["S"], snapped["angles"]
    elif fair and K >= 3:
        S, ang = _taubin(R), centers
    else:
        ang = centers; S = []
        for row in R:                                                         # edge-preserving bilateral filter along each ring
            out = []
            for i in range(n_theta):
                num = den = 0.0; c = row[i]
                for d in (-2, -1, 0, 1, 2):
                    nb = row[(i + d) % n_theta]; w = math.exp(-d * d / (2 * sigma_s ** 2)) * math.exp(-(nb - c) ** 2 / (2 * sigma_r ** 2)); num += nb * w; den += w
                out.append(num / den)
            S.append(out)
        if K >= 3:                                                            # vertical median, straighten the roof on straight walls
            S = [S[0]] + [[sorted((S[k - 1][i], S[k][i], S[k + 1][i]))[1] for i in range(n_theta)] for k in range(1, K - 1)] + [S[-1]]
            if straight and K >= 5:
                for k in (K - 1, K - 2): S[k] = S[K - 3][:]
    return {"S": S, "angles": ang, "z0": z0, "dz": dz, "K": K, "trimmed": trimmed, "straight": straight, "shape": shape,
            "glossy": glossy, "faired": bool(fair and not snapped), "dips_removed": dips, "snapped": bool(snapped), "fit_rms": round(snapped["rms"], 2) if snapped else None}

def build_smooth_stl(points, out_path, **kw):
    kw.pop("smooth", None)
    if "shiny" in kw and "glossy" not in kw:
        kw["glossy"] = kw.pop("shiny")
    else:
        kw.pop("shiny", None)
    r = reconstruct(points, **kw); S, ang, z0, dz, K = r["S"], r["angles"], r["z0"], r["dz"], r["K"]; n = len(ang)
    v = lambda k, j: (S[k][j % n] * math.cos(ang[j % n]), S[k][j % n] * math.sin(ang[j % n]), z0 + k * dz)
    tris = []
    for k in range(K - 1):
        for j in range(n): tris += [(v(k, j), v(k, j + 1), v(k + 1, j)), (v(k, j + 1), v(k + 1, j + 1), v(k + 1, j))]
    for j in range(n):
        tris.append(((0, 0, z0), v(0, j + 1), v(0, j))); tris.append(((0, 0, z0 + (K - 1) * dz), v(K - 1, j), v(K - 1, j + 1)))
    out_p = Path(out_path)
    tmp_path = out_p.parent / f"{out_p.name}.tmp"
    try:
        with open(tmp_path, "wb") as f:
            f.write(b"Hyperion 3D smoothed solid".ljust(80, b" "))
            f.write(struct.pack("<I", len(tris)))
            for a, b, c in tris:
                u = [b[i] - a[i] for i in range(3)]
                w = [c[i] - a[i] for i in range(3)]
                nn = [u[1] * w[2] - u[2] * w[1], u[2] * w[0] - u[0] * w[2], u[0] * w[1] - u[1] * w[0]]
                L = math.sqrt(sum(x * x for x in nn)) or 1.0
                f.write(struct.pack("<12fH", *[x / L for x in nn], *a, *b, *c, 0))
        os.replace(tmp_path, out_p)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass
        raise
    return {"triangles": len(tris), "layers": K, "trimmed_top_layers": r["trimmed"], "straight_walled": r["straight"], "dz": dz,
            "shape": r["shape"], "snapped": r["snapped"], "snap": kw.get("snap", True), "fit_rms": r["fit_rms"], "glossy": r["glossy"], "shiny": r["glossy"], "dips_removed": r["dips_removed"]}
