import copy
import json
import os

import pytest

from conftest import DATA, make_config_dict
from pc.config_loader import (CONTRACT_SCHEMA, ConfigLoader, ContractError, ContractValidator,
                              read_requests_csv, schema_errors, write_requests_csv)
from shared.models import Request, Response
from shared.physics import KinematicMotionModel, SimpleLinearMotionModel


def test_ariel_tower_is_valid(ariel_dict):
    assert ContractValidator.config_errors(ariel_dict) == []
    cfg = ConfigLoader.load(os.path.join(DATA, "example.config.json"))
    assert cfg.building.name == "Ariel Tower"
    assert len(cfg.building.elevators) == 4
    assert cfg.seed == 42
    assert cfg.building.lobby_floor() == 0


def test_schema_file_in_docs_matches_code():
    path = os.path.join(os.path.dirname(DATA), "docs", "elevator-contract.schema.json")
    with open(path, encoding="utf-8") as fh:
        assert json.load(fh) == json.loads(json.dumps(CONTRACT_SCHEMA))


def test_against_reference_jsonschema(ariel_dict):
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(ariel_dict, CONTRACT_SCHEMA)
    bad = copy.deepcopy(ariel_dict)
    bad["building"]["elevators"][0]["alpha"] = 1.5
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad, CONTRACT_SCHEMA)


@pytest.mark.parametrize("where", ["root", "building", "elevator", "boarding", "metadata"])
def test_rejects_unknown_keys(ariel_dict, where):
    d = copy.deepcopy(ariel_dict)
    target = {"root": d, "building": d["building"], "elevator": d["building"]["elevators"][0],
              "boarding": d["building"]["elevators"][0]["boarding_time_s"],
              "metadata": d["building"]["metadata"]}[where]
    target["gamma_max"] = 2.0  # algorithm params must never live in config.json
    errs = ContractValidator.config_errors(d)
    assert any("additional property 'gamma_max'" in e for e in errs)
    with pytest.raises(ContractError):
        ConfigLoader.load(d)


@pytest.mark.parametrize("mutate,expect", [
    (lambda d: d["building"]["elevators"][0].pop("door_open_s"), "missing required"),
    (lambda d: d["building"]["elevators"][0].__setitem__("max_persons", 0), "minimum"),
    (lambda d: d["building"]["elevators"][0].__setitem__("max_weight_kg", 0), "must be >"),
    (lambda d: d["building"]["elevators"][0].__setitem__("id", 5), "expected string"),
    (lambda d: d["building"].__setitem__("elevators", []), "at least 1"),
    (lambda d: d["building"].__setitem__("floors", [1, 1, 2]), "oneOf"),
    (lambda d: d["building"]["metadata"].__setitem__("building_type", "castle"), "oneOf" if False else "not in"),
    (lambda d: d.__setitem__("seed", 1.5), "expected integer"),
])
def test_schema_violations(ariel_dict, mutate, expect):
    d = copy.deepcopy(ariel_dict)
    mutate(d)
    errs = ContractValidator.config_errors(d)
    assert errs and any(expect in e for e in errs), errs


def test_rule1_unique_ids(ariel_dict):
    d = copy.deepcopy(ariel_dict)
    d["building"]["elevators"][1]["id"] = "E1"
    assert any(e.startswith("Rule 1") for e in ContractValidator.config_errors(d))


def test_rule2_subset(ariel_dict):
    d = copy.deepcopy(ariel_dict)
    d["building"]["elevators"][0]["floors"] = {"min": -2, "max": 25}
    assert any(e.startswith("Rule 2") for e in ContractValidator.config_errors(d))


def test_rule3_initial_floor(ariel_dict):
    d = copy.deepcopy(ariel_dict)
    d["building"]["elevators"][3]["initial_floor"] = 5  # express car does not serve 5
    assert any(e.startswith("Rule 3") for e in ContractValidator.config_errors(d))


def test_rule4_range(ariel_dict):
    d = copy.deepcopy(ariel_dict)
    d["building"]["elevators"][2]["floors"] = {"min": 10, "max": -2}
    assert any(e.startswith("Rule 4") for e in ContractValidator.config_errors(d))
    d = copy.deepcopy(ariel_dict)
    d["building"]["floors"] = {"min": 20, "max": -2}
    assert any(e.startswith("Rule 4") for e in ContractValidator.config_errors(d))


def test_rule5_boarding(ariel_dict):
    d = copy.deepcopy(ariel_dict)
    d["building"]["elevators"][0]["boarding_time_s"] = {"mean": 1.0, "std": 0.2, "min": 1.5}
    assert any(e.startswith("Rule 5") for e in ContractValidator.config_errors(d))


def test_rule6_requests(ariel_config):
    reqs = [Request("R1", 0.0, 0, 15), Request("R2", 1.0, 3, 3), Request("R3", 2.0, -2, 15)]
    errs = ContractValidator.request_errors(reqs, ariel_config)
    assert not any("'R1'" in e for e in errs)
    assert any("R2" in e and "src == dst" in e for e in errs)
    # -2 -> 15: E1/E2 serve both
    assert not any("'R3'" in e for e in errs)
    reqs = [Request("R4", 0.0, 5, 15)]
    assert ContractValidator.request_errors(reqs, ariel_config) == []


def test_rule6_unreachable_pair():
    from pc.config_loader import ConfigLoader
    d = make_config_dict(m=2, lo=0, hi=10)
    d["building"]["elevators"][0]["floors"] = {"min": 0, "max": 5}
    d["building"]["elevators"][1]["floors"] = [0, 6, 7, 8, 9, 10]
    cfg = ConfigLoader.load(d)
    errs = ContractValidator.request_errors([Request("R1", 0, 3, 8)], cfg)
    assert errs and errs[0].startswith("Rule 6")


def test_rule7_lobby(ariel_dict):
    d = copy.deepcopy(ariel_dict)
    d["building"]["metadata"]["lobby_floor"] = 30
    assert any(e.startswith("Rule 7") for e in ContractValidator.config_errors(d))


def test_rule8_responses(ariel_config):
    r = Request("R1", 0.0, 0, 5)
    assert ContractValidator.response_errors([(r, Response("R1", "E1"))], ariel_config) == []
    errs = ContractValidator.response_errors([(r, Response("R1", "E4"))], ariel_config)
    assert errs and errs[0].startswith("Rule 8")
    errs = ContractValidator.response_errors([(r, Response("R1", "E9"))], ariel_config)
    assert errs and "unknown elevator" in errs[0]


def test_flexible_mode_legacy_ariel_format():
    path = os.path.join(DATA, "ariel_legacy_flexible.json")
    with pytest.raises(ContractError):
        ConfigLoader.load(path, strict=True)
    cfg = ConfigLoader.load(path, strict=False)
    b = cfg.building
    assert b.floors.min_floor == -2 and b.floors.max_floor == 10
    e0, e1, e2 = b.elevators
    assert e0.id == "0"
    assert isinstance(e0.motion, SimpleLinearMotionModel)
    assert e0.motion.travel_time(2) == pytest.approx(3 + 4 + 3)
    # door times supplied, no boarding -> doors as given, no dwell
    assert e0.stop_time_estimate(1, 1) == pytest.approx(4.0)
    # nothing supplied -> 10 s default door stop cycle
    assert e2.stop_time_estimate(0, 0) == pytest.approx(10.0)
    assert e2.stop_time_estimate(3, 2) == pytest.approx(10.0)
    assert e2.initial_floor == 0


def test_flexible_mode_with_acceleration_uses_kinematics():
    d = {"floors": {"min": 0, "max": 5},
         "elevators": [{"id": "A", "speed": 1.0, "acceleration": 0.5}]}
    cfg = ConfigLoader.load(d, strict=False)
    assert isinstance(cfg.building.elevators[0].motion, KinematicMotionModel)
    assert cfg.building.elevators[0].door_open_s == 2.0


def test_flexible_accepts_valid_contract(ariel_dict):
    cfg = ConfigLoader.load(copy.deepcopy(ariel_dict), strict=False)
    assert cfg.to_dict() == ariel_dict


def test_requests_csv_round_trip(tmp_path):
    reqs = [Request("R2", 5.5, 3, 0), Request("R1", 1.25, 0, 7), Request("R3", 5.5, 1, 2)]
    p = tmp_path / "requests.csv"
    write_requests_csv(str(p), reqs)
    text = p.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "request_id,time_s,src,dst"
    back = read_requests_csv(str(p))
    assert [r.request_id for r in back] == ["R1", "R2", "R3"]
    assert back[0].time_s == 1.25


def test_requests_csv_bad_header():
    with pytest.raises(ContractError):
        read_requests_csv("id,time,src,dst\nR1,0,0,1\n")
