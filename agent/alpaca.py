"""Minimal Alpaca REST client (paper trading endpoint only)."""
import time
import requests

from .config import ALPACA_KEY_ID, ALPACA_SECRET_KEY, ALPACA_TRADING_URL, ALPACA_DATA_URL

assert "paper-api" in ALPACA_TRADING_URL, "This build only ever talks to the paper endpoint"

S = requests.Session()
S.headers.update({
    "APCA-API-KEY-ID": ALPACA_KEY_ID,
    "APCA-API-SECRET-KEY": ALPACA_SECRET_KEY,
    "accept": "application/json",
})


class AlpacaError(Exception):
    pass


def _req(method, url, **kw):
    for attempt in range(3):
        r = S.request(method, url, timeout=30, **kw)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(2 + attempt * 3)
            continue
        if r.status_code >= 400:
            raise AlpacaError(f"{method} {url} -> {r.status_code}: {r.text[:300]}")
        return r.json() if r.text else {}
    raise AlpacaError(f"{method} {url} failed after retries: {r.status_code} {r.text[:200]}")


def t(method, path, **kw):
    return _req(method, ALPACA_TRADING_URL + path, **kw)


def d(path, **kw):
    return _req("GET", ALPACA_DATA_URL + path, **kw)


# trading
def account():
    return t("GET", "/account")


def clock():
    return t("GET", "/clock")


def calendar(start, end):
    return t("GET", "/calendar", params={"start": start, "end": end})


def positions():
    return t("GET", "/positions")


def asset(symbol):
    try:
        return t("GET", f"/assets/{symbol}")
    except AlpacaError:
        return None


def submit_order(symbol, qty, side, tif="day", client_order_id=None):
    body = {"symbol": symbol, "qty": str(int(qty)), "side": side, "type": "market",
            "time_in_force": tif}
    if client_order_id:
        body["client_order_id"] = client_order_id[:48]
    return t("POST", "/orders", json=body)


def get_order(order_id):
    return t("GET", f"/orders/{order_id}")


def cancel_order(order_id):
    try:
        t("DELETE", f"/orders/{order_id}")
        return True
    except AlpacaError:
        return False


def open_orders():
    return t("GET", "/orders", params={"status": "open", "limit": 500})


# market data
def snapshots(symbols):
    out = {}
    syms = sorted(set(symbols))
    for i in range(0, len(syms), 50):
        chunk = syms[i:i + 50]
        try:
            res = d("/v2/stocks/snapshots", params={"symbols": ",".join(chunk), "feed": "iex"})
        except AlpacaError:
            continue
        out.update(res or {})
    return out


def news(start_iso, limit=50):
    items, token = [], None
    for _ in range(4):
        params = {"start": start_iso, "limit": limit, "sort": "desc", "include_content": "false"}
        if token:
            params["page_token"] = token
        res = d("/v1beta1/news", params=params)
        items += res.get("news", [])
        token = res.get("next_page_token")
        if not token:
            break
    return items


_assets = None


def us_assets():
    """symbol -> {name, exchange} for active, tradable US equities on major exchanges."""
    global _assets
    if _assets is None:
        rows = t("GET", "/assets", params={"status": "active", "asset_class": "us_equity"})
        _assets = {a["symbol"]: {"name": a.get("name") or "", "exchange": a.get("exchange")}
                   for a in rows if a.get("tradable") and a.get("exchange") in
                   ("NYSE", "NASDAQ", "AMEX", "ARCA", "BATS")}
    return _assets
