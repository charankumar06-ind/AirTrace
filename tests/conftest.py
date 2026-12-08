"""Shared fixtures for the v6 survey tests."""

from __future__ import annotations

import pytest

from backend.config import load_config
from backend.store import Store
from backend.survey_v6 import SurveyV6


@pytest.fixture()
def make_survey(tmp_path):
    """A survey over a real (temporary) database, with the transmitter placed."""
    store = Store(tmp_path / "survey.db")
    survey = SurveyV6(load_config(), store, "simulated")
    survey.tx_placed = True
    survey.tx_x, survey.tx_y = 0.5, 0.5
    yield survey
    store.close()
