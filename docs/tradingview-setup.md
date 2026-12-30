# TradingView setup

The limits below come from TradingView's help pages on
[webhooks](https://www.tradingview.com/support/solutions/43000529348-about-webhooks/) and
[webhook resubmission](https://www.tradingview.com/support/solutions/43000735201/), read in
December 2026. Check the pages again if something does not work.

## What TradingView requires

- Two-factor authentication must be enabled on your TradingView account.
- Webhooks go only to port 80 or 443, over IPv4.
- The server must answer within 3 seconds. The bridge saves the alert and replies before trading.
- Custom headers and signatures are not supported, so the secret travels in the JSON body.
- An alert that triggers more than 15 times in 3 minutes is stopped.

TradingView also advises against sending credentials in a webhook body. For that reason:

- `WEBHOOK_SECRET` must be a random value used only for this bridge.
- Use an `https://` address, so that the secret is encrypted on the way.
- If the secret leaks, change it in `.env`, restart the bridge and update your alerts.

## 1. Give the bridge a public HTTPS address

The bridge listens on `127.0.0.1:8000`. Put an HTTPS reverse proxy or a tunnel in front of it, and
expose only `/webhook`. The kill switch and health endpoints can then be reached only from the
machine itself. An example `Caddyfile`:

```
bridge.example.com {
    handle /webhook {
        reverse_proxy 127.0.0.1:8000
    }
    handle {
        respond 404
    }
}
```

For extra protection, let your firewall accept only TradingView's published addresses. The help
page listed these: `52.89.214.238`, `34.212.75.30`, `54.218.53.128`, `52.32.178.7`.

## 2. Add the demo strategy

1. Open the Pine Editor, paste in
   [`pine/ema_cross_atr_demo.pine`](../pine/ema_cross_atr_demo.pine) and add it to a chart.
2. Open the strategy's settings and enter your `WEBHOOK_SECRET`. While it is empty, no alert is sent.
3. Check that the bridge knows the symbol. Use `SYMBOL_MAP` if your broker's name is different.

The strategy demonstrates the alert format. It is not a profitable strategy.

**Never publish or share the script, or a chart that contains it, with your secret filled in.**

## 3. Create the alert

1. Create an alert on the strategy and choose the option for `alert()` function calls only. Order
   fill events do not use the bridge's format and would be refused.
2. Under Notifications, enable the webhook URL and enter `https://bridge.example.com/webhook`.
3. After changing any script setting, delete the alert and create it again. An existing alert keeps
   the settings it was created with.

## Alert format

| Field | Required | Notes |
| --- | --- | --- |
| `secret` | yes | Your `WEBHOOK_SECRET` |
| `alert_id` | yes | Unique, up to 128 characters. A repeated ID is refused |
| `timestamp` | yes | The time the alert was sent, ISO 8601 with a zone: `2026-01-31T12:00:00Z` |
| `symbol` | yes | For example `XAUUSD`, without an exchange prefix |
| `action` | yes | `buy`, `sell` or `close` |
| `strategy` | yes | A name for your records, up to 64 characters |
| `stop_loss` | for buy and sell | A price |
| `take_profit` | no | A price |
| `risk_percent` | no | Uses `DEFAULT_RISK_PERCENT` when missing; limited by `MAX_RISK_PERCENT` |
| `price` | in dry-run | The chart price. Dry-run needs it to simulate fills; MT5 ignores it |

Unknown fields are refused, so that a misspelled `stop_loss` cannot go unnoticed.

A `close` alert closes every position the bridge opened on that symbol, whichever strategy
opened it.

## Responses

| Status | Meaning |
| --- | --- |
| 202 | Saved. The trade can still be rejected by the risk checks |
| 400, 413 | Not a JSON object, or too large |
| 401 | Wrong or missing secret |
| 409 | This `alert_id` was already accepted |
| 422 | Invalid field, or the alert is too old or dated in the future |
| 503 | Temporary problem. TradingView will send it again |
