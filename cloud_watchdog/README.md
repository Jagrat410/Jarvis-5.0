# BTCUSD SMC Cloud Watchdog

This standalone worker polls public REST candle endpoints and sends qualifying
setups through the repository's existing `telegram_bridge` package. It does
not place trades, access exchange credentials, or call Telegram directly.

## Run locally

From the repository root, install `cloud_watchdog/requirements.txt`, copy
`cloud_watchdog/.env.example` to `cloud_watchdog/.env`, and set the Telegram
token and owner chat ID. Start a continuous worker with:

```powershell
python -m cloud_watchdog.worker
```

Run one analysis with `python -m cloud_watchdog.worker --once`. Add
`--dry-run` to format the alert without sending or updating the cooldown state.
`POLL_INTERVAL_SECONDS` defaults to 60, `MIN_CONFLUENCE_SCORE` defaults to 3
(valid range 1-4), and `ALERT_COOLDOWN_SECONDS` defaults to 900. Set
`WATCHDOG_STATE_PATH` to choose a durable state file location.

The worker requests 1h and 15m BTCUSD-compatible candles from Binance,
Kraken, then Coinbase. It retries each exchange before moving to the next.
Exchange feeds can be unavailable or rate-limited; if every feed fails the
worker logs the error and retries on the next poll.

## Deploy

Build the Docker image with the repository root as the build context:

```sh
docker build -f cloud_watchdog/Dockerfile -t btcusd-watchdog .
docker run -d --name btcusd-watchdog --restart unless-stopped \
  --env-file cloud_watchdog/.env \
  -v watchdog-state:/var/lib/cloud-watchdog \
  btcusd-watchdog
```

The image includes only the worker, requirements, and existing Telegram bridge.
It runs as an unprivileged user and keeps its cooldown state in the mounted
volume. For systemd, install the package under `/opt/cloud-watchdog`, create
the `cloud-watchdog` service user, install `requirements.txt`, and provide
`/etc/cloud-watchdog.env` readable by that user. The included unit uses
`StateDirectory=cloud-watchdog` for durable state and restarts on failure.

An alert requires all four factors by default: 1h trend and premium/discount
alignment; an unmitigated 1h order block or fair value gap; a recent liquidity
sweep; and a 15m market structure shift with a 15m fair value gap. The
fingerprint used for cooldown deduplication includes direction, entry zone,
stop, target, and matched factors, but excludes timestamp.
