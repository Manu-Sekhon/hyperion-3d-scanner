"""
Local self-learning shape AI for adaptive 3D mesh smoothing.
Runs in pure NumPy with zero external ML dependencies (< 15 ms on Raspberry Pi 4B).
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import numpy as np

logger = logging.getLogger("Hyperion.ShapeAI")

CLASSES: Tuple[str, ...] = ("circular", "conical", "vase", "rectangular", "freeform")

FEATURE_NAMES: Tuple[str, ...] = (
    "rsd_mean",             # 0: Mean radial RSD across rings (sigma_r / mu_r)
    "rsd_std",              # 1: Std of radial RSD across rings
    "fft_h2",               # 2: Normalized FFT harmonic k=2 (|A_2| / |A_0|)
    "fft_h3",               # 3: Normalized FFT harmonic k=3 (|A_3| / |A_0|)
    "fft_h4",               # 4: Normalized FFT harmonic k=4 (|A_4| / |A_0|)
    "fft_h5",               # 5: Normalized FFT harmonic k=5 (|A_5| / |A_0|)
    "fft_h6",               # 6: Normalized FFT harmonic k=6 (|A_6| / |A_0|)
    "corner_density",       # 7: Fraction of angular bins with high radial 2nd-derivative
    "z_slope_r2",           # 8: Linear regression R^2 of mean radius vs Z
    "z_taper_ratio",        # 9: Top-to-bottom mean radius ratio |r_top - r_bot| / mean(r)
    "z_profile_curvature",  # 10: Nonlinearity/curvature of radius along Z (std of 2nd diff of r_mean)
    "point_roughness",      # 11: High-frequency step-to-step radial jitter
    "z_profile_rsd",        # 12: Standard deviation of mean ring radius along Z / mean(r)
    "box_corner_score",     # 13: Prominence of 4-fold harmonic h4 relative to other harmonics
)

DEFAULT_SMOOTHING_PARAMS: Dict[str, Dict[str, Any]] = {
    "circular": {
        "filter_type": "fourier",
        "max_harmonic": 2,
        "z_median_window": 3,
        "taubin_iters": 0,
        "corner_thresh": 0.0,
    },
    "conical": {
        "filter_type": "fourier_taper",
        "max_harmonic": 2,
        "z_median_window": 3,
        "taubin_iters": 0,
        "corner_thresh": 0.0,
    },
    "vase": {
        "filter_type": "fourier_axial",
        "max_harmonic": 2,
        "z_median_window": 3,
        "taubin_iters": 0,
        "corner_thresh": 0.0,
    },
    "rectangular": {
        "filter_type": "corner_planar",
        "max_harmonic": 4,
        "z_median_window": 3,
        "taubin_iters": 0,
        "corner_thresh": 0.08,
    },
    "freeform": {
        "filter_type": "taubin",
        "max_harmonic": 0,
        "z_median_window": 3,
        "taubin_iters": 6,
        "corner_thresh": 0.0,
        "lambda": 0.5,
        "mu": -0.53,
    },
}


def extract_shape_features(
    points: Union[List[List[float]], np.ndarray, Any],
    center_mm: Optional[Union[float, Tuple[float, float], List[float]]] = None,
) -> np.ndarray:
    """
    Extracts a 14-dimensional rotation-invariant geometric feature vector
    from a 3D point cloud [x, y, z].
    """
    pts = np.asarray(points, dtype=np.float64)
    if pts.ndim != 2 or pts.shape[0] < 6 or pts.shape[1] < 3:
        return np.zeros(14, dtype=np.float64)

    # Filter out NaNs / Infs
    valid = np.isfinite(pts[:, 0]) & np.isfinite(pts[:, 1]) & np.isfinite(pts[:, 2])
    pts = pts[valid]
    if len(pts) < 6:
        return np.zeros(14, dtype=np.float64)

    # Determine horizontal center (cx, cy)
    if center_mm is not None and isinstance(center_mm, (tuple, list)) and len(center_mm) >= 2:
        cx, cy = float(center_mm[0]), float(center_mm[1])
    else:
        cx = float(np.median(pts[:, 0]))
        cy = float(np.median(pts[:, 1]))

    dx = pts[:, 0] - cx
    dy = pts[:, 1] - cy
    z = pts[:, 2]
    r = np.hypot(dx, dy)
    th = np.arctan2(dy, dx) % (2.0 * np.pi)

    z_unique = np.unique(np.round(z, 2))
    if len(z_unique) < 2:
        return np.zeros(14, dtype=np.float64)

    gaps = np.diff(z_unique)
    gaps = gaps[gaps > 0.05]
    dz = float(np.median(gaps)) if len(gaps) else 1.0
    zmin = float(np.min(z))

    layers = np.round((z - zmin) / dz).astype(int)
    K = int(np.max(layers)) + 1
    M = 72  # 5° angular bins

    bins = (np.floor(th / (2.0 * np.pi) * M).astype(int)) % M
    flat_idx = layers * M + bins
    counts = np.bincount(flat_idx, minlength=K * M)
    sums = np.bincount(flat_idx, weights=r, minlength=K * M)
    valid_cells = counts > 0

    grid = np.zeros(K * M, dtype=np.float64)
    grid[valid_cells] = sums[valid_cells] / counts[valid_cells]
    grid = grid.reshape((K, M))
    counts_2d = counts.reshape((K, M))

    # Fast row fill for missing angular bins
    valid_layers: List[int] = []
    for k in range(K):
        c_k = counts_2d[k]
        idx = np.where(c_k > 0)[0]
        if len(idx) < 4:
            continue
        valid_layers.append(k)
        if len(idx) < M:
            row = grid[k]
            for a, b in zip(idx, np.append(idx[1:], idx[0] + M)):
                va, vb = row[a % M], row[b % M]
                for j in range(a + 1, b):
                    row[j % M] = va + (vb - va) * (j - a) / (b - a)

    if len(valid_layers) < 2:
        return np.zeros(14, dtype=np.float64)

    R_clean = grid[valid_layers]
    K_val = len(R_clean)

    # 1. RSD per ring
    means = np.mean(R_clean, axis=1)
    stds = np.std(R_clean, axis=1)
    rsds = stds / np.maximum(means, 1e-4)
    rsd_mean = float(np.mean(rsds))
    rsd_std = float(np.std(rsds))

    # 2. FFT harmonics k=2..6
    fft_vals = np.abs(np.fft.rfft(R_clean, axis=1))
    A0 = np.maximum(fft_vals[:, 0], 1e-4)
    h2 = float(np.mean(2.0 * fft_vals[:, 2] / A0))
    h3 = float(np.mean(2.0 * fft_vals[:, 3] / A0))
    h4 = float(np.mean(2.0 * fft_vals[:, 4] / A0))
    h5 = float(np.mean(2.0 * fft_vals[:, 5] / A0))
    h6 = float(np.mean(2.0 * fft_vals[:, 6] / A0))

    # 3. Corner density (2nd discrete derivative in theta after 3-point circular median)
    R_smooth = np.zeros_like(R_clean)
    for k in range(K_val):
        row = R_clean[k]
        R_smooth[k] = np.array([np.median([row[(i - 1) % M], row[i], row[(i + 1) % M]]) for i in range(M)])

    d2 = np.roll(R_smooth, -1, axis=1) - 2.0 * R_smooth + np.roll(R_smooth, 1, axis=1)
    curv = np.abs(d2) / np.maximum(means[:, None], 1e-4)
    corner_density = float(np.mean(curv > 0.04))

    # 4. Z slope R^2 and taper ratio
    z_vals = np.array([zmin + k * dz for k in valid_layers], dtype=np.float64)
    k_sub = max(1, K_val // 4)
    r_bot = np.mean(means[:k_sub])
    r_top = np.mean(means[-k_sub:])
    z_taper_ratio = float(abs(r_top - r_bot) / max(np.mean(means), 1e-4))
    z_profile_rsd = float(np.std(means) / max(np.mean(means), 1e-4))

    if z_taper_ratio > 0.08 and K_val >= 3 and np.var(means) > 1e-4:
        p = np.polyfit(z_vals, means, 1)
        pred = np.polyval(p, z_vals)
        ss_res = np.sum((means - pred) ** 2)
        ss_tot = np.sum((means - np.mean(means)) ** 2)
        z_slope_r2 = float(max(0.0, 1.0 - ss_res / max(ss_tot, 1e-6)))
    else:
        z_slope_r2 = 0.0

    # 5. Z profile curvature (std of 2nd derivative of mean radius along Z)
    if z_profile_rsd > 0.04 and K_val >= 4:
        d2_z = np.diff(means, n=2)
        z_profile_curvature = float(np.std(d2_z) / max(np.mean(means), 1e-4))
    else:
        z_profile_curvature = 0.0

    # 6. Point roughness (step-to-step radial jitter)
    step_diff = np.abs(np.roll(R_clean, -1, axis=1) - R_clean)
    point_roughness = float(np.mean(step_diff) / max(np.mean(means), 1e-4))

    # 7. Box corner score (ratio of 4-fold harmonic to other harmonics)
    box_corner_score = float(h4 / (h2 + h3 + h5 + h6 + 1e-4))

    return np.array(
        [
            rsd_mean,
            rsd_std,
            h2,
            h3,
            h4,
            h5,
            h6,
            corner_density,
            z_slope_r2,
            z_taper_ratio,
            z_profile_curvature,
            point_roughness,
            z_profile_rsd,
            box_corner_score,
        ],
        dtype=np.float64,
    )


def generate_bootstrap_exemplars() -> List[Tuple[str, np.ndarray]]:
    """Generates 25 synthetic reference exemplars (5 per class) for cold-start bootstrapping."""
    exemplars: List[Tuple[str, np.ndarray]] = []
    thetas = np.linspace(0, 2 * np.pi, 72, endpoint=False)
    noises = (0.15, 0.3, 0.5, 0.75, 1.0)

    # 1. Circular (cylinders of different radii and heights)
    for r0, noise in zip((15.0, 25.0, 35.0, 45.0, 55.0), noises):
        zs = np.linspace(0, 40.0, 20)
        pts = np.array(
            [
                [(r0 + np.random.normal(0, noise)) * np.cos(th), (r0 + np.random.normal(0, noise)) * np.sin(th), z]
                for z in zs
                for th in thetas
            ],
            dtype=np.float64,
        )
        exemplars.append(("circular", pts))

    # 2. Conical (tapered cones / cups)
    for (r_b, slope), noise in zip(((35.0, -0.4), (15.0, 0.5), (45.0, -0.3), (20.0, 0.35), (50.0, -0.5)), noises):
        zs = np.linspace(0, 40.0, 20)
        pts = np.array(
            [
                [
                    (max(8.0, r_b + slope * z) + np.random.normal(0, noise)) * np.cos(th),
                    (max(8.0, r_b + slope * z) + np.random.normal(0, noise)) * np.sin(th),
                    z,
                ]
                for z in zs
                for th in thetas
            ],
            dtype=np.float64,
        )
        exemplars.append(("conical", pts))

    # 3. Vase (curved silhouette / goblet / hourglass)
    for (r_b, amp, freq), noise in zip(((25.0, 8.0, 1.0), (30.0, 10.0, 1.2), (35.0, -9.0, 0.8), (20.0, 6.0, 1.5), (28.0, 9.0, 1.0)), noises):
        zs = np.linspace(0, 40.0, 20)
        pts = np.array(
            [
                [
                    (r_b + amp * np.sin(freq * z * np.pi / 40.0) + np.random.normal(0, noise)) * np.cos(th),
                    (r_b + amp * np.sin(freq * z * np.pi / 40.0) + np.random.normal(0, noise)) * np.sin(th),
                    z,
                ]
                for z in zs
                for th in thetas
            ],
            dtype=np.float64,
        )
        exemplars.append(("vase", pts))

    # 4. Rectangular (square / rectangular prisms)
    for (half_w, half_h, angle), noise in zip(((20.0, 20.0, 0.0), (25.0, 25.0, 0.4), (30.0, 30.0, 0.78), (18.0, 28.0, 0.2), (20.0, 30.0, 1.0)), noises):
        zs = np.linspace(0, 40.0, 20)
        pts_list = []
        for z in zs:
            for th in thetas:
                phi = (th - angle) % (2.0 * np.pi)
                denom = max(abs(np.cos(phi)) / half_w, abs(np.sin(phi)) / half_h)
                r_val = (1.0 / max(0.001, denom)) + np.random.normal(0, noise)
                pts_list.append([r_val * np.cos(th), r_val * np.sin(th), z])
        exemplars.append(("rectangular", np.array(pts_list, dtype=np.float64)))

    # 5. Freeform (organic, asymmetric shapes)
    for (r_b, a3, a2), noise in zip(((25.0, 5.0, 3.0), (30.0, 6.0, 4.0), (22.0, 4.0, 5.0), (35.0, 7.0, 4.0), (28.0, 5.0, 6.0)), noises):
        zs = np.linspace(0, 40.0, 20)
        pts_list = []
        for z in zs:
            for th in thetas:
                r_val = r_b + a3 * np.cos(3 * th) + a2 * np.sin(2 * th) + (z / 40.0) * 3.0 * np.sin(th) + np.random.normal(0, noise)
                pts_list.append([r_val * np.cos(th), r_val * np.sin(th), z])
        exemplars.append(("freeform", np.array(pts_list, dtype=np.float64)))

    return exemplars


def resolve_default_memory_path() -> Path:
    """Returns /var/lib/hyperion/shape_ai_memory.json if writable, falling back to scans dir."""
    preferred = Path("/var/lib/hyperion/shape_ai_memory.json")
    try:
        preferred.parent.mkdir(parents=True, exist_ok=True)
        test_file = preferred.parent / ".perm_test"
        test_file.touch()
        test_file.unlink()
        return preferred
    except Exception:
        fallback = Path(__file__).resolve().parent / "scans" / "shape_ai_memory.json"
        fallback.parent.mkdir(parents=True, exist_ok=True)
        return fallback


class ShapeLearner:
    """
    Lightweight, online-learning shape classification AI for point clouds.
    Combines Mahalanobis distance with weighted k-NN and online EMA updates.
    """

    def __init__(self, memory_path: Optional[Union[str, Path]] = None) -> None:
        self.lock = threading.Lock()
        self.memory_path = Path(memory_path) if memory_path else resolve_default_memory_path()
        self.total_scans_learned: int = 0
        self.class_counts: Dict[str, int] = {c: 0 for c in CLASSES}
        self.centroids: Dict[str, np.ndarray] = {c: np.zeros(14) for c in CLASSES}
        self.variances: Dict[str, np.ndarray] = {c: np.ones(14) * 0.01 for c in CLASSES}
        self.smoothing_weights: Dict[str, Dict[str, Any]] = json.loads(json.dumps(DEFAULT_SMOOTHING_PARAMS))
        self.exemplars: List[Dict[str, Any]] = []

        self._load_or_bootstrap()

    def _load_or_bootstrap(self) -> None:
        """Loads state from JSON if available, otherwise bootstraps with 25 synthetic exemplars."""
        with self.lock:
            if self.memory_path.exists():
                try:
                    with open(self.memory_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    self.total_scans_learned = int(data.get("total_scans_learned", 0))
                    self.class_counts = {c: int(data.get("class_counts", {}).get(c, 0)) for c in CLASSES}
                    self.centroids = {
                        c: np.array(data["centroids"][c], dtype=np.float64)
                        for c in CLASSES
                        if c in data.get("centroids", {})
                    }
                    self.variances = {
                        c: np.array(data["variances"][c], dtype=np.float64)
                        for c in CLASSES
                        if c in data.get("variances", {})
                    }
                    if "smoothing_weights" in data:
                        self.smoothing_weights = data["smoothing_weights"]
                    self.exemplars = data.get("exemplars", [])
                    logger.info(
                        "Loaded ShapeLearner state from %s (%d scans learned)",
                        self.memory_path,
                        self.total_scans_learned,
                    )
                    return
                except Exception as exc:
                    logger.warning("Failed to load %s (%s). Re-bootstrapping.", self.memory_path, exc)

            # Cold-start bootstrap with 25 synthetic shapes
            logger.info("Cold-start bootstrapping ShapeLearner with 25 reference exemplars...")
            synth_shapes = generate_bootstrap_exemplars()
            features_by_class: Dict[str, List[np.ndarray]] = {c: [] for c in CLASSES}

            for label, pts in synth_shapes:
                feat = extract_shape_features(pts)
                features_by_class[label].append(feat)
                self.exemplars.append(
                    {"features": feat.tolist(), "label": label, "quality": 1.0}
                )

            for c in CLASSES:
                feats = np.array(features_by_class[c], dtype=np.float64)
                self.class_counts[c] = len(feats)
                self.centroids[c] = np.mean(feats, axis=0)
                self.variances[c] = np.var(feats, axis=0) + 1e-4

            self.total_scans_learned = len(self.exemplars)
            self._save_memory_unlocked()

    def _save_memory_unlocked(self) -> None:
        """Atomically writes learned memory to JSON disk."""
        try:
            self.memory_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.memory_path.with_suffix(".tmp")
            payload = {
                "version": 1,
                "total_scans_learned": self.total_scans_learned,
                "class_counts": self.class_counts,
                "centroids": {c: self.centroids[c].tolist() for c in CLASSES},
                "variances": {c: self.variances[c].tolist() for c in CLASSES},
                "smoothing_weights": self.smoothing_weights,
                "exemplars": self.exemplars[-500:],  # Capped at 500 scans (< 200 KB)
            }
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp_path, self.memory_path)
            logger.debug("Atomically saved ShapeLearner memory to %s", self.memory_path)
        except Exception as exc:
            logger.error("Failed to save ShapeLearner memory to %s: %s", self.memory_path, exc)

    def predict(
        self,
        points: Union[List[List[float]], np.ndarray, Any],
        center_mm: Optional[Union[float, Tuple[float, float], List[float]]] = None,
    ) -> Dict[str, Any]:
        """
        Classifies the point cloud into one of 5 shapes and returns confidence + smoothing params.
        """
        feats = extract_shape_features(points, center_mm=center_mm)
        if np.all(feats == 0.0):
            return {
                "shape": "circular",
                "confidence": 0.5,
                "smoothing_params": self.smoothing_weights["circular"],
                "features": feats.tolist(),
            }

        with self.lock:
            # 1. Mahalanobis distance to class centroids
            scores: Dict[str, float] = {}
            for c in CLASSES:
                var = np.maximum(self.variances[c], 0.002)
                d2 = float(np.sum(((feats - self.centroids[c]) ** 2) / var))
                scores[c] = -0.5 * math.sqrt(d2)

            # Geometric soft priors
            if feats[4] < 0.04 or feats[0] < 0.06:
                scores["rectangular"] -= 4.0
            if feats[9] < 0.08:
                scores["conical"] -= 4.0
            if feats[12] < 0.04:
                scores["vase"] -= 4.0
            if feats[0] < 0.06 and feats[2] < 0.04 and feats[3] < 0.04:
                scores["freeform"] -= 4.0

            # 2. Weighted k-NN against exemplar buffer
            if self.exemplars:
                all_feats = np.array([e["features"] for e in self.exemplars], dtype=np.float64)
                global_var = np.maximum(np.var(all_feats, axis=0), 0.002)
                dists: List[Tuple[float, str]] = []
                for ex in self.exemplars:
                    ex_f = np.asarray(ex["features"], dtype=np.float64)
                    dist_val = float(np.sum(((feats - ex_f) ** 2) / global_var))
                    dists.append((dist_val, ex["label"]))
                dists.sort(key=lambda x: x[0])
                k_val = min(5, len(dists))
                knn_votes: Dict[str, float] = {c: 0.0 for c in CLASSES}
                for dist_val, lbl in dists[:k_val]:
                    knn_votes[lbl] += 1.0 / (1.0 + math.sqrt(dist_val))
                total_votes = sum(knn_votes.values()) + 1e-6

                # Combine Mahalanobis logit with k-NN vote
                combined: Dict[str, float] = {}
                for c in CLASSES:
                    combined[c] = scores[c] + 3.0 * (knn_votes[c] / total_votes)
                scores = combined

            # Softmax
            max_s = max(scores.values())
            probs = {c: math.exp(scores[c] - max_s) for c in CLASSES}
            total_p = sum(probs.values()) + 1e-9
            probs = {c: p / total_p for c, p in probs.items()}

            best_shape = max(probs, key=probs.get)  # type: ignore[arg-type]
            confidence = float(round(probs[best_shape], 2))

            return {
                "shape": best_shape,
                "confidence": confidence,
                "smoothing_params": dict(self.smoothing_weights.get(best_shape, {})),
                "features": feats.tolist(),
            }

    def learn(
        self,
        points: Union[List[List[float]], np.ndarray, Any],
        label: Optional[str] = None,
        quality_score: Optional[float] = 1.0,
    ) -> Dict[str, Any]:
        """
        Incrementally updates class centroid, variance, and exemplar buffer from a scan.
        """
        feats = extract_shape_features(points) if not isinstance(points, np.ndarray) or points.shape != (14,) else points
        if np.all(feats == 0.0):
            return {"ok": False, "reason": "Insufficient points for feature extraction"}

        with self.lock:
            target_label = label.lower().strip() if label else None
            if not target_label:
                pred = self.predict(points)
                if pred["confidence"] < 0.65:
                    return {
                        "ok": False,
                        "learned": False,
                        "reason": f"Confidence ({pred['confidence']}) below 0.65 auto-learn threshold",
                        "shape": pred["shape"],
                    }
                target_label = pred["shape"]

            if target_label not in CLASSES:
                return {"ok": False, "reason": f"Unknown class '{target_label}'"}

            self.class_counts[target_label] += 1
            self.total_scans_learned += 1
            n_c = self.class_counts[target_label]
            alpha = max(0.05, 1.0 / float(n_c))

            # Exponential moving average for centroid and variance
            prev_centroid = self.centroids[target_label]
            self.centroids[target_label] = (1.0 - alpha) * prev_centroid + alpha * feats
            diff_sq = (feats - self.centroids[target_label]) ** 2
            self.variances[target_label] = (1.0 - alpha) * self.variances[target_label] + alpha * diff_sq

            # Append exemplar
            self.exemplars.append(
                {
                    "features": feats.tolist(),
                    "label": target_label,
                    "quality": float(quality_score) if quality_score is not None else 1.0,
                }
            )

            # Cap buffer at 500 exemplars (keep first 25 bootstrap + newest 475)
            if len(self.exemplars) > 500:
                self.exemplars = self.exemplars[:25] + self.exemplars[-475:]

            self._save_memory_unlocked()

            logger.info(
                "ShapeLearner learned scan as '%s' (total scans learned: %d)",
                target_label,
                self.total_scans_learned,
            )
            return {
                "ok": True,
                "learned": True,
                "shape": target_label,
                "total_scans_learned": self.total_scans_learned,
                "class_counts": dict(self.class_counts),
            }


_GLOBAL_AI: Optional[ShapeLearner] = None
_GLOBAL_LOCK = threading.Lock()


def get_shape_ai(memory_path: Optional[Union[str, Path]] = None) -> ShapeLearner:
    """Singleton getter for the global ShapeLearner instance."""
    global _GLOBAL_AI
    with _GLOBAL_LOCK:
        if _GLOBAL_AI is None or (memory_path and Path(memory_path) != _GLOBAL_AI.memory_path):
            _GLOBAL_AI = ShapeLearner(memory_path=memory_path)
        return _GLOBAL_AI
