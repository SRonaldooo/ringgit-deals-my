import json

import pytest

import tracker


def cheapshark_item(**overrides):
    item = {
        "dealID": "abc123",
        "title": "Test Game",
        "steamAppID": "412020",
        "storeID": "15",
        "salePrice": "4.49",
        "normalPrice": "29.99",
        "savings": "85.028343",
        "metacriticScore": "82",
        "steamRatingPercent": "88",
        "steamRatingText": "Very Positive",
    }
    item.update(overrides)
    return item


STEAM_MY = {"steam_initial_myr": 93.9, "steam_final_myr": 93.9, "steam_discount_pct": 0}


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body
        self.ok = 200 <= status_code < 300
        self.text = json.dumps(body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(tracker.time, "sleep", lambda *_: None)


@pytest.fixture
def tmp_state(tmp_path, monkeypatch):
    monkeypatch.setattr(tracker, "DEALS_FILE", tmp_path / "deals.json")
    monkeypatch.setattr(tracker, "POSTED_CACHE_FILE", tmp_path / "posted_deals.json")
    return tmp_path


# ---------------------------------------------------------------- build_deal
def test_build_deal_computes_myr_savings():
    deal = tracker.build_deal(cheapshark_item(), STEAM_MY, fx_rate=4.0)
    assert deal["store"] == "Fanatical"
    assert deal["est_deal_myr"] == 17.96
    assert deal["savings_vs_steam_myr"] == round(93.9 - 17.96, 2)
    assert deal["savings_vs_steam_pct"] == 81
    assert deal["discount_pct"] == 85
    assert deal["metacritic"] == 82
    assert deal["steam_url"] == "https://store.steampowered.com/app/412020/"


def test_build_deal_handles_missing_optional_fields():
    item = cheapshark_item(metacriticScore="0", steamRatingPercent=None, normalPrice=None)
    deal = tracker.build_deal(item, STEAM_MY, fx_rate=4.0)
    assert deal["metacritic"] is None
    assert deal["steam_rating_pct"] is None
    assert deal["normal_usd"] == 4.49


def test_build_deal_unknown_store():
    deal = tracker.build_deal(cheapshark_item(storeID="999"), STEAM_MY, fx_rate=4.0)
    assert deal["store"] == "Authorized Store"


# ------------------------------------------------------------- dedupe/sort
def test_dedupe_keeps_cheapest_offer_per_game_and_sorts_by_savings():
    gmg = tracker.build_deal(cheapshark_item(storeID="3", salePrice="4.50"), STEAM_MY, 4.0)
    fan = tracker.build_deal(cheapshark_item(storeID="15", salePrice="2.24"), STEAM_MY, 4.0)
    other = tracker.build_deal(
        cheapshark_item(steamAppID="1", dealID="x", salePrice="1.00"),
        {**STEAM_MY, "steam_final_myr": 10.0},
        4.0,
    )
    result = tracker.dedupe_best_per_game([gmg, other, fan])
    assert [d["store"] for d in result] == ["Fanatical", "Fanatical"]
    assert result[0]["sale_usd"] == 2.24
    assert result[0]["savings_vs_steam_myr"] > result[1]["savings_vs_steam_myr"]


# ------------------------------------------------------------- steam parse
def test_parse_price_overview_variants():
    good = {"success": True, "data": {"price_overview": {
        "currency": "MYR", "initial": 9390, "final": 4695, "discount_percent": 50}}}
    assert tracker._parse_price_overview(good) == {
        "steam_initial_myr": 93.9, "steam_final_myr": 46.95, "steam_discount_pct": 50}
    assert tracker._parse_price_overview({"success": True, "data": []}) is None
    assert tracker._parse_price_overview({"success": False}) is None
    assert tracker._parse_price_overview(None) is None
    usd = {"success": True, "data": {"price_overview": {
        "currency": "USD", "initial": 1, "final": 1, "discount_percent": 0}}}
    assert tracker._parse_price_overview(usd) is None


def test_get_steam_prices_batches_and_falls_back(monkeypatch):
    calls = []

    def fake_get(url, params=None, timeout=None):
        ids = params["appids"].split(",")
        calls.append(ids)
        po = {"currency": "MYR", "initial": 1000, "final": 500, "discount_percent": 50}
        if len(ids) > 1:  # batch call omits app "2"
            return FakeResponse(body={"1": {"success": True, "data": {"price_overview": po}}})
        return FakeResponse(body={ids[0]: {"success": True, "data": {"price_overview": po}}})

    monkeypatch.setattr(tracker.session, "get", fake_get)
    prices = tracker.get_steam_myr_prices(["1", "2", "1"])
    assert set(prices) == {"1", "2"}
    assert calls == [["1", "2"], ["2"]]


def test_steam_request_retries_on_429(monkeypatch):
    responses = iter([FakeResponse(429), FakeResponse(body={"ok": 1})])
    monkeypatch.setattr(tracker.session, "get", lambda *a, **k: next(responses))
    assert tracker._steam_request(["1"]) == {"ok": 1}


# --------------------------------------------------------------------- FX
def test_fx_falls_back_to_previous_rate(monkeypatch):
    def boom(*a, **k):
        raise ConnectionError("offline")

    monkeypatch.setattr(tracker.session, "get", boom)
    assert tracker.get_usd_to_myr_rate(4.2) == 4.2
    assert tracker.get_usd_to_myr_rate(None) == tracker.FALLBACK_FX_RATE


def test_fx_rejects_implausible_rate(monkeypatch):
    monkeypatch.setattr(
        tracker.session, "get", lambda *a, **k: FakeResponse(body={"rates": {"MYR": 0.0}})
    )
    assert tracker.get_usd_to_myr_rate(4.3) == 4.3


# ----------------------------------------------------------------- alerts
def make_deal(app_id, savings, sale=1.0):
    return {
        "steam_app_id": app_id, "store": "Fanatical", "sale_usd": sale, "title": f"<Game {app_id}>",
        "url": "https://example.com/?a=1&b=2", "thumb": "https://example.com/x.jpg",
        "est_deal_myr": 4.0, "steam_myr": 4.0 + savings, "savings_vs_steam_myr": savings,
        "steam_discount_pct": 0,
    }


def test_select_new_alerts_filters_seen_and_small_savings():
    deals = [make_deal("1", 50), make_deal("2", 5), make_deal("3", 30), make_deal("4", 20)]
    posted = ["3:Fanatical:1.0"]
    picked = tracker.select_new_alerts(deals, posted, limit=5)
    assert [d["steam_app_id"] for d in picked] == ["1", "4"]
    assert len(tracker.select_new_alerts(deals, [], limit=1)) == 1


def test_telegram_caption_escapes_html():
    caption = tracker.format_telegram_caption(make_deal("1", 50))
    assert "&lt;Game 1&gt;" in caption
    assert "a=1&amp;b=2" in caption


def test_send_alerts_skips_when_no_channels(tmp_state, monkeypatch):
    monkeypatch.setattr(tracker, "TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr(tracker, "DISCORD_WEBHOOK_URL", "")
    tracker.send_alerts([make_deal("1", 50)])
    assert not tracker.POSTED_CACHE_FILE.exists()


def test_send_alerts_only_caches_delivered_and_trims_oldest(tmp_state, monkeypatch):
    monkeypatch.setattr(tracker, "TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr(tracker, "DISCORD_WEBHOOK_URL", "https://discord.test/hook")
    monkeypatch.setattr(tracker, "POSTED_CACHE_LIMIT", 3)
    tracker.write_json(tracker.POSTED_CACHE_FILE, ["old:a:1", "old:b:1"])
    monkeypatch.setattr(tracker, "send_discord", lambda d: d["steam_app_id"] != "2")

    tracker.send_alerts([make_deal("1", 50), make_deal("2", 40), make_deal("3", 30)])

    cache = json.loads(tracker.POSTED_CACHE_FILE.read_text())
    assert cache == ["old:b:1", "1:Fanatical:1.0", "3:Fanatical:1.0"]


# ------------------------------------------------------------------- main
def test_main_keeps_previous_snapshot_when_fetch_is_empty(tmp_state, monkeypatch):
    previous = {"updated_at": "x", "usd_to_myr": 4.2, "deals": [make_deal("1", 50)]}
    tracker.write_json(tracker.DEALS_FILE, previous)
    monkeypatch.setattr(tracker, "get_usd_to_myr_rate", lambda prev: prev)
    monkeypatch.setattr(tracker, "fetch_phase1_deals", lambda fx: [])

    assert tracker.main() == 1
    assert json.loads(tracker.DEALS_FILE.read_text()) == previous


def test_main_writes_payload(tmp_state, monkeypatch):
    monkeypatch.setattr(tracker, "get_usd_to_myr_rate", lambda prev: 4.1)
    monkeypatch.setattr(tracker, "fetch_phase1_deals", lambda fx: [make_deal("1", 50)])
    monkeypatch.setattr(tracker, "send_alerts", lambda deals: None)

    assert tracker.main() == 0
    payload = json.loads(tracker.DEALS_FILE.read_text())
    assert payload["usd_to_myr"] == 4.1
    assert len(payload["deals"]) == 1


def test_load_json_survives_corrupt_file(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert tracker.load_json(bad, []) == []
