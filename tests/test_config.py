"""Configuration and generated-contracts validation tests."""

from __future__ import annotations

from copy import deepcopy

import pytest
import yaml

from backend.config import CONFIG_PATH, AppConfig, get_config
from tools.gen_contracts import OUTPUT, render_js


def test_shipped_config_loads() -> None:
    get_config.cache_clear()
    config = get_config()
    assert isinstance(config, AppConfig)
    assert config.serial.baud == 115200
    assert config.wifi.channel == 6
    assert config.survey.max_gap_m == 2.0
    assert config.spatial.min_points_for_model == 8
    assert config.api.port == 8000


def test_tx_must_fit_inside_room() -> None:
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    bad = deepcopy(raw)
    bad["tx"]["x"] = 999.0
    with pytest.raises(ValueError):
        AppConfig.model_validate(bad)


def test_survey_thresholds_must_be_ordered() -> None:
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    bad = deepcopy(raw)
    bad["survey"]["weak_below_dbm"] = -50.0
    with pytest.raises(ValueError):
        AppConfig.model_validate(bad)


def test_generated_dashboard_contract_is_current() -> None:
    assert OUTPUT.read_text(encoding="utf-8") == render_js()
