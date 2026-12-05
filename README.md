# 🇲🇾 RinggitDeals MY — Automated PC Game Regional Price Arbitrage Tracker

**Live Storefront:** [https://sronaldooo.github.io/ringgit-deals-my/](https://sronaldooo.github.io/ringgit-deals-my/)

RinggitDeals MY is a serverless Python + GitHub Actions data pipeline and static web app that helps Malaysian PC gamers identify when global USD sales from **authorized publisher-sourced retailers** (Green Man Gaming, Fanatical, Humble Store) beat **Steam Malaysia's regional MYR pricing**.

## ⚙️ Architecture & Engineering Highlights

* **Zero-Cost Serverless Pipeline:** Scheduled GitHub Actions cron job (`0 */6 * * *`) executes `tracker.py`, persists JSON state directly to the repository, and deploys automatically via GitHub Pages at RM0/month infrastructure cost.
* **Live MYR Regional Arbitrage Engine:** Queries live `USD -> MYR` exchange rates alongside Valve's official `store.steampowered.com/api/appdetails?cc=my` endpoint (with rate-limit backoff) to compute exact Ringgit savings over local Steam pricing.
* **Idempotent Multi-Channel Alerting:** Pushes rich cover-art banners via the Telegram Bot `sendPhoto` API (with automatic graceful fallback to HTML `sendMessage` and rolling 500-item deduplication cache in `posted_deals.json`) plus Discord embed webhooks.
* **Two-Phase Compliance Design:** Respects aggregator redirect rules in Phase 1 while providing modular URL builders for approved official retailer data feeds (Impact / Awin) in Phase 2.

## 🚀 Local Quickstart

```bash
pip install -r requirements.txt
python tracker.py          # refreshes deals.json (alerts are skipped unless credentials are set)
python -m http.server 8000 # open http://localhost:8000
```

## 🧪 Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

Tests run offline (all HTTP calls are mocked) and run automatically on every push and pull request via `.github/workflows/tests.yml`.

## 🔧 Configuration

Set these in **Settings → Secrets and variables → Actions**.

| Name | Type | Default | Purpose |
| --- | --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | secret | – | Bot token for Telegram alerts |
| `TELEGRAM_CHAT_ID` | secret | – | Channel/chat ID (an `@username` also sets the site's Join button) |
| `DISCORD_WEBHOOK_URL` | secret | – | Discord webhook for embed alerts |
| `PUBLIC_TELEGRAM_URL` | variable | derived | Public `t.me` link shown on the site |
| `MIN_RINGGIT_SAVINGS_FOR_ALERT` | variable | `10` | Only alert when a deal beats Steam MY by at least this many RM |
| `AFFILIATE_MODE` | variable | `phase1_cheapshark` | Data source mode |

Locally you can also set `MAX_ALERTS_PER_RUN` (default `5`) and `CHEAPSHARK_PAGE_SIZE` (default `40`).

## 🛡️ Reliability

* Steam prices are fetched in batches with retry and backoff on HTTP 429, so a run makes a handful of Steam calls instead of one per game.
* If an upstream outage returns zero deals, the previous `deals.json` is kept so the site never goes blank.
* If the FX API is down, the last known rate is reused.
* Only the cheapest offer per game is listed when several stores sell it.
* Alerts are only recorded as sent once Telegram or Discord accepts them; the dedupe cache drops the oldest entries first.
* The site shows a warning when the data is more than 12 hours old.

## 📂 Project Layout

```
tracker.py                       # pipeline: fetch → compare → deals.json → alerts
index.html                       # static storefront (no build step, no external JS)
deals.json / posted_deals.json   # state committed by the workflow
tests/                           # pytest suite
.github/workflows/               # scheduled refresh + CI
```
