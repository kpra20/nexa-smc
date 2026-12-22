# NEXA SMC cloud runner

Python port of the MT5 NEXA SMC panel. Runs on GitHub Actions every 15 minutes,
scores XAU/USD and BTC/USD, tracks Entry / SL / TP1-TP3 plans and sends Telegram alerts.
It places NO orders. Forward-test tool only.

## Setup (about 10 minutes)

1. Create a GitHub repository (PUBLIC is simplest: Actions minutes are free).
2. Upload everything in this folder, including the hidden-looking `.github` folder.
   Easiest: Add file -> Upload files, then drag the whole extracted folder contents in.
3. Settings -> Secrets and variables -> Actions -> New repository secret. Add three:
   - `TWELVEDATA_API_KEY`  (same key you use in n8n)
   - `TELEGRAM_BOT_TOKEN`  (same bot as n8n)
   - `TELEGRAM_CHAT_ID`    (same chat as n8n)
4. Settings -> Actions -> General -> Workflow permissions -> "Read and write permissions" -> Save.
5. Actions tab -> "NEXA SMC alerts" -> Run workflow. In about a minute Telegram should send
   "NEXA SMC cloud runner started for XAU/USD" (and BTC/USD).
6. From then on it runs by itself at minutes 01, 16, 31 and 46 of every hour.

## Files

- `nexa_smc.py`   scoring + plan tracking + Telegram
- `config.json`   symbols and thresholds (edit min_score, min_gap, SL/TP settings here)
- `state.json`    open plans and stats (updated automatically)
- `log.csv`       every plan event (opened, TP hit, closed) - open it in Excel/Sheets

## Good to know

- Free Twelve Data plan: 8 credits/min and 800/day. Each symbol costs 3 credits per run,
  so 2 symbols = 576/day. A third symbol would go over the daily cap.
- Twelve Data usually has no volume for gold, so the volume points (10) are skipped there.
  That is why XAU/USD uses min_score 60 instead of 65.
- GitHub can delay scheduled runs by several minutes. Fine for M15, not for scalping.
- Prices come from Twelve Data, not your Exness feed, so levels differ slightly from MT5.
- No spread filter in the cloud version (the data feed has no spread).
- Plan tracking uses M5 candles. If a stop and a target are touched inside the same candle,
  the stop is assumed first (conservative).
- Public repos: GitHub disables scheduled workflows after 60 days with no repo activity.
  This runner commits a small monthly heartbeat, but check the Actions tab now and then.
- Anyone can read a public repo's log.csv. Your keys stay private in Secrets.
