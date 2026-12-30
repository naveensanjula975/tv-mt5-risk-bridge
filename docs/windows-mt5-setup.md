# Windows and MetaTrader 5 setup

> Real MT5 execution has not been tested yet. The MT5 broker has only been tested against a fake
> `MetaTrader5` module. Use a demo account.

## 1. Prepare MetaTrader 5

1. Install the MetaTrader 5 terminal from your broker and log in to a **demo** account.
2. Turn on algorithmic trading in the terminal. If it is off, the bridge refuses to send orders.
3. Find the exact symbol names in Market Watch. Many brokers add a suffix, such as `XAUUSD.m`.

## 2. Install the bridge

Install [Git](https://git-scm.com/) and [uv](https://docs.astral.sh/uv/). In PowerShell, from the
project folder:

```powershell
uv sync --python 3.12 --extra mt5
Copy-Item .env.example .env
```

Python 3.12 is used here because recent `MetaTrader5` releases provide Windows builds for Python
3.12 and newer.

## 3. Configure

In `.env`, set the two secrets and:

```ini
BROKER=mt5
ALLOW_LIVE_TRADING=false
SYMBOL_MAP={"XAUUSD": "XAUUSD.m"}
```

If `MT5_LOGIN`, `MT5_PASSWORD` and `MT5_SERVER` are empty, the bridge uses the account the terminal
is logged in to. If they are set, it logs in with them when it starts the connection, and refuses
to trade when the terminal is on a different account. Set `MT5_PATH` to the full path of
`terminal64.exe` if the terminal is not found.

`MT5_MAGIC` marks the positions this bridge opens. It closes only positions with that number. If you
change it while positions are open, the bridge no longer recognises them.

## 4. Run and check

```powershell
uv run --no-sync python -m app
curl.exe http://127.0.0.1:8000/health
```

`broker_connected` should be `true`. If it is not, the log gives the reason.

## 5. First test on a demo account

Work through this list before trusting the bridge, and compare every step with the terminal:

- [ ] A buy and a sell open with the expected volume, stop loss and take profit
- [ ] The loss at the stop matches the configured risk percentage
- [ ] A close alert closes only the bridge's positions and leaves a manual one open
- [ ] The kill switch blocks a new trade and still allows a close
- [ ] An alert sent while the market is closed is refused with a clear reason
- [ ] The bridge reports a lost connection when the terminal is closed, and then recovers
- [ ] With `ALLOW_LIVE_TRADING=false`, a non-demo account is refused

## Account types

- **Hedging:** several positions per symbol are possible, up to `MAX_TRADES_PER_SYMBOL`.
- **Netting:** MT5 keeps one position per symbol, so the bridge refuses an entry when any position
  already exists on it, including a manual one.
