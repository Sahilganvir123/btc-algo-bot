# Delta BTC option seller

This Flask dashboard runs a Python trading worker against the configured Delta Exchange API. It defaults to Delta's India demo API, binds the dashboard to `127.0.0.1`, and has order execution turned off until explicitly enabled.

## Run on Windows

1. Install Python 3.10 or newer.
2. In PowerShell from this folder, run:

   ```powershell
   py -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

3. Create a **Delta demo account** and a demo API key with read and trade permissions. Put the demo key and secret in `.env`. Do not paste credentials into chat or commit `.env`.
4. Leave `DELTA_BASE_URL` pointed at the demo API. Leave `LIVE_TRADING_ENABLED=false`. Review `MAX_LOTS` and the strategy settings.
5. Run `python app.py` and open `http://127.0.0.1:5000`.
6. Click **Check Demo Connection**. It reads BTC ticker data, wallet assets, and BTC positions; it does not place orders. If that succeeds, the API credentials and demo read access are working.
7. To test demo orders, set `ORDER_EXECUTION_ENABLED=true` in `.env`, restart the app, then enable the algo. `LIVE_TRADING_ENABLED` must remain `false` for demo. Validate order entry, stop creation/replacement, close verification, P&L, and Telegram `/close` on demo before considering production.

The dashboard's INR figures use the fixed `USD_INR_RATE` from `.env`, defaulting to ₹85 per USD. This is a display conversion; Delta settlement and wallet balances remain in their exchange currencies.

`MAX_LOTS=1000` is the default server-side limit for the lot-size control. Set it lower in `.env` if you want the dashboard to enforce a smaller cap.

The default `HOST=127.0.0.1` is local to the computer. To open it from a phone on a private LAN, set `HOST=0.0.0.0` and a strong `DASHBOARD_PASSWORD`, then restart. Use HTTPS when exposing it beyond a trusted local network; Flask's built-in server is intended for local development.

## Production gate

Production order placement requires both `ORDER_EXECUTION_ENABLED=true` and `LIVE_TRADING_ENABLED=true`, plus production API credentials and `DELTA_BASE_URL=https://api.india.delta.exchange`. Keep API permissions limited to the required account reads and order trading; do not enable withdrawals. The web app intentionally listens on loopback. Exposing it to a network requires adding authentication and TLS first.
