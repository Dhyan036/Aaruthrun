"""Regression tests for the retry guard (backend/api/idempotency.py).

The HMI retries a command when the network gives no answer. It reuses one
X-Request-Id for every try, so the server must replay the first answer instead
of running the command again. These tests fail if that guard breaks.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from backend.core.config import DEFAULT_CONFIG_PATH
from backend.core.recipes import RECIPES_DIR
from backend.main import create_app

PROGRAM = {
    "name": "retry_guard_prog",
    "description": "Retry guard test program",
    "cycle_count": 1,
    "batch_pause_s": 0.0,
    "ball_count": 7,
}


def _make_env(tmp_path: Path) -> tuple[Path, Path]:
    raw_cfg = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    raw_cfg["machine"]["mode"] = "sim"
    raw_cfg["machine"]["active_recipe"] = "default"
    raw_cfg["logging"]["sqlite_path"] = str(tmp_path / "test.db")
    raw_cfg["logging"]["serial_log_dir"] = str(tmp_path / "serial")
    raw_cfg["logging"]["images_dir"] = str(tmp_path / "images")
    cfg_path = tmp_path / "machine.yaml"
    cfg_path.write_text(yaml.safe_dump(raw_cfg), encoding="utf-8")

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir(parents=True, exist_ok=True)
    default_yaml = yaml.safe_load((RECIPES_DIR / "default.yaml").read_text(encoding="utf-8"))
    (recipes_dir / "default.yaml").write_text(yaml.safe_dump(default_yaml), encoding="utf-8")
    return cfg_path, recipes_dir


def test_same_request_id_is_replayed_and_runs_once(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=5.0)

    with TestClient(app) as client:
        headers = {"X-Request-Id": "retry-guard-1"}

        first = client.post("/recipes", json=PROGRAM, headers=headers)
        assert first.status_code == 200, first.text

        second = client.post("/recipes", json=PROGRAM, headers=headers)
        assert second.status_code == 200, second.text
        assert second.headers.get("x-request-replayed") == "1"
        assert second.json() == first.json()

        # The program exists once. A second real run would have rejected it
        # with "already exists", so a clean 200 on the retry proves one run.
        assert (recipes_dir / "retry_guard_prog.yaml").exists()
        names = client.get("/recipes").json()["recipes"]
        assert names.count("retry_guard_prog") == 1

        # The guard is keyed by X-Request-Id. A new id really runs the command
        # again, and the second create is then refused.
        third = client.post("/recipes", json=PROGRAM, headers={"X-Request-Id": "retry-guard-2"})
        assert third.status_code == 422
        assert third.headers.get("x-request-replayed") is None
        assert "already exists" in third.json()["detail"]


def test_without_request_id_every_call_runs(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=5.0)

    with TestClient(app) as client:
        assert client.post("/recipes", json=PROGRAM).status_code == 200
        again = client.post("/recipes", json=PROGRAM)
        assert again.status_code == 422
        assert again.headers.get("x-request-replayed") is None


def test_read_requests_are_not_replayed(tmp_path: Path) -> None:
    cfg_path, recipes_dir = _make_env(tmp_path)
    app = create_app(config_path=cfg_path, recipes_dir=recipes_dir, sim_speed_multiplier=5.0)

    with TestClient(app) as client:
        headers = {"X-Request-Id": "retry-guard-read"}
        for _ in range(2):
            res = client.get("/recipes/default", headers=headers)
            assert res.status_code == 200
            assert res.headers.get("x-request-replayed") is None
