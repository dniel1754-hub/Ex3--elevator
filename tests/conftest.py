import copy
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

DATA = os.path.join(ROOT, "data")


def _elevator(eid, floors, initial=0, speed=2.0, accel=1.0, persons=13, weight=1000.0):
    return {
        "id": eid,
        "floors": floors,
        "initial_floor": initial,
        "max_weight_kg": weight,
        "max_persons": persons,
        "door_open_s": 2.0,
        "door_close_s": 2.0,
        "max_speed_floors_per_s": speed,
        "acceleration_floors_per_s2": accel,
        "boarding_time_s": {"mean": 1.2, "std": 0.4, "min": 0.5},
    }


def make_config_dict(m=2, lo=0, hi=15, building_type="office", persons=13, seed=1):
    return {
        "seed": seed,
        "building": {
            "name": "Test Building M%d" % m,
            "floors": {"min": lo, "max": hi},
            "metadata": {"building_type": building_type, "lobby_floor": max(lo, 0)},
            "elevators": [_elevator("E%d" % (i + 1), {"min": lo, "max": hi}, initial=max(lo, 0),
                                    persons=persons) for i in range(m)],
        },
    }


@pytest.fixture
def ariel_dict():
    with open(os.path.join(DATA, "example.config.json"), encoding="utf-8") as fh:
        return json.load(fh)


@pytest.fixture
def ariel_config(ariel_dict):
    from pc.config_loader import ConfigLoader
    return ConfigLoader.load(copy.deepcopy(ariel_dict))


@pytest.fixture
def config_factory():
    from pc.config_loader import ConfigLoader

    def factory(**kw):
        return ConfigLoader.load(make_config_dict(**kw))

    return factory
