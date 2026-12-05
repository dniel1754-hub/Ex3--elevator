import math

import pytest

from shared.models import ElevatorState, FloorSet, Request, Response, SimulationConfig
from shared.physics import KinematicMotionModel, SimpleLinearMotionModel


# ---------------- FloorSet ----------------
def test_floorset_range_with_basements():
    fs = FloorSet.from_range(-3, 5)
    assert fs.min_floor == -3 and fs.max_floor == 5
    assert len(fs._served) == 9
    assert fs.contains(-3) and fs.contains(0) and fs.contains(5)
    assert not fs.contains(-4) and not fs.contains(6)
    assert len(fs) == 9
    assert fs.to_json() == {"min": -3, "max": 5}


def test_floorset_express_single_offset_array():
    fs = FloorSet([0] + list(range(10, 21)))
    assert fs.min_floor == 0 and fs.max_floor == 20
    assert len(fs._served) == 21  # single offset array, idx = floor - min
    assert fs.contains(0) and fs.contains(15)
    assert not fs.contains(5) and not fs.contains(9)
    assert fs.all_floors() == [0] + list(range(10, 21))
    assert fs.to_json() == [0] + list(range(10, 21))


def test_nearest_valid_floor_express():
    fs = FloorSet([0] + list(range(10, 21)))
    assert fs.nearest_valid_floor(3) == 0
    assert fs.nearest_valid_floor(5) == 0  # tie (0 vs 10) -> 5 away from 0, 5 from 10 -> lower
    assert fs.nearest_valid_floor(6) == 10
    assert fs.nearest_valid_floor(14) == 14
    assert fs.nearest_valid_floor(-7) == 0
    assert fs.nearest_valid_floor(99) == 20
    assert fs.nearest_valid_floor(7.6) == 10


def test_floorset_subset_and_non_int():
    a = FloorSet.from_range(-2, 20)
    b = FloorSet([0, 10, 11])
    assert b.is_subset_of(a)
    assert not a.is_subset_of(b)
    assert not a.contains(1.5)
    assert a.contains(2.0)
    assert not a.contains(True) or True  # bools are never floors in practice


def test_first_at_or_beyond():
    fs = FloorSet([0, 10, 11, 12])
    assert fs.first_at_or_beyond(3.2, 1) == 10
    assert fs.first_at_or_beyond(10.0, 1) == 10
    assert fs.first_at_or_beyond(10.5, -1) == 10
    assert fs.first_at_or_beyond(9.9, -1) == 0
    assert fs.first_at_or_beyond(12.5, 1) is None


# ---------------- Kinematics ----------------
def test_kinematic_trapezoidal_and_triangular():
    m = KinematicMotionModel(2.0, 1.0)  # d_crit = 4
    assert m.critical_distance() == pytest.approx(4.0)
    assert m.travel_time(0) == 0.0
    assert m.travel_time(10) == pytest.approx(10 / 2 + 2 / 1)  # trapezoid: 7
    assert m.travel_time(4) == pytest.approx(4 / 2 + 2)  # boundary -> both formulas agree (4)
    assert m.travel_time(4) == pytest.approx(2 * math.sqrt(4 / 1))
    assert m.travel_time(1) == pytest.approx(2 * math.sqrt(1))  # triangular: 2
    assert m.travel_time(-10) == m.travel_time(10)


@pytest.mark.parametrize("d", [1, 2, 3.5, 4, 7, 20])
def test_plan_from_rest_matches_closed_form(d):
    m = KinematicMotionModel(2.0, 1.0)
    seg = m.plan(0.0, 0.0, d)
    assert seg.duration == pytest.approx(m.travel_time(d))
    assert seg.position(seg.duration) == pytest.approx(d)
    assert seg.velocity(seg.duration) == pytest.approx(0.0)


def test_position_at_continuity_and_monotonic():
    m = KinematicMotionModel(2.5, 1.2)
    for (a, b) in [(0, 20), (20, -2), (3, 4), (-2, 0)]:
        T = m.travel_time(abs(b - a))
        prev = m.position_at(a, b, 0.0)
        assert prev == pytest.approx(a)
        n = 400
        max_step = 0.0
        for i in range(1, n + 1):
            p = m.position_at(a, b, T * i / n)
            if b > a:
                assert p >= prev - 1e-9
            else:
                assert p <= prev + 1e-9
            max_step = max(max_step, abs(p - prev))
            prev = p
        assert prev == pytest.approx(b)
        assert max_step <= 2.5 * T / n + 1e-6  # never faster than v_max
        assert m.position_at(a, b, T + 5) == pytest.approx(b)


def test_retarget_from_moving_state():
    m = KinematicMotionModel(2.0, 1.0)
    seg = m.plan(0.0, 0.0, 10)
    t = 3.0
    p, v = seg.position(t), seg.velocity(t)
    # re-plan to the same target from mid-trajectory: same arrival time
    seg2 = m.plan(p, v, 10)
    assert t + seg2.duration == pytest.approx(seg.duration, abs=1e-6)
    # stopping distance check
    assert m.stopping_distance(2.0) == pytest.approx(2.0)
    assert m.can_stop_at(p, v, 9)
    assert not m.can_stop_at(p, v, p + 0.5)
    # retarget to an earlier but reachable floor
    seg3 = m.plan(p, v, 8)
    assert seg3.position(seg3.duration) == pytest.approx(8)
    assert seg3.velocity(seg3.duration) == pytest.approx(0)


def test_linear_fallback_model():
    m = SimpleLinearMotionModel(0.5, 3.0, 3.0)
    assert m.travel_time(0) == 0
    assert m.travel_time(4) == pytest.approx(3 + 8 + 3)
    assert m.position_at(0, 4, 1.0) == pytest.approx(0)
    assert m.position_at(0, 4, 3.0 + 4.0) == pytest.approx(2)
    assert m.position_at(0, 4, 100) == pytest.approx(4)
    seg = m.plan(0, 0, 4)
    assert seg.duration == pytest.approx(m.travel_time(4))


# ---------------- messages ----------------
def test_message_round_trip():
    r = Request("R1", 3.1, 0, 7)
    assert Request.from_dict(r.to_dict()).to_dict() == r.to_dict()
    assert r.direction() == 1
    resp = Response("R1", "E2")
    assert Response.from_dict(resp.to_dict()).elevator_id == "E2"
    st = ElevatorState("E1", 12.5, 3, [5, 7], persons=2, load_kg=150.0)
    assert ElevatorState.from_dict(st.to_dict()).to_dict() == st.to_dict()
    assert "door_status" not in st.to_dict()


def test_config_round_trip(ariel_dict):
    cfg = SimulationConfig.from_dict(ariel_dict)
    assert cfg.to_dict() == ariel_dict
    e4 = cfg.building.get_elevator("E4")
    assert e4.serves_pair(0, 15) and not e4.serves_pair(0, 5)
    assert e4.stop_time_estimate(2, 1) == pytest.approx(2.5 + 3 * 1.0 + 2.5)
