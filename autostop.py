"""Auto-stop for the scan loop: stop when the laser clears the top of the object, or when the turntable is empty.
Feed it one finished 360-degree ring at a time. It does not touch motors; you act on what it returns.

    stopper = AutoStop(center_mm, flat_top=False)          # flat_top=True for boxes / cylinders (see below)
    ...after each ring:  decision, why = stopper.feed(z_mm, ring_corrected_distances)    # list of mm, None = no reading
    "continue" -> next layer | "complete" -> finish, save, home Z | "abort_empty" -> nothing on the table: home Z, back to idle
"""

from __future__ import annotations

import math
import statistics
from typing import List, Optional, Tuple

try:
    import config
    _DEFAULT_MAX_R: float = float(getattr(config, "MAX_OBJECT_RADIUS_MM", 58.0))
    _DEFAULT_MIN_R: float = float(getattr(config, "MIN_OBJECT_RADIUS_MM", 3.0))
except Exception:
    _DEFAULT_MAX_R = 58.0
    _DEFAULT_MIN_R = 3.0


class AutoStop:
    def __init__(
        self,
        center_mm: float,
        min_r: float = _DEFAULT_MIN_R,
        max_r: float = _DEFAULT_MAX_R,
        min_hits: int = 5,
        min_hit_frac: float = 0.05,
        top_empty: int = 3,
        start_empty: int = 2,
        flat_top: bool = False,
        spill_frac: float = 0.6,
        plateau_rings: int = 8,
        plateau_tol: float = 0.08,
    ) -> None:
        # max_r: 58 mm (120 mm turntable radius 60 mm minus 2 mm edge margin).
        # Any reading beyond 58 mm is rejected as background/open-air.
        self.c = center_mm
        self.min_r = min_r
        self.max_r = max_r
        self.min_hits = min_hits
        self.frac = min_hit_frac
        self.top_empty = top_empty
        self.start_empty = start_empty
        self.flat_top = flat_top
        self.spill = spill_frac
        self.pn = plateau_rings
        self.ptol = plateau_tol

        self.seen: bool = False
        self.empty: int = 0
        self.hist: List[float] = []
        self.ref: Optional[float] = None

    def feed(self, z: float, dists: List[Optional[float]]) -> Tuple[str, str]:
        n = len(dists)
        need = max(self.min_hits, math.ceil(self.frac * n))
        hits = [
            self.c - d
            for d in dists
            if d is not None and self.min_r <= self.c - d <= self.max_r
        ]  # air / back wall give radius < 3 or negative

        ok = len(hits) >= need
        med = float(statistics.median(hits)) if ok else 0.0
        why = ""

        if ok and self.flat_top and self.ref and med < self.spill * self.ref:
            ok = False
            why = (
                "radius fell to %.0f%% of the straight wall: the beam is leaving the top edge"
                % (100 * med / self.ref)
            )

        if ok:
            self.seen = True
            self.empty = 0
            self.hist = (self.hist + [med])[-self.pn :]
            if len(self.hist) == self.pn and max(self.hist) - min(self.hist) <= self.ptol * statistics.median(self.hist):
                self.ref = statistics.median(self.hist)
            return "continue", ""

        self.empty += 1
        why = why or "%d of %d readings on the object" % (len(hits), n)

        if not self.seen and self.empty >= self.start_empty:
            return "abort_empty", "No object detected on turntable. Scan stopped."

        if self.seen and self.empty >= self.top_empty:
            return "complete", "Top of object reached at Z=%.1f mm. %s" % (z, why)

        return "continue", ""


__all__ = ["AutoStop"]
