import json
from datetime import UTC, datetime, timedelta

import pytest
import requests

from cloud_watchdog import worker
from cloud_watchdog.smc_engine import Candle, Exchange, SMCEngine, evaluate_smc_setup
from cloud_watchdog.worker import CooldownStore


def _candle(index, open_price, high, low, close, *, minutes=15):
    timestamp = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=index * minutes)
    return Candle.from_values(timestamp, open_price, high, low, close, 1)


def _bullish_confluence(*, include_htf_trend=True):
    hourly = []
    for index in range(40):
        close = 100 + index * 0.04
        hourly.append(_candle(index, close - 0.03, close + 0.08, close - 0.08, close, minutes=60))
    hourly[34] = _candle(34, 101.30, 102.2, 101.25, 101.4, minutes=60)
    hourly[37] = _candle(37, 100.95, 101.0, 100.90, 100.96, minutes=60)
    hourly[38] = _candle(38, 101.12, 101.20, 101.10, 101.15, minutes=60)
    hourly[39] = _candle(39, 101.18, 101.30, 101.10, 101.20, minutes=60)
    if not include_htf_trend:
        hourly[20] = _candle(20, 101.32, 101.38, 101.25, 101.30, minutes=60)

    fifteen = []
    for index in range(50):
        close = 100 + index * 0.01
        fifteen.append(_candle(index, close - 0.02, close + 0.10, close - 0.10, close))
    fifteen[42] = _candle(42, 100.30, 100.45, 99.90, 100.40)
    fifteen[43] = _candle(43, 100.55, 100.70, 100.52, 100.65)
    fifteen[44] = _candle(44, 100.75, 100.90, 100.72, 100.85)
    fifteen[45] = _candle(45, 101.05, 101.20, 101.00, 101.15)
    fifteen[46] = _candle(46, 101.10, 101.25, 101.05, 101.20)
    fifteen[47] = _candle(47, 101.15, 101.35, 101.10, 101.30)
    fifteen[48] = _candle(48, 101.38, 101.55, 101.36, 101.50)
    fifteen[49] = _candle(49, 101.45, 101.60, 101.42, 101.55)
    return hourly, fifteen


def test_smc_engine_scores_all_four_requested_factors():
    hourly, fifteen = _bullish_confluence()

    setup = evaluate_smc_setup(hourly, fifteen)

    assert setup is not None
    assert setup.direction == "LONG"
    assert setup.score == 4
    assert setup.actionable is True
    assert setup.matched_factors == (
        "1H trend bias aligned with discount/premium zone",
        "Unmitigated 1H order block or fair value gap",
        "Recent buy-side or sell-side liquidity sweep",
        "15m market structure shift with fair value gap",
    )
    assert setup.entry_zone == (101.0, 101.1)
    assert setup.stop_loss < setup.entry_zone[0]
    assert setup.take_profit > setup.entry_zone[1]
    assert setup.risk_reward >= 2
    assert setup.timestamp.tzinfo is not None


def test_minimum_score_filters_non_actionable_setups():
    hourly, fifteen = _bullish_confluence(include_htf_trend=False)

    below_threshold = evaluate_smc_setup(
        hourly,
        fifteen,
        min_confluence_score=4,
    )
    actionable = evaluate_smc_setup(
        hourly,
        fifteen,
        min_confluence_score=3,
    )

    assert below_threshold is None
    assert actionable is not None
    assert actionable.score == 3
    with pytest.raises(ValueError, match="from 1 to 4"):
        evaluate_smc_setup(hourly, fifteen, min_confluence_score=5)


def test_exchange_fetch_retries_and_falls_back_to_next_public_exchange():
    calls = []

    class FakeResponse:
        def __init__(self, rows):
            self.rows = rows

        def raise_for_status(self):
            return None

        def json(self):
            return self.rows

    class FakeSession:
        def get(self, url, *, params, timeout):
            calls.append(url)
            if "binance" in url:
                raise requests.ConnectionError("unavailable")
            return FakeResponse(
                [
                    [1_700_000_000 + index * 900, "99", "102", "100", "101", "10"]
                    for index in range(40)
                ]
            )

    engine = SMCEngine(
        session=FakeSession(),
        exchanges=(
            Exchange("binance", "https://api.binance.com", "binance"),
            Exchange("coinbase", "https://api.exchange.coinbase.com", "coinbase"),
        ),
        sleep=lambda _delay: None,
    )

    hourly, fifteen, exchange_name = engine.fetch_candles()

    assert exchange_name == "coinbase"
    assert len(hourly) == 40
    assert len(fifteen) == 40
    assert calls.count("https://api.binance.com/api/v3/klines") == 2
    assert calls.count("https://api.exchange.coinbase.com/products/BTC-USD/candles") == 2


def test_cooldown_state_persists_across_store_instances(tmp_path):
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    hourly, fifteen = _bullish_confluence()
    setup = evaluate_smc_setup(hourly, fifteen)
    assert setup is not None
    state_path = tmp_path / "state.json"
    first_store = CooldownStore(
        state_path,
        cooldown_seconds=300,
        clock=lambda: now[0],
    )

    assert not first_store.is_cooled_down(setup)
    first_store.mark_alerted(setup)
    second_store = CooldownStore(
        state_path,
        cooldown_seconds=300,
        clock=lambda: now[0],
    )
    assert second_store.is_cooled_down(setup)
    assert len(json.loads(state_path.read_text(encoding="utf-8"))) == 1

    now[0] += timedelta(seconds=301)
    assert not second_store.is_cooled_down(setup)


def test_run_once_dispatches_formatted_telegram_alert_and_marks_only_success(
    monkeypatch,
    tmp_path,
):
    hourly, fifteen = _bullish_confluence()
    setup = evaluate_smc_setup(hourly, fifteen)
    assert setup is not None
    calls = []

    class FakeEngine:
        min_confluence_score = 3

        def analyze(self):
            return setup

    def fake_send(text, *, parse_mode, silent):
        calls.append((text, parse_mode, silent))
        return {"ok": True, "status": "sent", "message_id": 77}

    state_path = tmp_path / "state.json"
    store = CooldownStore(state_path)
    result = worker.run_once(
        engine=FakeEngine(),
        state_store=store,
        notifier=fake_send,
    )

    assert result["status"] == "sent"
    assert len(calls) == 1
    assert "*BTCUSD SMC setup*" in calls[0][0]
    assert "*Confluence:* 100/100" in calls[0][0]
    assert "*Risk/reward:*" in calls[0][0]
    assert calls[0][1:] == ("Markdown", False)
    assert store.is_cooled_down(setup)

    suppressed = worker.run_once(
        engine=FakeEngine(),
        state_store=store,
        notifier=fake_send,
    )
    assert suppressed["status"] == "cooldown"
    assert len(calls) == 1


def test_dry_run_does_not_send_or_persist_cooldown(monkeypatch, tmp_path):
    hourly, fifteen = _bullish_confluence()
    setup = evaluate_smc_setup(hourly, fifteen)
    assert setup is not None

    class FakeEngine:
        min_confluence_score = 3

        def analyze(self):
            return setup

    state_path = tmp_path / "state.json"
    store = CooldownStore(state_path)
    calls = []

    def dry_run_send(text, *, parse_mode, silent):
        calls.append(text)
        assert __import__("os").environ["TELEGRAM_DRY_RUN"] == "true"
        return {"ok": True, "status": "dry_run"}

    result = worker.run_once(
        engine=FakeEngine(),
        state_store=store,
        dry_run=True,
        notifier=dry_run_send,
    )

    assert result["status"] == "dry_run"
    assert len(calls) == 1
    assert not store.is_cooled_down(setup)


def test_coinbase_candle_parser_normalizes_exchange_ohlc_order():
    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return [[1_700_000_000, 99, 102, 100, 101, 12]]

    class FakeSession:
        def get(self, *_args, **_kwargs):
            return FakeResponse()

    exchange = Exchange("coinbase", "https://api.exchange.coinbase.com", "coinbase")
    candles = SMCEngine(session=FakeSession())._fetch_exchange(exchange, "15m")

    assert candles[0].open == 100
    assert candles[0].high == 102
    assert candles[0].low == 99
    assert candles[0].close == 101


def test_worker_once_and_dry_run_cli_flags(monkeypatch):
    seen = []
    monkeypatch.setattr(worker, "load_dotenv", lambda _path: None)
    monkeypatch.setattr(
        worker,
        "run_once",
        lambda *, dry_run: seen.append(dry_run) or {"status": "dry_run"},
    )

    exit_code = worker.main(["--once", "--dry-run"])

    assert exit_code == 0
    assert seen == [True]
