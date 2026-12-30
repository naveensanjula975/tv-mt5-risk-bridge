# tv-mt5-risk-bridge

Receives TradingView webhook alerts, runs independent risk checks, and places orders in
MetaTrader 5. By default it runs in **dry-run mode**, which simulates everything and works on macOS,
Linux and Windows.

> **Risk warning.** This project is for education. Trading leveraged products can lose more money
> than you expect, and software can fail. Start with a demo account. Nothing here is financial advice,
> and there is no promise of profit.

> **Project status.** Dry-run mode is tested end to end. **Real MT5 execution is untested**: the MT5
> broker has only been tested against a fake `MetaTrader5` module.

## How it works

```mermaid
flowchart LR
    TV[TradingView alert] --> Webhook[Webhook checks]
    Webhook --> DB[(SQLite)]
    DB --> Worker[Single worker]
    Worker --> Risk[Risk engine]
    Risk --> Broker{Broker}
    Broker --> Dry[Dry run]
    Broker --> MT5[MetaTrader 5]
    Worker -.-> Telegram[Telegram]
```

The webhook saves the alert and replies at once. One background worker then handles alerts in order,
so two orders never run in parallel. [docs/architecture.md](docs/architecture.md) has the details.

## Features

- **Webhook:** secret compared in constant time; old, invalid and duplicate alerts are refused
- **Position sizing:** from equity, risk percentage and stop distance, always rounded down
- **Limits:** daily loss (including open positions), total drawdown, open trades, trades per symbol
- **Kill switch:** blocks new trades, survives a restart, and still lets close alerts through
- **MT5 safeguards:** `order_check` before every order, demo accounts only unless you allow live
  trading, and only positions with its own magic number are closed
- **Fails closed:** missing data or an error rejects the trade, and an order with an unclear result
  is flagged for review instead of being sent again
- **Audit trail:** alerts, decisions with reasons, orders and errors are stored in SQLite
- **Telegram messages** (optional) that cannot delay a trade

## Quick start (dry run)

You need [uv](https://docs.astral.sh/uv/). It installs Python if necessary.

```bash
uv sync --python 3.12
cp .env.example .env
```

Generate two different secrets and put them in `.env` as `WEBHOOK_SECRET` and `ADMIN_TOKEN`:

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

Start the server:

```bash
uv run --no-sync python -m app
```

### Send a test alert

In a second terminal, in the project folder:

```bash
WEBHOOK_SECRET=$(grep '^WEBHOOK_SECRET=' .env | cut -d= -f2)

curl -X POST http://127.0.0.1:8000/webhook \
  -H 'Content-Type: application/json' \
  -d '{
    "secret": "'"$WEBHOOK_SECRET"'",
    "alert_id": "test-'"$(date +%s)"'",
    "timestamp": "'"$(date -u +%Y-%m-%dT%H:%M:%SZ)"'",
    "symbol": "XAUUSD",
    "action": "buy",
    "stop_loss": 1990,
    "take_profit": 2030,
    "risk_percent": 1,
    "strategy": "manual-test",
    "price": 2000
  }'
```

The reply is `{"status":"accepted","alert_id":"test-..."}`. The server log then shows the simulated
fill of 0.09 lots: 1% of 10,000 is 100, one lot would lose 1,020 at the stop, and 0.098 is rounded
down.

Look at the stored results with `sqlite3 data/bridge.db "SELECT alert_id, status, reason FROM alerts"`.
To start again with a fresh simulated account, stop the server and delete `data/bridge.db`.

### Health and kill switch

```bash
curl http://127.0.0.1:8000/health

ADMIN_TOKEN=$(grep '^ADMIN_TOKEN=' .env | cut -d= -f2)
curl -X POST http://127.0.0.1:8000/admin/kill-switch \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"enabled": true, "reason": "news release"}'
```

Send `"enabled": false` to allow new trades again.

## Setup guides

- [TradingView setup](docs/tradingview-setup.md): public HTTPS address, demo strategy, alert format
- [Windows and MT5 setup](docs/windows-mt5-setup.md): installation, configuration, demo checklist

## Configuration

Settings are read from environment variables or `.env`. [.env.example](.env.example) lists them all.

| Setting | Default | Meaning |
| --- | --- | --- |
| `WEBHOOK_SECRET` | required | Secret expected in each alert, at least 16 characters |
| `ADMIN_TOKEN` | required | Token for the kill switch; must differ from the webhook secret |
| `HOST`, `PORT` | `127.0.0.1`, `8000` | Listening address |
| `DATABASE_PATH` | `data/bridge.db` | SQLite file |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `ALERT_MAX_AGE_SECONDS` | `60` | Older alerts are refused |
| `ALERT_MAX_FUTURE_SECONDS` | `10` | Allowed clock difference |
| `BROKER` | `dry_run` | `dry_run` or `mt5` |
| `ALLOW_LIVE_TRADING` | `false` | Must be `true` to trade on a non-demo account |
| `SYMBOL_MAP` | none | JSON, for example `{"XAUUSD": "XAUUSD.m"}` |
| `DEFAULT_RISK_PERCENT` | `0.5` | Risk per trade when the alert has none |
| `MAX_RISK_PERCENT` | `1.0` | Upper limit for risk per trade; higher requests are reduced to it |
| `MAX_DAILY_LOSS_PERCENT` | `3.0` | Compared with equity at the start of the day |
| `MAX_DRAWDOWN_PERCENT` | `10.0` | Compared with the highest equity seen |
| `MAX_OPEN_TRADES` | `5` | Open positions of the bridge |
| `MAX_TRADES_PER_SYMBOL` | `1` | Open positions of the bridge per symbol |
| `DAILY_RESET_TIMEZONE` | `UTC` | The trading day starts at midnight in this IANA time zone |
| `EQUITY_SNAPSHOT_SECONDS` | `30` | How often equity and the connection are checked |
| `DRY_RUN_BALANCE` | `10000` | Starting balance of the simulation, in USD |
| `DRY_RUN_SYMBOLS` | none | Extra simulated symbols; see below |
| `MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER` | none | Leave all empty to use the terminal's login |
| `MT5_PATH` | none | Path to `terminal64.exe` |
| `MT5_MAGIC` | `20260101` | Marks the positions opened by the bridge |
| `MT5_DEVIATION_POINTS` | `20` | Allowed price deviation |
| `MT5_TIMEOUT_MS` | `10000` | Connection timeout |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | none | Set both to enable messages |

Dry-run mode knows `EURUSD`, `GBPUSD`, `AUDUSD` and `XAUUSD`. Add others on one line.
`tick_value` is the value in USD of one tick for one lot:

```ini
DRY_RUN_SYMBOLS={"BTCUSD": {"tick_size": 0.01, "tick_value": 0.01, "volume_min": 0.01, "volume_max": 10, "volume_step": 0.01, "spread": 10}}
```

## Development

```bash
uv sync --python 3.12 --extra dev
uv run --no-sync pytest
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
```

The tests need neither Windows nor a network connection. They use a fake `MetaTrader5` module whose
constants match the official package; on Windows with the package installed, one more test compares
them with the real one.

## Limitations

- **Real MT5 execution is untested**, and the Pine script has not been compiled in TradingView yet.
- Lot size leaves out commission, swap and slippage, and relies on the broker's tick value. A price
  gap can cause a larger loss than planned.
- The loss limits stop new trades. They do not close open positions, so losses can pass the limit.
- The daily starting equity is the first reading after midnight. If the bridge was not running then,
  it is the first reading after it starts. Deposits and withdrawals also change the loss calculations.
- After the drawdown limit is reached, new trades stay blocked until equity recovers. To accept the
  loss and start from current equity, stop the server and run
  `sqlite3 data/bridge.db "DELETE FROM equity"`.
- Only market orders are supported. There are no pending orders, trailing stops or partial closes.
- A failed close is reported but not retried. Watch the notifications.
- Dry run knows only the prices in your alerts, so stops and open profit are updated only when an
  alert for that symbol arrives. It simulates neither margin nor slippage.
- Run a single copy of the application per account.

## License

[MIT](LICENSE)
