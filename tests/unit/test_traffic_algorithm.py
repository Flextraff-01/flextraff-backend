"""TrafficCalculator: the real algorithm, no mocks (T6). Covers audit items C1-C7 and M4/M5."""

import itertools
import random

import pytest

from app.services.traffic_calculator import TrafficCalculator

calc = TrafficCalculator()


def check_invariants(c, counts, greens, cycle, fixed=None):
    assert len(greens) == 4 and all(isinstance(g, int) for g in greens)
    assert all(c.min_time <= g <= c.max_time for g in greens)
    assert sum(greens) + 4 * c.yellow_time == cycle
    for i, j in itertools.permutations(range(4), 2):
        if fixed and (i in fixed or j in fixed):
            continue
        if counts[i] > counts[j]:
            assert greens[i] + 1 >= greens[j], (counts, greens)


def test_all_light_lanes_get_equal_minimum_and_short_cycle():
    # C1: was [15, 15, 15, 75] with the rounding remainder dumped on the West lane
    greens, cycle = calc.calculate_green_times([0, 0, 0, 0])
    assert greens == [15, 15, 15, 15]
    assert cycle == 80  # C7: short cycle when nobody is waiting

    greens, _ = calc.calculate_green_times([8, 12, 6, 10])
    assert greens == [15, 15, 15, 15]


def test_single_heavy_lane_overflow_shortens_cycle_instead_of_feeding_empty_lanes():
    # C2: was [90, 15, 15, 60] (an empty lane got 60 s)
    greens, cycle = calc.calculate_green_times([200, 0, 0, 0])
    assert greens == [90, 15, 15, 15]
    assert cycle == 135 + 20


def test_light_threshold_is_a_vehicle_count_not_min_time():
    # C3: changing min_time must not change what counts as "light traffic"
    c = TrafficCalculator(min_time=20, min_vehicles=15)
    greens, _ = c.calculate_green_times([16, 0, 0, 0])
    assert greens[0] > 20  # 16 vehicles is heavy regardless of min_time = 20


def test_proportional_split_is_single_pass_and_proportional():
    # C4
    greens, cycle = calc.calculate_green_times([50, 25, 25, 0])
    assert cycle == 140
    assert greens[3] == 15
    assert abs(greens[0] - 2 * greens[1]) <= 1
    assert greens[1] == greens[2]


def test_cycle_grows_with_ceiling_over_100_vehicles():
    # C7: 101 vehicles starts a new 10 s block
    assert calc.green_cycle_length([25, 25, 25, 25]) == 120
    assert calc.green_cycle_length([26, 25, 25, 25]) == 130
    assert calc.green_cycle_length([200, 200, 200, 200]) == 180


def test_yellow_time_comes_from_junction():
    # C6
    c = TrafficCalculator(yellow_time=4)
    greens, cycle = c.calculate_green_times([30, 30, 30, 30])
    assert cycle == sum(greens) + 16
    assert c.get_algorithm_info()["total_yellow_time_per_cycle"] == 16


def test_fixed_static_lane_keeps_totals_consistent():
    # M5: a dead sensor lane gets the static time and the rest is allocated around it
    greens, cycle = calc.calculate_green_times([50, 0, 30, 20], fixed_lanes={1: 25})
    assert greens[1] == 25
    assert sum(greens) + 20 == cycle
    assert greens[0] > greens[2] > greens[3]


def test_fallback_plan_is_a_sane_fixed_cycle():
    # M4: was 4 x 90 + 20 = 380 s
    greens, cycle = calc.fallback_plan()
    assert greens == [25, 25, 25, 25]
    assert cycle == 120


def test_base_cycle_shorter_than_minimums_is_stretched():
    c = TrafficCalculator(min_time=69, max_time=79, base_cycle_time=120)
    greens, cycle = c.calculate_green_times([40, 40, 40, 40])
    assert all(69 <= g <= 79 for g in greens)


@pytest.mark.parametrize("bad", [[1, 2, 3], [1, 2, 3, 4, 5], [-1, 0, 0, 0], None])
def test_input_validation(bad):
    with pytest.raises(ValueError):
        calc.calculate_green_times(bad)


def test_randomised_invariants():
    rng = random.Random(1234)
    for _ in range(2000):
        counts = [rng.choice([0, rng.randint(0, 20), rng.randint(0, 300)]) for _ in range(4)]
        greens, cycle = calc.calculate_green_times(counts)
        check_invariants(calc, counts, greens, cycle)
        assert calc.validate_calculation(counts, greens, cycle)


def test_randomised_invariants_with_static_lanes():
    rng = random.Random(99)
    for _ in range(1000):
        counts = [rng.randint(0, 150) for _ in range(4)]
        fixed = {rng.randrange(4): 25}
        greens, cycle = calc.calculate_green_times(counts, fixed_lanes=fixed)
        check_invariants(calc, counts, greens, cycle, fixed)
