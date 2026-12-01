"""Optional print settings (walls, infill, infill pattern, top and bottom layers) on both manufacturing paths.

A caller that sends none of them gets exactly the profile and strength-tier behaviour as before.
"""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main
from tests.test_project_api_compat import project_client, project_request  # noqa: F401 - fixtures
from tests.test_slice_api import auth, client, fake_orca, read_recorded_invocations, slice_request, write_box_stl  # noqa: F401 - fixtures

CUSTOM = {"wall_loops": "4", "sparse_infill_density": "30", "sparse_infill_pattern": "gyroid", "top_shell_layers": "6", "bottom_shell_layers": "5"}


def sliced_process(tmp_path: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch, **fields):
    record = tmp_path / "orca-calls.jsonl"
    monkeypatch.setenv("FAKE_ORCA_RECORD", str(record))
    stl = write_box_stl(tmp_path / "cube.stl", 20, 20, 20)
    response = slice_request(client, stl, **fields)
    assert response.status_code == 200, response.text
    return response.json(), read_recorded_invocations(record)[0]["process"]


def test_slice_without_settings_keeps_the_tier_and_profile_values(client: TestClient, fake_orca, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = json.loads((main.MATERIALS["pla"]["process"]).read_text(encoding="utf-8"))
    body, process = sliced_process(tmp_path, client, monkeypatch)
    assert process["wall_loops"] == "3" and process["sparse_infill_density"] == "20%"
    for key in ("sparse_infill_pattern", "top_shell_layers", "bottom_shell_layers", "top_shell_thickness", "bottom_shell_thickness"):
        assert process[key] == base[key], key
    effective = body["effective_process"]
    assert effective["wall_loops"] == 3 and effective["infill_percent"] == 20
    assert effective["infill_pattern"] == base["sparse_infill_pattern"]
    assert effective["top_shell_layers"] == int(base["top_shell_layers"]) and effective["bottom_shell_layers"] == int(base["bottom_shell_layers"])
    assert effective["top_shell_thickness_mm"] == float(base["top_shell_thickness"])
    assert not set(CUSTOM) & set(body["request"])


def test_slice_uses_and_echoes_every_setting(client: TestClient, fake_orca, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    body, process = sliced_process(tmp_path, client, monkeypatch, strength="prototype", **CUSTOM)
    assert process["wall_loops"] == "4"
    assert process["sparse_infill_density"] == "30%"
    assert process["sparse_infill_pattern"] == "gyroid"
    assert process["top_shell_layers"] == "6" and process["bottom_shell_layers"] == "5"
    # a minimum thickness in the profile would silently add layers to the number that was asked for
    assert process["top_shell_thickness"] == "0" and process["bottom_shell_thickness"] == "0"
    assert body["request"]["strength"] == "prototype"
    assert {key: body["request"][key] for key in CUSTOM} == {"wall_loops": 4, "sparse_infill_density": 30, "sparse_infill_pattern": "gyroid", "top_shell_layers": 6, "bottom_shell_layers": 5}
    effective = body["effective_process"]
    assert (effective["wall_loops"], effective["infill_percent"], effective["infill_pattern"]) == (4, 30, "gyroid")
    assert (effective["top_shell_layers"], effective["bottom_shell_layers"], effective["top_shell_thickness_mm"], effective["bottom_shell_thickness_mm"]) == (6, 5, 0.0, 0.0)


def test_each_setting_stands_alone(client: TestClient, fake_orca, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = json.loads((main.MATERIALS["pla"]["process"]).read_text(encoding="utf-8"))
    body, process = sliced_process(tmp_path, client, monkeypatch, top_shell_layers="9")
    assert process["top_shell_layers"] == "9" and process["top_shell_thickness"] == "0"
    assert process["bottom_shell_layers"] == base["bottom_shell_layers"] and process["bottom_shell_thickness"] == base["bottom_shell_thickness"]
    assert process["wall_loops"] == "3" and process["sparse_infill_density"] == "20%"
    assert [key for key in CUSTOM if key in body["request"]] == ["top_shell_layers"]


def test_full_infill_uses_a_pattern_the_slicer_allows_at_that_density(client: TestClient, fake_orca, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    body, process = sliced_process(tmp_path, client, monkeypatch, sparse_infill_density="100", sparse_infill_pattern="gyroid")
    assert process["sparse_infill_density"] == "100%" and process["sparse_infill_pattern"] == "zig-zag"
    assert body["effective_process"]["infill_pattern"] == "zig-zag"


@pytest.mark.parametrize("fields", [
    {"wall_loops": "1"}, {"wall_loops": "9"}, {"sparse_infill_density": "9"}, {"sparse_infill_density": "101"},
    {"sparse_infill_pattern": "honeycomb"}, {"top_shell_layers": "1"}, {"top_shell_layers": "16"}, {"bottom_shell_layers": "1"}, {"bottom_shell_layers": "16"},
])
def test_values_outside_the_ranges_are_refused_before_slicing(client: TestClient, fake_orca, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fields):
    record = tmp_path / "orca-calls.jsonl"
    monkeypatch.setenv("FAKE_ORCA_RECORD", str(record))
    stl = write_box_stl(tmp_path / "cube.stl", 20, 20, 20)
    response = slice_request(client, stl, **fields)
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "INVALID_PARAMETER"
    assert next(iter(fields)) in response.json()["detail"]["detail"]
    assert not record.exists()


@pytest.mark.parametrize("fields", [{"wall_loops": "2"}, {"wall_loops": "8"}, {"sparse_infill_density": "10"}, {"top_shell_layers": "2"}, {"bottom_shell_layers": "15"}])
def test_the_ends_of_each_range_are_accepted(client: TestClient, fake_orca, tmp_path: Path, fields):
    assert slice_request(client, write_box_stl(tmp_path / "cube.stl", 20, 20, 20), **fields).status_code == 200


@pytest.mark.parametrize("material", ["tpu", "tpu-85a", "tpu-58d"])
def test_flexible_materials_stop_at_half_infill_and_keep_their_pattern(client: TestClient, fake_orca, tmp_path: Path, material: str):
    stl = write_box_stl(tmp_path / "cube.stl", 20, 20, 20)
    assert slice_request(client, stl, material=material, sparse_infill_density="50").status_code == 200
    for fields in ({"sparse_infill_density": "55"}, {"sparse_infill_pattern": "gyroid"}):
        response = slice_request(client, stl, material=material, **fields)
        assert response.status_code == 422 and response.json()["detail"]["code"] == "INVALID_PARAMETER", response.text


def test_project_takes_the_same_settings_and_reports_them(project_client, fake_orca, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    record = tmp_path / "orca-calls.jsonl"
    monkeypatch.setenv("FAKE_ORCA_RECORD", str(record))
    stl = write_box_stl(tmp_path / "cube.stl", 20, 20, 20)
    response = project_request(project_client, stl, **CUSTOM)
    assert response.status_code == 200, response.text
    processes = [call["process"] for call in read_recorded_invocations(record) if call["process"]]
    assert processes and all(process["wall_loops"] == "4" and process["sparse_infill_density"] == "30%" and process["top_shell_layers"] == "6" and process["top_shell_thickness"] == "0" for process in processes)
    body = response.json()
    assert body["request"]["wall_loops"] == 4 and body["request"]["bottom_shell_layers"] == 5
    assert body["effective_process"]["infill_pattern"] == "gyroid" and body["effective_process"]["top_shell_layers"] == 6


def test_project_refuses_bad_settings(project_client, fake_orca, tmp_path: Path):
    response = project_request(project_client, write_box_stl(tmp_path / "cube.stl", 20, 20, 20), wall_loops="20")
    assert response.status_code == 422 and response.json()["detail"]["code"] == "INVALID_PARAMETER"


def test_health_says_which_settings_are_accepted(client: TestClient, fake_orca):
    assert client.get("/health", headers=auth()).json()["print_settings"] == {
        "wall_loops": {"min": 2, "max": 8},
        "sparse_infill_density": {"min": 10, "max": 100},
        "sparse_infill_pattern": ["gyroid"],
        "top_shell_layers": {"min": 2, "max": 15},
        "bottom_shell_layers": {"min": 2, "max": 15},
        "flexible_max_infill_density": 50,
    }
