"""
Traffic calculator: adaptive green-time allocation for a 4-approach junction.

Model (C3, C4, C7)
------------------
1. Light-traffic threshold: an approach with <= `min_vehicles` queued vehicles
   is "light" and gets `min_time` seconds of green. This is a vehicle count,
   separate from `min_time` (a duration).
2. Green cycle length:
   * every approach light  -> short cycle, 4 x min_time (no long reds for nobody)
   * total <= 100 vehicles -> base_cycle_time
   * total > 100           -> base + 10 s per started block of 10 vehicles over 100
   capped at `max_green_cycle`.
3. Heavy approaches share what is left in proportion to their counts, in a
   single pass, bounded to [min_time, max_time]. Time freed by a lane that hit
   max_time is redistributed to the other heavy lanes; if every heavy lane is
   at max_time the cycle is shortened rather than giving green to empty lanes
   (C2).
4. Rounding uses the largest-remainder method so the seconds always add up and
   no single lane absorbs the rounding error (C1).
5. Total cycle = sum(green) + 4 x yellow_time, with the junction's own yellow
   time (C6).

`fixed_lanes` pins approaches whose sensor is down to a static green time and
allocates the rest of the cycle around them, so the published plan and the
logged cycle time always agree (M5).

The calculator is pure: no I/O, no database (C5). Callers log what they need.
"""

import math
from typing import Dict, List, Optional, Sequence, Tuple

NUM_LANES = 4
ALGORITHM_VERSION = "v2.1"


class TrafficCalculator:
    def __init__(
        self,
        min_time: int = 15,
        max_time: int = 90,
        base_cycle_time: int = 120,
        yellow_time: int = 5,
        min_vehicles: int = 15,
        max_green_cycle: int = 180,
        static_green_time: int = 25,
    ):
        if not (0 < min_time <= max_time):
            raise ValueError("Require 0 < min_time <= max_time")
        if yellow_time < 0:
            raise ValueError("yellow_time must be >= 0")
        self.min_time = int(min_time)
        self.max_time = int(max_time)
        # A base shorter than min_time for every lane cannot be honoured; stretch it
        self.base_cycle_time = int(max(base_cycle_time, NUM_LANES * min_time))
        self.yellow_time = int(yellow_time)
        self.min_vehicles = int(min_vehicles)
        self.max_green_cycle = int(max(max_green_cycle, self.base_cycle_time))
        self.static_green_time = int(min(max(static_green_time, min_time), max_time))

    # ── Public API ───────────────────────────────────────────────────────────

    def calculate_green_times(
        self,
        lane_counts: Sequence[int],
        fixed_lanes: Optional[Dict[int, int]] = None,
    ) -> Tuple[List[int], int]:
        """Return (green_times, total_cycle_time_including_yellow)."""
        counts = self._validate_counts(lane_counts)
        fixed = {i: self._clamp(t) for i, t in (fixed_lanes or {}).items() if 0 <= i < NUM_LANES}

        green_cycle = self.green_cycle_length(
            [c for i, c in enumerate(counts) if i not in fixed], len(fixed)
        )

        alloc: Dict[int, float] = dict(fixed)
        heavy = []
        for i, c in enumerate(counts):
            if i in fixed:
                continue
            if c <= self.min_vehicles:
                alloc[i] = self.min_time
            else:
                heavy.append(i)

        remaining = green_cycle - sum(alloc.values())
        alloc.update(self._bounded_proportional(heavy, counts, remaining))

        greens = self._round(alloc)
        return greens, sum(greens) + NUM_LANES * self.yellow_time

    def green_cycle_length(self, dynamic_counts: Sequence[int], n_fixed: int = 0) -> int:
        """Green seconds for one cycle (excludes yellow)."""
        floor = NUM_LANES * self.min_time
        if all(c <= self.min_vehicles for c in dynamic_counts):
            # Short cycle; static lanes still get their pinned time
            return floor + n_fixed * (self.static_green_time - self.min_time)
        total = sum(dynamic_counts)
        if total <= 100:
            cycle = self.base_cycle_time
        else:
            cycle = self.base_cycle_time + math.ceil((total - 100) / 10) * 10
        return max(floor, min(cycle, self.max_green_cycle))

    def fallback_plan(self) -> Tuple[List[int], int]:
        """Fixed-time plan the edge controller runs when it has no fresh plan (M4).

        Every approach gets `static_green_time` (default 25 s), which with 5 s
        yellows is a 120 s cycle, instead of the old 4 x 90 s + 20 = 380 s.
        """
        greens = [self.static_green_time] * NUM_LANES
        return greens, sum(greens) + NUM_LANES * self.yellow_time

    def validate_calculation(self, lane_counts: Sequence[int], green_times: Sequence[int], cycle_time: int) -> bool:
        if len(green_times) != NUM_LANES:
            return False
        if any(t < self.min_time or t > self.max_time for t in green_times):
            return False
        if sum(green_times) + NUM_LANES * self.yellow_time != cycle_time:
            return False
        # More vehicles never means noticeably less green (1 s rounding slack)
        for i in range(NUM_LANES):
            for j in range(NUM_LANES):
                if lane_counts[i] > lane_counts[j] and green_times[i] + 1 < green_times[j]:
                    return False
        return True

    def get_algorithm_info(self) -> dict:
        return {
            "algorithm_version": ALGORITHM_VERSION,
            "algorithm_name": "FlexTraff adaptive green split",
            "min_green_time": self.min_time,
            "max_green_time": self.max_time,
            "base_cycle_time": self.base_cycle_time,
            "max_green_cycle": self.max_green_cycle,
            "light_traffic_threshold_vehicles": self.min_vehicles,
            "yellow_light_time_per_lane": self.yellow_time,
            "total_yellow_time_per_cycle": NUM_LANES * self.yellow_time,
            "static_green_time": self.static_green_time,
            "description": (
                "Light approaches get the minimum green; heavy approaches share the rest of the "
                "cycle in proportion to their queues, bounded to [min, max]. Short cycle when all "
                "approaches are light; longer cycle above 100 vehicles."
            ),
        }

    # ── Internals ────────────────────────────────────────────────────────────

    def _validate_counts(self, lane_counts: Sequence[int]) -> List[int]:
        if lane_counts is None or len(lane_counts) != NUM_LANES:
            raise ValueError("Lane counts must contain exactly 4 values")
        counts = []
        for c in lane_counts:
            if isinstance(c, bool) or not isinstance(c, (int, float)) or c < 0:
                raise ValueError("Lane counts must be non-negative numbers")
            counts.append(int(c))
        return counts

    def _clamp(self, t: float) -> int:
        return int(min(max(t, self.min_time), self.max_time))

    def _bounded_proportional(self, lanes: List[int], counts: List[int], budget: float) -> Dict[int, float]:
        """Split `budget` over `lanes` by count, each within [min_time, max_time]."""
        out: Dict[int, float] = {}
        active = list(lanes)
        while active:
            weight = sum(counts[i] for i in active)
            share = {i: budget * counts[i] / weight for i in active}
            over = [i for i in active if share[i] > self.max_time]
            under = [i for i in active if share[i] < self.min_time]
            if not over and not under:
                out.update(share)
                break
            for i in over or under:  # pin one side at a time, then re-split
                out[i] = self.max_time if i in over else self.min_time
                budget -= out[i]
                active.remove(i)
        # If every heavy lane is pinned at max, the cycle simply comes out shorter (C2)
        return out

    def _round(self, alloc: Dict[int, float]) -> List[int]:
        """Largest-remainder rounding that keeps the integer total and the bounds."""
        target = round(sum(alloc.values()))
        floors = {i: math.floor(alloc[i]) for i in range(NUM_LANES)}
        shortfall = target - sum(floors.values())
        order = sorted(range(NUM_LANES), key=lambda i: (alloc[i] - floors[i], alloc[i]), reverse=True)
        for i in order:
            if shortfall <= 0:
                break
            if floors[i] < self.max_time:
                floors[i] += 1
                shortfall -= 1
        return [int(min(max(floors[i], self.min_time), self.max_time)) for i in range(NUM_LANES)]
