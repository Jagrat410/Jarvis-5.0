"""Continuous polling worker with persistent alert deduplication."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from telegram_bridge.notifier import format_btcusd_alert, send_telegram_alert

from .smc_engine import MIN_CONFLUENCE_SCORE, SMCEngine, TradeSetup

_PACKAGE_ROOT = Path(__file__).resolve().parent
_DEFAULT_STATE_PATH = _PACKAGE_ROOT / "state.json"


class CooldownStore:
    """Atomic JSON persistence for setup fingerprints and alert cooldowns."""

    def __init__(
        self,
        path: str | Path = _DEFAULT_STATE_PATH,
        *,
        cooldown_seconds: int = 900,
        clock=lambda: datetime.now(UTC),
    ) -> None:
        if isinstance(cooldown_seconds, bool) or cooldown_seconds < 0:
            raise ValueError("cooldown_seconds must be a non-negative integer.")
        self.path = Path(path)
        self.cooldown = timedelta(seconds=int(cooldown_seconds))
        self.clock = clock
        self._lock = threading.Lock()

    def is_cooled_down(self, setup: TradeSetup) -> bool:
        fingerprint = _setup_fingerprint(setup)
        with self._lock:
            state = self._read()
            sent_at = state.get(fingerprint)
            if not isinstance(sent_at, str):
                return False
            try:
                previous = datetime.fromisoformat(sent_at)
            except ValueError:
                return False
            if previous.tzinfo is None:
                previous = previous.replace(tzinfo=UTC)
            return self.clock() - previous < self.cooldown

    def mark_alerted(self, setup: TradeSetup) -> None:
        fingerprint = _setup_fingerprint(setup)
        with self._lock:
            state = self._read()
            now = self.clock()
            keep_after = now - max(self.cooldown * 4, timedelta(days=1))
            state = {
                key: value
                for key, value in state.items()
                if _parse_timestamp(value) is not None
                and _parse_timestamp(value) >= keep_after
            }
            state[fingerprint] = now.isoformat()
            self._write(state)

    def _read(self) -> dict[str, str]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Could not read watchdog state {self.path}: {exc}") from exc
        if not isinstance(payload, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in payload.items()
        ):
            raise RuntimeError(
                f"Watchdog state {self.path} must be a JSON object of fingerprint timestamps."
            )
        return payload

    def _write(self, state: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".watchdog-state-",
            suffix=".tmp",
            dir=self.path.parent,
            text=True,
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(state, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, self.path)
        finally:
            if os.path.exists(temporary_name):
                os.unlink(temporary_name)


def run_once(
    *,
    engine: SMCEngine | None = None,
    state_store: CooldownStore | None = None,
    dry_run: bool = False,
    notifier=send_telegram_alert,
) -> dict[str, Any]:
    """Evaluate one market snapshot and dispatch an eligible non-duplicate setup."""
    market = engine or SMCEngine()
    state = state_store or _state_store_from_environment()
    try:
        setup = market.analyze()
    except Exception as exc:  # noqa: BLE001 - polling must survive adapter failures
        print(f"[CloudWatchdog] Market analysis failed: {type(exc).__name__}: {exc}")
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    if setup is None:
        return {"status": "no_setup"}
    minimum = getattr(market, "min_confluence_score", MIN_CONFLUENCE_SCORE)
    if setup.score < minimum:
        return {"status": "below_threshold", "score": setup.score}
    try:
        if state.is_cooled_down(setup):
            return {
                "status": "cooldown",
                "direction": setup.direction,
                "score": setup.score,
            }
    except Exception as exc:  # noqa: BLE001 - malformed state must not send duplicate alerts
        print(f"[CloudWatchdog] Cooldown state unavailable: {type(exc).__name__}: {exc}")
        return {"status": "state_error", "error": f"{type(exc).__name__}: {exc}"}

    message = _format_setup(setup)
    old_dry_run = os.environ.get("TELEGRAM_DRY_RUN")
    if dry_run:
        os.environ["TELEGRAM_DRY_RUN"] = "true"
    try:
        result = notifier(message, parse_mode="Markdown", silent=False)
    except Exception as exc:  # noqa: BLE001 - notifier failures are logged and retried next poll
        print(f"[CloudWatchdog] Telegram dispatch failed: {type(exc).__name__}: {exc}")
        return {"status": "dispatch_failed", "error": f"{type(exc).__name__}: {exc}"}
    finally:
        if dry_run:
            if old_dry_run is None:
                os.environ.pop("TELEGRAM_DRY_RUN", None)
            else:
                os.environ["TELEGRAM_DRY_RUN"] = old_dry_run

    if not isinstance(result, dict):
        return {"status": "dispatch_failed", "error": "Telegram notifier returned an invalid result."}
    status = result.get("status")
    if result.get("ok") and status == "sent":
        try:
            state.mark_alerted(setup)
        except Exception as exc:  # noqa: BLE001 - send succeeded but durable dedupe failed
            print(
                "[CloudWatchdog] Alert sent, but cooldown state was not persisted: "
                f"{type(exc).__name__}: {exc}"
            )
            return {
                "status": "sent_state_error",
                "setup": setup,
                "telegram": result,
                "error": f"{type(exc).__name__}: {exc}",
            }
        return {"status": "sent", "setup": setup, "telegram": result}
    if result.get("ok") and status == "dry_run":
        return {"status": "dry_run", "setup": setup, "telegram": result}
    return {
        "status": "dispatch_failed",
        "setup": setup,
        "telegram": result,
    }


def run_forever(
    *,
    stop_event: threading.Event,
    engine: SMCEngine | None = None,
    state_store: CooldownStore | None = None,
    poll_interval: float | None = None,
    dry_run: bool = False,
) -> None:
    interval = _poll_interval(poll_interval)
    while not stop_event.is_set():
        result = run_once(
            engine=engine,
            state_store=state_store,
            dry_run=dry_run,
        )
        if result["status"] in {"sent", "dry_run"}:
            setup = result.get("setup")
            print(
                f"[CloudWatchdog] {result['status']}: "
                f"{setup.direction} score={setup.score}/4 "
                f"entry={setup.entry_zone}"
            )
        elif result["status"] not in {"no_setup", "cooldown"}:
            print(f"[CloudWatchdog] Poll result: {result}")
        stop_event.wait(interval)


def main(argv: list[str] | None = None) -> int:
    load_dotenv(_PACKAGE_ROOT / ".env")
    parser = argparse.ArgumentParser(description="BTCUSD SMC Telegram watchdog")
    parser.add_argument("--once", action="store_true", help="Run one analysis and exit.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate and format normally, but do not send a Telegram message.",
    )
    args = parser.parse_args(argv)
    stop_event = threading.Event()
    if not args.once:
        signal.signal(signal.SIGTERM, lambda _signum, _frame: stop_event.set())
        signal.signal(signal.SIGINT, lambda _signum, _frame: stop_event.set())
    if args.once:
        result = run_once(dry_run=args.dry_run)
        print(f"[CloudWatchdog] {result['status']}")
        return 0 if result["status"] in {"sent", "dry_run", "no_setup", "cooldown"} else 1
    run_forever(stop_event=stop_event, dry_run=args.dry_run)
    return 0


def _format_setup(setup: TradeSetup) -> str:
    text = format_btcusd_alert(
        bias=setup.direction,
        confluence_score=setup.score * 25,
        entry_zone=f"{setup.entry_zone[0]:,.2f} - {setup.entry_zone[1]:,.2f}",
        stop_loss=f"{setup.stop_loss:,.2f}",
        take_profit=f"{setup.take_profit:,.2f}",
        timestamp=setup.timestamp,
    )
    factor_lines = "\n".join(f"- {factor}" for factor in setup.matched_factors)
    return f"{text}\n*Risk/reward:* {setup.risk_reward:.2f}R\n*Matched factors:*\n{factor_lines}"


def _setup_fingerprint(setup: TradeSetup) -> str:
    stable = {
        "direction": setup.direction,
        "entry_zone": [round(value, 2) for value in setup.entry_zone],
        "stop_loss": round(setup.stop_loss, 2),
        "take_profit": round(setup.take_profit, 2),
        "matched_factors": sorted(setup.matched_factors),
    }
    return hashlib.sha256(
        json.dumps(stable, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _parse_timestamp(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _poll_interval(value: float | None = None) -> float:
    raw = os.environ.get("POLL_INTERVAL_SECONDS", "60") if value is None else value
    try:
        interval = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("POLL_INTERVAL_SECONDS must be a positive number.") from exc
    if interval <= 0:
        raise ValueError("POLL_INTERVAL_SECONDS must be a positive number.")
    return interval


def _state_store_from_environment() -> CooldownStore:
    state_path = os.environ.get("WATCHDOG_STATE_PATH", str(_DEFAULT_STATE_PATH))
    try:
        cooldown = int(os.environ.get("ALERT_COOLDOWN_SECONDS", "900"))
    except ValueError as exc:
        raise ValueError("ALERT_COOLDOWN_SECONDS must be a non-negative integer.") from exc
    return CooldownStore(state_path, cooldown_seconds=cooldown)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["CooldownStore", "main", "run_forever", "run_once"]
