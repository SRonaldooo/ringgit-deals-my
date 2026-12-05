"""RinggitDeals MY: compares authorized-retailer USD game deals against Steam Malaysia (MYR) prices.

Run on a schedule by GitHub Actions. Writes ``deals.json`` for the static site and
sends Telegram / Discord alerts for new deals that beat Steam MY.
"""

from __future__ import annotations

import html
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

import requests

# =====================================================================
# CONFIGURATION
# =====================================================================
AFFILIATE_MODE = os.getenv("AFFILIATE_MODE", "phase1_cheapshark")
USER_AGENT = "RinggitDealsMY/1.1 (+https://github.com/SRonaldooo/ringgit-deals-my)"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


MIN_RINGGIT_SAVINGS_FOR_ALERT = _env_float("MIN_RINGGIT_SAVINGS_FOR_ALERT", 10.0)
MAX_ALERTS_PER_RUN = _env_int("MAX_ALERTS_PER_RUN", 5)
CHEAPSHARK_PAGE_SIZE = _env_int("CHEAPSHARK_PAGE_SIZE", 40)
POSTED_CACHE_LIMIT = 500
FALLBACK_FX_RATE = 4.45
STEAM_BATCH_SIZE = 20

# Affiliate IDs (Phase 2)
GMG_IMPACT_BASE = os.getenv("GMG_IMPACT_BASE", "")
FANATICAL_AWIN_ID = os.getenv("FANATICAL_AWIN_ID", "")
HUMBLE_PARTNER_ID = os.getenv("HUMBLE_PARTNER_ID", "")

# Bot Credentials (GitHub Secrets / Vars)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
PUBLIC_TELEGRAM_URL = os.getenv("PUBLIC_TELEGRAM_URL", "")
if not PUBLIC_TELEGRAM_URL and TELEGRAM_CHAT_ID.startswith("@"):
    PUBLIC_TELEGRAM_URL = f"https://t.me/{TELEGRAM_CHAT_ID.lstrip('@')}"

DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")

DEALS_FILE = Path("deals.json")
POSTED_CACHE_FILE = Path("posted_deals.json")

# Authorized, publisher-sourced retailers we pull deals from (CheapShark store IDs).
TRACKED_STORE_IDS = ("3", "11", "15")
STORE_NAMES = {
    "1": "Steam",
    "2": "GamersGate",
    "3": "Green Man Gaming",
    "7": "GOG",
    "11": "Humble Store",
    "15": "Fanatical",
    "25": "Epic Games Store",
}

session = requests.Session()
session.headers.update({"User-Agent": USER_AGENT})


# =====================================================================
# STATE HELPERS
# =====================================================================
def load_json(path: Path, default):
    """Reads a JSON file, returning ``default`` if it is missing or corrupt."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        print(f"[WARN] Could not read {path} ({exc}); starting fresh")
        return default


def write_json(path: Path, data) -> None:
    """Writes JSON atomically so a crash never leaves a half-written file behind."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


# =====================================================================
# DATA SOURCES
# =====================================================================
def get_usd_to_myr_rate(previous_rate: float | None = None) -> float:
    """Fetches the live USD->MYR rate, falling back to the last known rate."""
    try:
        resp = session.get("https://open.er-api.com/v6/latest/USD", timeout=10)
        resp.raise_for_status()
        rate = float(resp.json()["rates"]["MYR"])
        if not 2.0 < rate < 10.0:  # sanity check against garbage responses
            raise ValueError(f"implausible rate {rate}")
        return rate
    except Exception as exc:
        fallback = previous_rate or FALLBACK_FX_RATE
        print(f"[WARN] FX lookup failed ({exc}), using fallback {fallback}")
        return fallback


def _parse_price_overview(entry: dict | None) -> dict | None:
    if not entry or not entry.get("success"):
        return None
    data = entry.get("data")
    if not isinstance(data, dict):  # Steam returns [] when there is no price data
        return None
    po = data.get("price_overview")
    if not po or po.get("currency") != "MYR":
        return None
    return {
        "steam_initial_myr": round(po["initial"] / 100.0, 2),
        "steam_final_myr": round(po["final"] / 100.0, 2),
        "steam_discount_pct": int(po.get("discount_percent", 0)),
    }


def _steam_request(app_ids: list[str], retries: int = 3) -> dict | None:
    """Calls Steam appdetails, retrying with backoff on rate limits / network errors."""
    params = {"appids": ",".join(app_ids), "cc": "my", "filters": "price_overview"}
    for attempt in range(retries):
        try:
            resp = session.get(
                "https://store.steampowered.com/api/appdetails", params=params, timeout=15
            )
            if resp.status_code == 429:
                wait = 10 * (attempt + 1)
                print(f"[WARN] Steam rate limit hit; backing off {wait}s...")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            body = resp.json()
            return body if isinstance(body, dict) else None
        except Exception as exc:
            print(f"[WARN] Steam lookup failed for {params['appids']}: {exc}")
            time.sleep(2 * (attempt + 1))
    return None


def get_steam_myr_prices(app_ids: list[str]) -> dict[str, dict]:
    """Looks up Steam Malaysia prices for many apps.

    Steam allows several ``appids`` per call when ``filters=price_overview``, so we batch
    to keep well under the rate limit, then fall back to single lookups for any app the
    batch call did not return.
    """
    unique_ids = list(dict.fromkeys(str(a) for a in app_ids if a))
    prices: dict[str, dict] = {}

    for i in range(0, len(unique_ids), STEAM_BATCH_SIZE):
        chunk = unique_ids[i : i + STEAM_BATCH_SIZE]
        body = _steam_request(chunk) or {}
        for app_id in chunk:
            parsed = _parse_price_overview(body.get(app_id))
            if parsed:
                prices[app_id] = parsed
        time.sleep(1)

    missing = [a for a in unique_ids if a not in prices]
    for app_id in missing:
        body = _steam_request([app_id], retries=2) or {}
        parsed = _parse_price_overview(body.get(app_id))
        if parsed:
            prices[app_id] = parsed
        time.sleep(0.5)

    return prices


def get_steam_myr_price(steam_app_id: str) -> dict | None:
    """Single-app convenience wrapper around :func:`get_steam_myr_prices`."""
    return get_steam_myr_prices([steam_app_id]).get(str(steam_app_id))


def build_official_affiliate_link(store_name: str, product_url: str) -> str:
    """Wraps official retailer product feed URLs in Phase 2."""
    if store_name == "Green Man Gaming" and GMG_IMPACT_BASE:
        return f"{GMG_IMPACT_BASE}?{urlencode({'u': product_url})}"
    if store_name == "Fanatical" and FANATICAL_AWIN_ID:
        return (
            f"https://www.awin1.com/cread.php?awinmid=17993"
            f"&awinaffid={FANATICAL_AWIN_ID}&{urlencode({'ued': product_url})}"
        )
    if store_name == "Humble Store" and HUMBLE_PARTNER_ID:
        sep = "&" if "?" in product_url else "?"
        return f"{product_url}{sep}partner={HUMBLE_PARTNER_ID}"
    return product_url


def build_deal(item: dict, steam_my: dict, fx_rate: float) -> dict:
    """Combines a CheapShark deal with Steam MY pricing into the site's deal record."""
    app_id = str(item["steamAppID"])
    sale_usd = round(float(item["salePrice"]), 2)
    normal_usd = round(float(item.get("normalPrice") or sale_usd), 2)
    est_deal_myr = round(sale_usd * fx_rate, 2)
    savings = round(steam_my["steam_final_myr"] - est_deal_myr, 2)
    savings_pct = (
        round(savings / steam_my["steam_final_myr"] * 100)
        if steam_my["steam_final_myr"] > 0
        else 0
    )

    return {
        "id": item["dealID"],
        "title": item["title"],
        "steam_app_id": app_id,
        "store": STORE_NAMES.get(str(item.get("storeID")), "Authorized Store"),
        "sale_usd": sale_usd,
        "normal_usd": normal_usd,
        "est_deal_myr": est_deal_myr,
        "steam_myr": steam_my["steam_final_myr"],
        "steam_retail_myr": steam_my["steam_initial_myr"],
        "steam_discount_pct": steam_my.get("steam_discount_pct", 0),
        "savings_vs_steam_myr": savings,
        "savings_vs_steam_pct": savings_pct,
        "discount_pct": round(float(item.get("savings") or 0)),
        "metacritic": int(item.get("metacriticScore") or 0) or None,
        "steam_rating_pct": int(item.get("steamRatingPercent") or 0) or None,
        "steam_rating_text": item.get("steamRatingText") or None,
        "thumb": f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg",
        "steam_url": f"https://store.steampowered.com/app/{app_id}/",
        "url": f"https://www.cheapshark.com/redirect?dealID={item['dealID']}",
    }


def dedupe_best_per_game(deals: list[dict]) -> list[dict]:
    """Keeps only the cheapest offer per Steam app (e.g. GMG vs Fanatical for one game)."""
    best: dict[str, dict] = {}
    for deal in deals:
        current = best.get(deal["steam_app_id"])
        if current is None or deal["est_deal_myr"] < current["est_deal_myr"]:
            best[deal["steam_app_id"]] = deal
    return sorted(best.values(), key=lambda d: d["savings_vs_steam_myr"], reverse=True)


def fetch_phase1_deals(fx_rate: float) -> list[dict]:
    """Phase 1: Pulls discounted PC deals via CheapShark and compares with Steam MY."""
    params = {
        "storeID": ",".join(TRACKED_STORE_IDS),
        "onSale": "1",
        "pageSize": str(CHEAPSHARK_PAGE_SIZE),
        "sortBy": "Deal Rating",
    }
    resp = session.get("https://www.cheapshark.com/api/1.0/deals", params=params, timeout=20)
    resp.raise_for_status()
    raw_deals = [d for d in resp.json() if d.get("steamAppID") and d.get("dealID")]

    steam_prices = get_steam_myr_prices([d["steamAppID"] for d in raw_deals])
    print(f"[INFO] Steam MY prices found for {len(steam_prices)}/{len(raw_deals)} deals")

    enriched = []
    for item in raw_deals:
        steam_my = steam_prices.get(str(item["steamAppID"]))
        if not steam_my:
            continue
        try:
            enriched.append(build_deal(item, steam_my, fx_rate))
        except (KeyError, TypeError, ValueError) as exc:
            print(f"[WARN] Skipping malformed deal {item.get('title')!r}: {exc}")

    return dedupe_best_per_game(enriched)


def load_official_feeds_stub(fx_rate: float) -> list[dict]:
    raise NotImplementedError("Populate with your GMG Impact / Fanatical Awin feed credentials.")


# =====================================================================
# ALERTS
# =====================================================================
def deal_cache_key(deal: dict) -> str:
    return f"{deal['steam_app_id']}:{deal['store']}:{deal['sale_usd']}"


def format_telegram_caption(deal: dict) -> str:
    safe_title = html.escape(deal["title"])
    safe_store = html.escape(deal["store"])
    safe_url = html.escape(deal["url"], quote=True)
    steam_line = f"🇲🇾 Steam Malaysia Right Now: RM {deal['steam_myr']:.2f}"
    if deal.get("steam_discount_pct"):
        steam_line += f" (on sale -{deal['steam_discount_pct']}%)"
    return (
        f"🔥 <b>{safe_title}</b> ({safe_store})\n"
        f"💰 Deal Price: <b>~RM {deal['est_deal_myr']:.2f}</b> (${deal['sale_usd']:.2f} USD)\n"
        f"{steam_line}\n"
        f"✅ <b>Beats Steam MY by RM {deal['savings_vs_steam_myr']:.2f}</b>\n"
        f"🔗 <a href=\"{safe_url}\">Grab Official Steam Key</a>\n"
        f"<i>(Official publisher-sourced key • Disclosure: partner link)</i>"
    )


def send_telegram(deal: dict) -> bool:
    caption = format_telegram_caption(deal)
    base = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
    try:
        r = session.post(
            f"{base}/sendPhoto",
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "photo": deal["thumb"],
                "caption": caption,
                "parse_mode": "HTML",
            },
            timeout=15,
        )
        if not r.ok:
            print(f"[WARN] sendPhoto failed ({r.status_code}), falling back to sendMessage...")
            r = session.post(
                f"{base}/sendMessage",
                json={"chat_id": TELEGRAM_CHAT_ID, "text": caption, "parse_mode": "HTML"},
                timeout=10,
            )
        if r.ok:
            print(f"[OK] Sent Telegram alert for {deal['title']}")
            return True
        print(f"[ERROR] Telegram failed ({r.status_code}): {r.text[:300]}")
    except requests.RequestException as exc:
        print(f"[ERROR] Telegram request error: {exc.__class__.__name__}")
    return False


def send_discord(deal: dict) -> bool:
    steam_line = f"**Steam Malaysia:** RM {deal['steam_myr']:.2f}"
    if deal.get("steam_discount_pct"):
        steam_line += f" (on sale -{deal['steam_discount_pct']}%)"
    payload = {
        "embeds": [{
            "title": f"🔥 {deal['title']} ({deal['store']})"[:256],
            "url": deal["url"],
            "description": (
                f"**Deal Price:** ~RM {deal['est_deal_myr']:.2f} (${deal['sale_usd']:.2f} USD)\n"
                f"{steam_line}\n"
                f"✅ **Saves RM {deal['savings_vs_steam_myr']:.2f} vs Steam MY**"
            ),
            "image": {"url": deal["thumb"]},
            "color": 1096065,
        }]
    }
    try:
        r = session.post(DISCORD_WEBHOOK_URL, json=payload, timeout=10)
        if r.ok:
            print(f"[OK] Sent Discord alert for {deal['title']}")
            return True
        print(f"[ERROR] Discord failed ({r.status_code}): {r.text[:300]}")
    except requests.RequestException as exc:
        print(f"[ERROR] Discord request error: {exc.__class__.__name__}")
    return False


def select_new_alerts(deals: list[dict], posted: list[str], limit: int) -> list[dict]:
    """Returns up to ``limit`` deals worth alerting about that were not alerted before."""
    seen = set(posted)
    picked = []
    for deal in deals:
        if deal["savings_vs_steam_myr"] < MIN_RINGGIT_SAVINGS_FOR_ALERT:
            continue
        if deal_cache_key(deal) in seen:
            continue
        picked.append(deal)
        if len(picked) >= limit:
            break
    return picked


def send_alerts(deals: list[dict]) -> None:
    """Sends cover-art alerts to Telegram (with text fallback) and Discord."""
    telegram_on = bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)
    discord_on = bool(DISCORD_WEBHOOK_URL)
    if not (telegram_on or discord_on):
        print("[INFO] No alert channels configured; skipping alerts")
        return

    # Cache is kept in insertion order (oldest first) so trimming drops the oldest keys.
    posted: list[str] = load_json(POSTED_CACHE_FILE, [])
    if not isinstance(posted, list):
        posted = []

    try:
        for deal in select_new_alerts(deals, posted, MAX_ALERTS_PER_RUN):
            delivered = False
            if telegram_on:
                delivered |= send_telegram(deal)
            if discord_on:
                delivered |= send_discord(deal)
            if delivered:
                posted.append(deal_cache_key(deal))
            time.sleep(1)  # stay friendly with Telegram's per-chat rate limit
    finally:
        write_json(POSTED_CACHE_FILE, posted[-POSTED_CACHE_LIMIT:])


# =====================================================================
# ENTRY POINT
# =====================================================================
def main() -> int:
    previous = load_json(DEALS_FILE, {})
    fx_rate = get_usd_to_myr_rate(previous.get("usd_to_myr"))

    if AFFILIATE_MODE == "phase1_cheapshark":
        deals = fetch_phase1_deals(fx_rate)
    else:
        deals = load_official_feeds_stub(fx_rate)

    if not deals and previous.get("deals"):
        # An empty result almost always means an upstream outage or rate limit:
        # keep serving the last good snapshot instead of blanking the site.
        print("[WARN] No deals fetched; keeping previous deals.json untouched")
        return 1

    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "usd_to_myr": fx_rate,
        "telegram_url": PUBLIC_TELEGRAM_URL or previous.get("telegram_url", ""),
        "deals": deals,
    }
    write_json(DEALS_FILE, payload)
    print(f"[OK] Saved {len(deals)} deals to {DEALS_FILE} (1 USD = RM {fx_rate})")
    send_alerts(deals)
    return 0


if __name__ == "__main__":
    sys.exit(main())
