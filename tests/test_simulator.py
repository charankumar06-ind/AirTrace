"""RSSI line simulator tests: deterministic bytes fed through LineParser."""

from __future__ import annotations

import pytest

from backend.config import get_config
from backend.lines import HelloLine, LineParser, LinkSummary
from backend.simulator import SimulatedSource


def small_config():
    config = get_config()
    return config.model_copy(
        update={
            "simulator": config.simulator.model_copy(
                update={
                    "impairments": config.simulator.impairments.model_copy(
                        update={
                            "dropout_seconds": 0.0,
                            "stale_seconds": 0.0,
                            "loss_burst_seconds": 0.0,
                        }
                    )
                }
            )
        }
    )


def test_same_seed_produces_identical_serial_bytes() -> None:
    cfg = small_config()
    a = SimulatedSource(cfg, seed=11).advance_bytes(0.5)
    b = SimulatedSource(cfg, seed=11).advance_bytes(0.5)
    assert a == b and len(a) > 0


def test_different_seed_differs() -> None:
    cfg = small_config()
    a = SimulatedSource(cfg, seed=11).advance_bytes(0.5)
    b = SimulatedSource(cfg, seed=12).advance_bytes(0.5)
    assert a != b


def test_generated_bytes_parse_through_real_line_parser() -> None:
    cfg = small_config()
    parser = LineParser()
    payload = SimulatedSource(cfg, seed=5).advance_bytes(0.4)
    records = parser.feed(payload)
    hellos = [r for r in records if isinstance(r, HelloLine)]
    packets = [r for r in records if isinstance(r, LinkSummary)]
    assert len(hellos) >= 1
    assert hellos[0].role == "RX"
    assert hellos[0].channel == cfg.wifi.channel
    assert len(packets) == round(0.4 * cfg.wifi.tx_rate_hz)
    assert all(-110 <= p.rssi <= -15 for p in packets)
    assert parser.stats.malformed == 0


def test_dropout_and_loss_burst_impairments() -> None:
    cfg = small_config()
    sim = SimulatedSource(cfg, seed=2)
    sim.advance_bytes(0.1)  # flush initial HELLO
    sim.force_impairment("dropout", 0.5)
    assert sim.advance_bytes(0.5) == b""
    resumed = sim.advance_bytes(0.2)
    assert b"P," in resumed

    sim2 = SimulatedSource(cfg, seed=3)
    sim2.advance_bytes(0.1)
    sim2.force_impairment("loss_burst", 0.6)
    records = LineParser().feed(sim2.advance_bytes(0.6))
    packets = [r for r in records if isinstance(r, LinkSummary)]
    seqs = [p.seq for p in packets]
    assert seqs == sorted(seqs)
    assert max(seqs) - min(seqs) + 1 > len(seqs)


def test_unknown_impairment_raises() -> None:
    with pytest.raises(ValueError):
        SimulatedSource(small_config()).force_impairment("explode", 1.0)
