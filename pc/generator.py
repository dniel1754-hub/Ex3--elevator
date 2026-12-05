"""Seeded, metadata-aware request workload generator producing contract-valid
``requests.csv`` files.

Every generated request is guaranteed to satisfy Contract Rule 6:
  * ``src != dst``
  * at least one elevator in ``config.building.elevators`` serves *both* ``src`` and ``dst``.
"""

from __future__ import annotations

import random
from typing import Optional

from pc.config_loader import ContractError, sort_requests, write_requests_csv
from shared.models import Request, SimulationConfig

SCENARIOS = (
    "auto",
    "uniform",
    "morning_rush",
    "evening_rush",
    "interfloor",
    "conference_hotspot",
)

_AUTO_BY_BUILDING_TYPE = {
    "office": "morning_rush",
    "residential": "evening_rush",
    "hotel": "interfloor",
    "hospital": "conference_hotspot",
    "mixed": "uniform",
}


class RequestGenerator:
    """Poisson-arrival generator driven by ``config.seed`` (or an explicit seed)."""

    def __init__(self, config: SimulationConfig, seed: Optional[int] = None):
        self.config = config
        self.seed = config.seed if seed is None else int(seed)
        self.building = config.building
        self.lobby = self.building.lobby_floor()

        # Precompute all contract-legal (src, dst) pairs once.
        floors = self.building.floors.all_floors()
        valid: list[tuple[int, int]] = []
        serving_count: dict[int, int] = {f: 0 for f in floors}
        for e in self.building.elevators:
            for f in e.floors.all_floors():
                if f in serving_count:
                    serving_count[f] += 1
        for s in floors:
            for d in floors:
                if s != d and self.building.elevators_serving(s, d):
                    valid.append((s, d))
        if not valid:
            raise ContractError(
                "Building '%s' has no reachable (src, dst) floor pairs" % self.building.name
            )
        self.valid_pairs = valid
        self._serving_count = serving_count

    def resolve_scenario(self, scenario: str = "auto") -> str:
        sc = scenario.lower().strip()
        if sc not in SCENARIOS:
            raise ValueError("Unknown scenario %r; choose from %s" % (scenario, SCENARIOS))
        if sc != "auto":
            return sc
        btype = (self.building.metadata or {}).get("building_type", "")
        return _AUTO_BY_BUILDING_TYPE.get(btype, "uniform")

    def default_hotspot_floor(self) -> int:
        """Pick an upper/mid non-lobby floor served by the most elevators."""
        candidates = sorted({f for pair in self.valid_pairs for f in pair if f != self.lobby})
        if not candidates:
            return self.lobby
        max_srv = max(self._serving_count.get(f, 0) for f in candidates)
        best_srv = [f for f in candidates if self._serving_count.get(f, 0) == max_srv]
        # Prefer a floor near ~60% of the candidate range (e.g. floor 12 in -2..20)
        lo, hi = self.building.floors.min_floor, self.building.floors.max_floor
        target = lo + 0.65 * (hi - lo)
        return min(best_srv, key=lambda f: (abs(f - target), f))

    def _poisson_times(self, rng: random.Random, n: int, duration_s: float) -> list[float]:
        """Exact homogeneous Poisson arrival times conditioned on ``n`` calls in ``[0, duration_s]``."""
        if n <= 0:
            return []
        if duration_s <= 0:
            return [0.0] * n
        rate = float(n) / float(duration_s)
        gaps = [rng.expovariate(rate) for _ in range(n + 1)]
        total = sum(gaps)
        if total <= 0:
            return [0.0] * n
        scale = float(duration_s) / total
        acc = 0.0
        times: list[float] = []
        for g in gaps[:n]:
            acc += g
            t = round(acc * scale, 3)
            if t > duration_s:
                t = round(duration_s, 3)
            times.append(t)
        times.sort()
        return times

    def _pick_from_buckets(
        self,
        rng: random.Random,
        buckets: list[tuple[float, list[tuple[int, int]]]],
    ) -> tuple[int, int]:
        active = [(w, pairs) for w, pairs in buckets if w > 0 and pairs]
        if not active:
            return rng.choice(self.valid_pairs)
        total_w = sum(w for w, _ in active)
        u = rng.random() * total_w
        cum = 0.0
        for w, pairs in active:
            cum += w
            if u <= cum:
                return rng.choice(pairs)
        return rng.choice(active[-1][1])

    def generate(
        self,
        num_requests: int = 100,
        duration_s: float = 600.0,
        scenario: str = "auto",
        hotspot_floor: Optional[int] = None,
        id_prefix: str = "R",
    ) -> list[Request]:
        """Generate ``num_requests`` chronologically sorted contract-valid requests."""
        if num_requests < 0:
            raise ValueError("num_requests must be >= 0")
        if duration_s < 0:
            raise ValueError("duration_s must be >= 0")
        if num_requests == 0:
            return []

        resolved = self.resolve_scenario(scenario)
        rng = random.Random(self.seed)
        times = self._poisson_times(rng, num_requests, duration_s)

        lobby = self.lobby
        vp = self.valid_pairs
        lobby_up = [(s, d) for s, d in vp if s == lobby and d > lobby]
        up_to_lobby = [(s, d) for s, d in vp if s > lobby and d == lobby]
        base_up = [(s, d) for s, d in vp if s < lobby and d >= lobby]
        to_base = [(s, d) for s, d in vp if s >= lobby and d < lobby]
        non_lobby = [(s, d) for s, d in vp if s != lobby and d != lobby]
        with_lobby = [(s, d) for s, d in vp if s == lobby or d == lobby]

        hot_f = self.default_hotspot_floor() if hotspot_floor is None else int(hotspot_floor)
        if not self.building.floors.contains(hot_f):
            raise ContractError("hotspot_floor %d is not in building floors" % hot_f)
        to_hot = [(s, d) for s, d in vp if d == hot_f]
        from_hot = [(s, d) for s, d in vp if s == hot_f]
        non_hot = [(s, d) for s, d in vp if s != hot_f and d != hot_f]

        mid_t = duration_s * 0.5
        requests: list[Request] = []
        for idx, t in enumerate(times, start=1):
            if resolved == "uniform":
                src, dst = rng.choice(vp)
            elif resolved == "morning_rush":
                src, dst = self._pick_from_buckets(
                    rng,
                    [
                        (0.62, lobby_up),
                        (0.14, base_up),
                        (0.14, non_lobby),
                        (0.08, up_to_lobby),
                        (0.02, to_base),
                    ],
                )
            elif resolved == "evening_rush":
                src, dst = self._pick_from_buckets(
                    rng,
                    [
                        (0.62, up_to_lobby),
                        (0.14, to_base),
                        (0.14, non_lobby),
                        (0.08, lobby_up),
                        (0.02, base_up),
                    ],
                )
            elif resolved == "interfloor":
                src, dst = self._pick_from_buckets(
                    rng,
                    [
                        (0.80, non_lobby),
                        (0.20, with_lobby),
                    ],
                )
            elif resolved == "conference_hotspot":
                if duration_s > 0 and t <= mid_t:
                    buckets = [(0.55, to_hot), (0.15, from_hot), (0.30, non_hot)]
                else:
                    buckets = [(0.15, to_hot), (0.55, from_hot), (0.30, non_hot)]
                src, dst = self._pick_from_buckets(rng, buckets)
            else:
                src, dst = rng.choice(vp)
            requests.append(Request("%s%d" % (id_prefix, idx), t, src, dst))

        return sort_requests(requests)

    def generate_to_csv(
        self,
        path: str,
        num_requests: int = 100,
        duration_s: float = 600.0,
        scenario: str = "auto",
        hotspot_floor: Optional[int] = None,
        id_prefix: str = "R",
    ) -> list[Request]:
        reqs = self.generate(
            num_requests=num_requests,
            duration_s=duration_s,
            scenario=scenario,
            hotspot_floor=hotspot_floor,
            id_prefix=id_prefix,
        )
        write_requests_csv(path, reqs)
        return reqs
