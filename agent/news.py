"""News and filing sources. Each item: id, source, symbols, headline, summary, url, published."""
import hashlib
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta

import requests

from . import alpaca
from .config import BOT_EMAIL

UA = {"User-Agent": f"AnchorlinePilot/1.0 {BOT_EMAIL or 'pilot-bot'}",
      "Accept-Encoding": "gzip, deflate"}

TICKER_RE = re.compile(
    r"\((?:NYSE|NASDAQ|Nasdaq|NYSE American|NYSE MKT|NasdaqGS|NasdaqGM|NasdaqCM|Cboe BZX)"
    r"(?:\s*[A-Za-z]*)?\s*:\s*([A-Z]{1,5}(?:\.[A-Z])?)\)")


def _hid(*parts):
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def alpaca_benzinga(since):
    out = []
    for n in alpaca.news(_iso(since)):
        syms = [s for s in (n.get("symbols") or []) if s.isalpha() and len(s) <= 5]
        if not syms or len(syms) > 4:  # skip broad market round-ups
            continue
        out.append({
            "id": f"bz-{n['id']}", "source": "alpaca_benzinga", "symbols": syms,
            "headline": n.get("headline", ""), "summary": (n.get("summary") or "")[:500],
            "url": n.get("url") or "", "published": n.get("created_at"),
            "author": n.get("author", ""),
        })
    return out


_cik_map = None


def _cik_to_ticker():
    global _cik_map
    if _cik_map is None:
        r = requests.get("https://www.sec.gov/files/company_tickers.json", headers=UA, timeout=30)
        r.raise_for_status()
        _cik_map = {}
        for row in r.json().values():
            _cik_map.setdefault(int(row["cik_str"]), row["ticker"])
    return _cik_map


def sec_8k(since):
    url = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&company="
           "&dateb=&owner=include&start=0&count=100&output=atom")
    r = requests.get(url, headers=UA, timeout=30)
    r.raise_for_status()
    ns = {"a": "http://www.w3.org/2005/Atom"}
    root = ET.fromstring(r.content)
    cmap = _cik_to_ticker()
    out = []
    for e in root.findall("a:entry", ns):
        title = e.findtext("a:title", "", ns)
        m = re.search(r"\((\d{6,10})\)", title)
        if not m:
            continue
        ticker = cmap.get(int(m.group(1)))
        if not ticker:
            continue
        updated = e.findtext("a:updated", "", ns)
        try:
            pub = datetime.fromisoformat(updated)
        except Exception:
            continue
        if pub < since:
            continue
        link = e.find("a:link", ns)
        href = link.get("href") if link is not None else ""
        summ = re.sub(r"<[^>]+>", " ", e.findtext("a:summary", "", ns))
        summ = re.sub(r"\s+", " ", summ).strip()
        out.append({
            "id": "sec-" + _hid(href), "source": "sec_edgar_8k", "symbols": [ticker],
            "headline": title, "summary": summ[:500], "url": href, "published": _iso(pub),
        })
    return out


FETCHERS = [alpaca_benzinga, sec_8k]


def gather(since):
    """Return (items, errors). A failing source never stops the run."""
    items, errors = [], []
    for f in FETCHERS:
        try:
            items += f(since)
        except Exception as ex:  # noqa: BLE001
            errors.append(f"{f.__name__}: {ex}"[:200])
    return items, errors


if __name__ == "__main__":
    since = datetime.now(timezone.utc) - timedelta(hours=12)
    for f in FETCHERS[1:]:  # alpaca needs keys
        try:
            res = f(since)
            print(f.__name__, len(res), res[:2])
        except Exception as ex:
            print(f.__name__, "ERROR", ex)


def enrich_sec(item, max_chars=1800):
    """Pull the press-release exhibit (or the 8-K body) text so the model sees the substance."""
    try:
        idx = requests.get(item["url"], headers=UA, timeout=20).text
        links = [l for l in re.findall(r'href="(?:/ix\?doc=)?(/Archives/edgar/data/[^"]+\.htm)"', idx)
                 if not l.endswith("-index.htm")]
        if not links:
            return item
        pick = next((l for l in links if re.search(r"ex-?99|ex99|exhibit99", l, re.I)), links[0])
        doc = requests.get("https://www.sec.gov" + pick, headers=UA, timeout=20).text
        doc = re.sub(r"(?is)<(script|style).*?</\1>", " ", doc)
        txt = re.sub(r"<[^>]+>", " ", doc)
        txt = re.sub(r"&#?\w+;", " ", txt)
        txt = re.sub(r"\s+", " ", txt).strip()
        if "ex" not in pick.lower().rsplit("/", 1)[-1]:
            # 8-K body: skip the cover page boilerplate, start at the first reported Item
            m = next((m for m in re.finditer(r"Item\s+\d\.\d\d", txt) if m.start() > 600), None)
            if m:
                txt = txt[m.start():]
        item["summary"] = (item["summary"] + " | " + txt[:max_chars]).strip()
        item["doc_url"] = "https://www.sec.gov" + pick
    except Exception:  # noqa: BLE001
        pass
    return item


_STOP = {"inc", "corp", "corporation", "co", "company", "ltd", "limited", "plc", "holdings", "holding",
         "group", "the", "class", "common", "stock", "shares", "ordinary", "sa", "nv", "ag", "llc", "lp",
         "trust", "international", "technologies", "technology", "american", "depositary", "ads", "new",
         "of", "and", "&", "a", "b", "c", "-", "inc.", "corp.", "co.", "ltd."}


def _name_tokens(name):
    words = re.findall(r"[A-Za-z0-9']+", name.lower())
    return [w for w in words if w not in _STOP and len(w) >= 3][:2]


def matches_company(symbol, item, assets):
    """True if the news really is about the US-listed company behind this ticker."""
    a = assets.get(symbol)
    if not a:
        return False
    text = (item.get("headline", "") + " " + item.get("summary", "")).lower()
    if item["source"] == "sec_edgar_8k":
        return True  # mapped from the filer's own SEC CIK
    toks = _name_tokens(a["name"])
    if not toks:
        return symbol.lower() in text
    return toks[0] in text or f"({symbol.lower()})" in text or f":{symbol.lower()}" in text.replace(" ", "")
