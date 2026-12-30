# Architecture

```mermaid
flowchart LR
    TV[TradingView alert] -->|HTTPS POST| Proxy[HTTPS proxy or tunnel]
    Proxy --> Webhook["POST /webhook<br/>secret, schema, age, duplicate"]
    Webhook -->|save, then reply 202| DB[(SQLite)]
    DB --> Worker[Single worker thread]
    Worker --> Risk[Risk engine]
    Risk -->|approved| Broker{Broker interface}
    Broker --> Dry["DryRunBroker (default)"]
    Broker --> MT5["MT5Broker (Windows)"]
    MT5 --> Terminal[MetaTrader 5 terminal]
    Worker -->|decisions, orders, events| DB
    Worker -.->|separate queue| Telegram[Telegram, optional]
    Admin["POST /admin/kill-switch"] --> DB
```

## Life of an alert

```mermaid
sequenceDiagram
    participant T as TradingView
    participant W as Webhook
    participant D as SQLite
    participant K as Worker
    participant R as Risk engine
    participant B as Broker
    T->>W: POST /webhook
    W->>W: check secret, fields and age
    W->>D: insert alert (alert_id is UNIQUE)
    W-->>T: 202 accepted
    K->>D: claim the oldest pending alert
    K->>B: account, symbol, positions
    K->>R: evaluate
    R-->>K: approved with volume, or a reason
    K->>D: save the decision
    K->>D: save the order as "sending"
    K->>B: open or close
    B-->>K: filled, partial, rejected or unknown
    K->>D: save the result
```

## Modules

| Module | Responsibility |
| --- | --- |
| `app/webhook.py` | Authenticates and validates alerts, saves them, and serves `/health` |
| `app/admin.py` | Kill switch endpoint |
| `app/worker.py` | Processes one alert at a time; the only caller of the broker |
| `app/risk.py` | Pure functions for limits and lot size, with no I/O |
| `app/brokers/` | Broker interface, dry-run broker and MT5 broker |
| `app/storage.py` | All SQLite access |
| `app/notifier.py` | Telegram messages on their own thread |
| `app/config.py`, `app/models.py`, `app/log.py` | Settings, shared types, log redaction |

## Design decisions

**One worker thread and SQLite instead of a message queue.** Orders must never run in parallel,
so one consumer is enough. SQLite keeps accepted alerts across a restart with no extra service.
Run only one copy of the application per database.

**Failing closed.** Missing data, an invalid value or an unexpected error rejects the trade.

**Orders are never resent.** Each order is saved before it is sent. If the application crashes,
or the result is unclear (a timeout, for example), the alert becomes `needs_review`. Resending
could open the same trade twice, so a person decides.

**HTTP status codes follow TradingView's retry rules.** TradingView resends after most 5xx
replies and not after a 4xx. Refused alerts get a 4xx. Only temporary problems, such as a locked
database, get a 503.

**Loss limits use stored reference points.** For each account, the database holds the equity at
the start of the day and the highest equity seen. The worker refreshes them every
`EQUITY_SNAPSHOT_SECONDS` and before each entry. Equity includes open profit and loss.

## Alert statuses

| Status | Meaning |
| --- | --- |
| `pending`, `processing` | Waiting for the worker, or being handled now |
| `executed` | The order was filled, fully or partly, or all positions were closed |
| `rejected` | A risk check refused the trade; see `reason` |
| `skipped` | A close alert found nothing to close |
| `failed` | The broker refused the order, or it could not be sent |
| `needs_review` | The outcome is unclear; check the broker before acting |
