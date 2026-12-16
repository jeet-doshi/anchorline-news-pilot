"""One run of the pilot ("tick"). Scheduled every ~10 minutes by GitHub Actions.

Order of work each run:
 1. read new emails (rule changes from the investment head are applied immediately)
 2. reconcile orders with Alpaca (fills, closed trades -> learning)
 3. if the market is open: manage exits, then look for new news-driven entries
 4. send the daily report once per day before the US open (and a final one after the pilot)
"""
import math
import sys
import traceback
import uuid
from datetime import datetime, timedelta, timezone, date
from zoneinfo import ZoneInfo

from . import alpaca, brain, mailer, news, store
from .config import (OWNER_EMAIL, REPORT_TO, PILOT_START, PILOT_END, STARTING_CAPITAL,
                     DASHBOARD_URL, MODEL)
from .report import build_report

ET = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")
SEC_USEFUL_ITEMS = ("1.01", "2.01", "2.02", "7.01", "8.01", "1.05", "2.05", "2.06", "3.01", "4.02")

LOG = []


def log(msg):
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
    line = f"{stamp} {msg}"
    print(line, flush=True)
    LOG.append(line)


# ------------------------------------------------------------------ calendar helpers
_cal = None


def trading_days():
    global _cal
    if _cal is None:
        cal = alpaca.calendar("2026-12-01", "2027-01-15")
        _cal = [c["date"] for c in cal]
    return _cal


def day_offset(day_str, n):
    days = trading_days()
    if day_str not in days:
        later = [d for d in days if d > day_str]
        if not later:
            return day_str
        day_str, n = later[0], max(0, n - 1)
    i = days.index(day_str)
    return days[min(i + n, len(days) - 1)]


def days_left_in_pilot(today):
    return len([d for d in trading_days() if today <= d <= PILOT_END])


# ------------------------------------------------------------------ email
def process_inbox(state, trades):
    try:
        msgs = mailer.fetch_recent(set(state["seen_emails"]))
    except Exception as ex:  # noqa: BLE001
        log(f"inbox error: {ex}")
        return
    for m in msgs:
        state["seen_emails"].append(m["message_id"])
        entry = {"received": datetime.now(timezone.utc).isoformat(), "from": m["from"],
                 "subject": m["subject"], "date": m["date"], "auth_pass": m["auth_pass"]}
        if m["from"] != OWNER_EMAIL:
            entry["action"] = "ignored: sender is not the investment head, so no rules were changed"
            state["inbox_log"].append(entry)
            log(f"ignored email from {m['from']}: {m['subject']}")
            continue
        try:
            status = {"rules": state["rules"], "summary": status_summary(state, trades)}
            parsed = brain.read_email(m["from"], m["subject"], m["body"], status)
        except Exception as ex:  # noqa: BLE001
            entry["action"] = f"error reading email: {ex}"
            state["inbox_log"].append(entry)
            continue
        entry.update({"category": parsed.category, "summary": parsed.summary})
        applied = []
        if parsed.category == "rule_change":
            applied = apply_changes(state, parsed.changes)
            state["rule_changes"].append({
                "received": entry["received"], "subject": m["subject"],
                "summary": parsed.summary, "applied": applied,
                "body": m["body"][:1500],
            })
        entry["applied"] = applied
        entry["action"] = "rules updated" if applied else "replied"
        state["inbox_log"].append(entry)
        log(f"email from owner [{parsed.category}] applied={applied}")
        try:
            reply = parsed.reply
            if applied:
                reply += "\n\nChanges now in force:\n- " + "\n- ".join(applied)
            reply += "\n\n- Anchorline autonomous pilot"
            subj = m["subject"] if m["subject"].lower().startswith("re:") else "Re: " + m["subject"]
            mailer.send(OWNER_EMAIL, subj, reply, in_reply_to=m["message_id"], references=m["references"])
        except Exception as ex:  # noqa: BLE001
            log(f"reply failed: {ex}")


def apply_changes(state, ch):
    r = state["rules"]
    applied = []
    for f in ("max_position_pct", "max_hold_trading_days", "min_cash_pct", "stop_loss_pct",
              "take_profit_pct", "max_new_trades_per_day", "max_open_positions", "trading_enabled"):
        v = getattr(ch, f)
        if v is not None and v != r.get(f):
            applied.append(f"{f}: {r.get(f)} -> {v}")
            r[f] = v
    for s in ch.banned_symbols_add:
        s = s.upper().strip()
        if s and s not in r["banned_symbols"]:
            r["banned_symbols"].append(s)
            applied.append(f"banned {s}")
    for s in ch.banned_symbols_remove:
        s = s.upper().strip()
        if s in r["banned_symbols"]:
            r["banned_symbols"].remove(s)
            applied.append(f"unbanned {s}")
    if ch.allowed_symbols_only is not None:
        r["allowed_symbols_only"] = [s.upper() for s in ch.allowed_symbols_only]
        applied.append(f"only trade: {r['allowed_symbols_only'] or 'any'}")
    if ch.close_all_now:
        state.setdefault("pending_closes", []).append("*")
        applied.append("close all positions as soon as the market is open")
    for s in ch.close_symbols_now:
        state.setdefault("pending_closes", []).append(s.upper())
        applied.append(f"close {s.upper()} as soon as the market is open")
    for e in ch.extra_recipients:
        r.setdefault("report_cc", [])
        if e not in r["report_cc"]:
            r["report_cc"].append(e)
            applied.append(f"report also sent to {e}")
    if ch.new_instruction:
        r["extra_instructions"].append({"since": datetime.now(timezone.utc).isoformat(),
                                        "text": ch.new_instruction})
        applied.append(f"new standing instruction: {ch.new_instruction}")
    return applied


# ------------------------------------------------------------------ order reconciliation
def reconcile(state, trades):
    for tr in trades:
        try:
            if tr["status"] == "pending" and tr.get("entry_order_id"):
                o = alpaca.get_order(tr["entry_order_id"])
                if o["status"] == "filled":
                    tr["status"] = "open"
                    tr["qty"] = float(o["filled_qty"])
                    tr["entry_price"] = float(o["filled_avg_price"])
                    tr["entry_time"] = o["filled_at"]
                    log(f"entry filled {tr['symbol']} {tr['qty']} @ {tr['entry_price']}")
                elif o["status"] in ("canceled", "expired", "rejected"):
                    if float(o.get("filled_qty") or 0) > 0:
                        tr["status"] = "open"
                        tr["qty"] = float(o["filled_qty"])
                        tr["entry_price"] = float(o["filled_avg_price"])
                        tr["entry_time"] = o.get("filled_at") or o.get("updated_at")
                    else:
                        tr["status"] = "cancelled"
                        tr["exit_reason"] = f"entry order {o['status']}"
            if tr["status"] == "open" and tr.get("exit_order_id"):
                o = alpaca.get_order(tr["exit_order_id"])
                if o["status"] == "filled":
                    close_trade(state, tr, float(o["filled_avg_price"]), o["filled_at"])
                elif o["status"] in ("canceled", "expired", "rejected"):
                    tr["exit_order_id"] = None
                    tr["exit_kind"] = None
        except Exception as ex:  # noqa: BLE001
            log(f"reconcile {tr.get('symbol')}: {ex}")


def close_trade(state, tr, price, when):
    tr["status"] = "closed"
    tr["exit_price"] = price
    tr["exit_time"] = when
    tr["pnl_usd"] = round((price - tr["entry_price"]) * tr["qty"], 2)
    tr["return_pct"] = round((price / tr["entry_price"] - 1) * 100, 3)
    src = state["sources"].setdefault(tr["source"], {"prior": 0.5, "wins": 0, "losses": 0, "trades": 0,
                                                     "pnl_usd": 0.0, "avg_return_pct": 0.0, "trust": 0.5})
    before = src["trust"]
    src["trades"] += 1
    if tr["pnl_usd"] > 0:
        src["wins"] += 1
    else:
        src["losses"] += 1
    src["pnl_usd"] = round(src["pnl_usd"] + tr["pnl_usd"], 2)
    src["avg_return_pct"] = round(src["avg_return_pct"] + (tr["return_pct"] - src["avg_return_pct"]) / src["trades"], 3)
    after = store.recompute_trust(src)
    verdict = "right" if tr["pnl_usd"] > 0 else "wrong"
    tr["lesson"] = (f"Expected {tr.get('expected_move_pct', 0):+.1f}%, got {tr['return_pct']:+.2f}% "
                    f"({tr.get('exit_reason')}). The {tr['source']} signal was {verdict}; "
                    f"its trust moved {before:.2f} -> {after:.2f}.")
    log(f"closed {tr['symbol']} pnl {tr['pnl_usd']} ({tr['return_pct']}%), {tr['source']} trust {before}->{after}")


# ------------------------------------------------------------------ exits
def submit_exit(tr, reason, tif="day"):
    pos_qty = int(math.floor(tr["qty"]))
    if pos_qty < 1:
        return
    o = alpaca.submit_order(tr["symbol"], pos_qty, "sell", tif=tif,
                            client_order_id=f"al-{tr['id']}-x-{uuid.uuid4().hex[:4]}")
    tr["exit_order_id"] = o["id"]
    tr["exit_kind"] = tif
    tr["exit_reason"] = reason
    log(f"exit {tr['symbol']} ({reason}, {tif})")


def manage_exits(state, trades, now_et, today):
    rules = state["rules"]
    try:
        pos = {p["symbol"]: p for p in alpaca.positions()}
    except Exception as ex:  # noqa: BLE001
        log(f"positions error: {ex}")
        return
    acct = alpaca.account()
    equity = float(acct["equity"])
    pending = state.get("pending_closes", [])
    hhmm = now_et.hour * 60 + now_et.minute
    for tr in trades:
        if tr["status"] != "open":
            continue
        p = pos.get(tr["symbol"])
        if p is None:
            # position gone without our exit order: record at last known price
            if not tr.get("exit_order_id"):
                snap = alpaca.snapshots([tr["symbol"]]).get(tr["symbol"], {})
                px = float((snap.get("latestTrade") or {}).get("p") or tr["entry_price"])
                tr["exit_reason"] = "position no longer held"
                close_trade(state, tr, px, datetime.now(timezone.utc).isoformat())
            continue
        price = float(p["current_price"])
        ret = (price / tr["entry_price"] - 1) * 100
        tr["last_price"] = price
        tr["unrealized_pct"] = round(ret, 3)
        deadline = min(tr["planned_exit_date"],
                       day_offset(tr["entry_date"], int(rules["max_hold_trading_days"]) - 1), PILOT_END)
        tr["deadline"] = deadline
        reason = None
        if "*" in pending or tr["symbol"] in pending:
            reason = "closed on instruction from investment head"
        elif ret <= -float(rules["stop_loss_pct"]):
            reason = f"stop-loss ({ret:.2f}%)"
        elif ret >= float(rules["take_profit_pct"]):
            reason = f"take-profit ({ret:.2f}%)"
        elif today > deadline:
            reason = "holding limit reached"
        elif today == deadline and hhmm >= 15 * 60 + 30:
            reason = "planned exit at end of holding period"
        if reason:
            if tr.get("exit_order_id"):
                if tr.get("exit_kind") == "cls" and "planned" not in reason:
                    if alpaca.cancel_order(tr["exit_order_id"]):
                        tr["exit_order_id"] = None  # sell next run once cancel settles
                continue
            try:
                submit_exit(tr, reason)
            except Exception as ex:  # noqa: BLE001
                log(f"exit failed {tr['symbol']}: {ex}")
            continue
        # planned exit day: park a market-on-close order so the exit happens even if a later run is late
        if today == deadline and not tr.get("exit_order_id") and hhmm < 15 * 60 + 40:
            try:
                submit_exit(tr, "planned exit at end of holding period (market-on-close)", tif="cls")
            except Exception as ex:  # noqa: BLE001
                log(f"MOC not accepted for {tr['symbol']}, will sell at 15:30 ET instead: {ex}")
            continue
        # position grew above the cap (or the cap was lowered): trim back
        mv = float(p["market_value"])
        cap = float(rules["max_position_pct"]) / 100 * equity
        if mv > cap * 1.0 and not tr.get("exit_order_id"):
            excess = int(math.ceil((mv - cap * 0.95) / price))
            if 0 < excess < tr["qty"]:
                try:
                    alpaca.submit_order(tr["symbol"], excess, "sell",
                                        client_order_id=f"al-{tr['id']}-trim-{uuid.uuid4().hex[:4]}")
                    tr["qty"] -= excess
                    tr.setdefault("trims", []).append({"qty": excess, "price": price,
                                                       "time": datetime.now(timezone.utc).isoformat()})
                    log(f"trimmed {tr['symbol']} by {excess} to respect {rules['max_position_pct']}% cap")
                except Exception as ex:  # noqa: BLE001
                    log(f"trim failed {tr['symbol']}: {ex}")
    state["pending_closes"] = []


# ------------------------------------------------------------------ entries
def find_entries(state, trades, now_utc, now_et, today):
    rules = state["rules"]
    hhmm = now_et.hour * 60 + now_et.minute
    last_day = today >= PILOT_END
    if not rules.get("trading_enabled", True):
        note(state, today, "Trading paused by instruction from the investment head; no new entries.")
        return
    if hhmm < 9 * 60 + 35 or hhmm > (14 * 60 + 30 if last_day else 15 * 60 + 15):
        return
    open_trades = [t for t in trades if t["status"] in ("open", "pending")]
    today_entries = [t for t in trades if t.get("entry_date") == today and t["status"] != "cancelled"]
    slots = min(int(rules["max_new_trades_per_day"]) - len(today_entries),
                int(rules["max_open_positions"]) - len(open_trades))
    if slots <= 0:
        return

    last = state.get("last_news_check")
    since = datetime.fromisoformat(last) if last else now_utc - timedelta(hours=18)
    since = max(since - timedelta(minutes=5), now_utc - timedelta(hours=18))
    items, errors = news.gather(since)
    for e in errors:
        log(f"news source error: {e}")
    seen = set(state["seen_news"])
    items = [i for i in items if i["id"] not in seen]
    state["last_news_check"] = now_utc.isoformat()
    state["seen_news"] = (state["seen_news"] + [i["id"] for i in items])[-4000:]
    if not items:
        log("no fresh news")
        return

    held = {t["symbol"] for t in open_trades}
    banned = set(rules.get("banned_symbols", []))
    allowed = set(rules.get("allowed_symbols_only") or [])
    try:
        assets = alpaca.us_assets()
    except Exception as ex:  # noqa: BLE001
        log(f"asset list error: {ex}")
        return
    cand = []
    for i in items:
        if i["source"] == "sec_edgar_8k" and not any(x in i["summary"] for x in SEC_USEFUL_ITEMS):
            continue
        syms = [s for s in i["symbols"] if s not in held and s not in banned and (not allowed or s in allowed)
                and news.matches_company(s, i, assets)]
        if syms:
            i["symbols"] = syms
            cand.append(i)
    if not cand:
        log(f"{len(items)} fresh items, none tradable after filters")
        return
    cand.sort(key=lambda x: x["published"] or "", reverse=True)
    cand = cand[:45]
    snaps = alpaca.snapshots({s for c in cand for s in c["symbols"]})
    shortlist = []
    for c in cand:
        sym_info = {}
        for s in c["symbols"]:
            sn = snaps.get(s)
            if not sn or not sn.get("latestTrade"):
                continue
            px = float(sn["latestTrade"]["p"])
            prev = float((sn.get("prevDailyBar") or {}).get("c") or 0)
            if px < float(rules["min_price"]):
                continue
            sym_info[s] = {"us_listed_name": assets.get(s, {}).get("name"), "price": px,
                           "change_today_pct": round((px / prev - 1) * 100, 2) if prev else None,
                           "iex_volume_today": (sn.get("dailyBar") or {}).get("v")}
        if not sym_info:
            continue
        shortlist.append({**c, "market": sym_info})
    shortlist = shortlist[:30]
    for c in shortlist:
        if c["source"] == "sec_edgar_8k":
            news.enrich_sec(c)
    if not shortlist:
        log("no candidates with usable prices")
        return

    acct = alpaca.account()
    equity, cash = float(acct["equity"]), float(acct["cash"])
    trust = {k: v["trust"] for k, v in state["sources"].items()}
    recent = [{"symbol": t["symbol"], "source": t["source"], "reason": t["reason"][:200],
               "return_pct": t.get("return_pct"), "lesson": t.get("lesson")}
              for t in trades if t["status"] == "closed"][-12:]
    ctx = {
        "rules": {k: v for k, v in rules.items() if k != "report_cc"},
        "trust": trust,
        "portfolio": {"equity": equity, "cash": cash, "open_positions": sorted(held),
                      "new_trades_allowed_this_run": slots,
                      "last_pilot_day_today": last_day},
        "recent": recent,
        "now": now_utc.isoformat(),
        "days_left": days_left_in_pilot(today),
        "completed": len([t for t in trades if t["status"] == "closed"]),
    }
    view = [{"news_id": c["id"], "source": c["source"], "symbols": c["symbols"], "headline": c["headline"],
             "summary": c["summary"], "published": c["published"], "market": c["market"]} for c in shortlist]
    try:
        decision = brain.decide(view, ctx)
    except Exception as ex:  # noqa: BLE001
        log(f"decision error: {ex}")
        return
    note(state, today, decision.market_note)
    by_id = {c["id"]: c for c in shortlist}
    buys = []
    for idea in decision.ideas:
        c = by_id.get(idea.news_id)
        if idea.action != "buy" or not c or idea.symbol not in c["market"]:
            continue
        tr_src = trust.get(c["source"], 0.5)
        score = round(max(0.0, min(1.0, idea.conviction)) * tr_src, 4)
        if score < float(rules["min_score"]):
            log(f"skip {idea.symbol}: score {score} below {rules['min_score']}")
            continue
        buys.append((score, idea, c))
    buys.sort(key=lambda x: -x[0])

    reserve = float(rules["min_cash_pct"]) / 100 * equity
    spendable = cash - reserve
    used_syms = set()
    for score, idea, c in buys[:slots]:
        if idea.symbol in used_syms:
            continue
        price = c["market"][idea.symbol]["price"]
        pct = min(float(rules["max_position_pct"]) * 0.9, max(3.0, 2.0 + 12.0 * score))
        notional = min(pct / 100 * equity, spendable)
        qty = int(notional // (price * 1.01))
        if qty < 1:
            log(f"skip {idea.symbol}: not enough free cash (reserve kept {rules['min_cash_pct']}%)")
            continue
        a = alpaca.asset(idea.symbol)
        if not a or not a.get("tradable") or a.get("exchange") == "OTC":
            log(f"skip {idea.symbol}: not tradable on Alpaca")
            continue
        horizon = max(0, min(int(idea.horizon_days), int(rules["max_hold_trading_days"]) - 1))
        if horizon == 0 and hhmm > 14 * 60 + 30:
            horizon = 1
        exit_day = min(day_offset(today, horizon), PILOT_END)
        tid = uuid.uuid4().hex[:8]
        try:
            o = alpaca.submit_order(idea.symbol, qty, "buy", client_order_id=f"al-{tid}-buy")
        except Exception as ex:  # noqa: BLE001
            log(f"buy failed {idea.symbol}: {ex}")
            continue
        spendable -= qty * price
        used_syms.add(idea.symbol)
        trades.append({
            "id": tid, "symbol": idea.symbol, "side": "long", "status": "pending",
            "qty": qty, "est_price": price, "entry_price": price, "entry_order_id": o["id"],
            "entry_date": today, "decided_at": now_utc.isoformat(), "planned_exit_date": exit_day,
            "horizon_days": horizon, "source": c["source"], "source_trust": trust.get(c["source"]),
            "conviction": idea.conviction, "score": score, "size_pct": round(qty * price / equity * 100, 2),
            "expected_move_pct": idea.expected_move_pct, "reason": idea.reason, "risks": idea.risks,
            "news": {"headline": c["headline"], "url": c["url"], "doc_url": c.get("doc_url"),
                     "published": c["published"], "source": c["source"], "id": c["id"]},
            "model": MODEL,
        })
        log(f"BUY {idea.symbol} x{qty} ~{price} score {score} exit {exit_day}: {c['headline'][:80]}")


def note(state, today, text):
    if text:
        state["day_notes"].setdefault(today, []).append(
            {"t": datetime.now(timezone.utc).isoformat(), "note": text})
        state["day_notes"][today] = state["day_notes"][today][-30:]


# ------------------------------------------------------------------ status / report
def status_summary(state, trades):
    closed = [t for t in trades if t["status"] == "closed"]
    try:
        acct = alpaca.account()
        eq = float(acct["equity"])
    except Exception:  # noqa: BLE001
        eq = None
    return {
        "equity": eq, "start_capital": STARTING_CAPITAL,
        "open_positions": [t["symbol"] for t in trades if t["status"] == "open"],
        "completed_trades": len(closed),
        "realized_pnl": round(sum(t["pnl_usd"] for t in closed), 2),
    }


def maybe_send_report(state, trades, now_utc, today_et):
    now_ist = now_utc.astimezone(IST)
    key = now_ist.strftime("%Y-%m-%d")
    final = today_et > PILOT_END or (today_et == PILOT_END and now_utc.astimezone(ET).hour >= 17)
    if final:
        key = "final"
    elif today_et not in trading_days() or not (now_ist.hour * 60 + now_ist.minute >= 18 * 60 + 15):
        return  # daily report goes out in the evening IST, before the US open
    if state["reports_sent"].get(key):
        return
    subject, text, html = build_report(state, trades, now_utc, final=final)
    to = [REPORT_TO] + state["rules"].get("report_cc", [])
    if not mailer.send(to, subject, text, html):
        log("report not sent: email not configured")
        return
    state["reports_sent"][key] = now_utc.isoformat()
    state["last_report_at"] = now_utc.isoformat()
    log(f"report sent: {subject}")


def snapshot_portfolio(trades):
    try:
        acct = alpaca.account()
        pos = alpaca.positions()
        store.save("snapshot", {
            "t": datetime.now(timezone.utc).isoformat(),
            "equity": float(acct["equity"]), "cash": float(acct["cash"]),
            "last_equity": float(acct.get("last_equity") or 0),
            "market_open": bool(alpaca.clock().get("is_open")),
            "positions": [{k: p[k] for k in ("symbol", "qty", "avg_entry_price", "current_price",
                                             "market_value", "unrealized_pl", "unrealized_plpc")}
                          for p in pos],
        })
        hist = store.load("equity_history", [])
        hist.append({"t": datetime.now(timezone.utc).isoformat(), "equity": float(acct["equity"]),
                     "cash": float(acct["cash"])})
        store.save("equity_history", hist[-3000:])
    except Exception as ex:  # noqa: BLE001
        log(f"snapshot error: {ex}")


# ------------------------------------------------------------------ main
def tick():
    now_utc = datetime.now(timezone.utc)
    now_et = now_utc.astimezone(ET)
    today = now_et.strftime("%Y-%m-%d")
    state = store.load_state()
    trades = store.load("trades", [])
    log(f"tick {now_utc.isoformat()} (ET {now_et.strftime('%a %H:%M')})")
    try:
        process_inbox(state, trades)
        reconcile(state, trades)
        clk = alpaca.clock()
        if clk["is_open"] and PILOT_START <= today:
            manage_exits(state, trades, now_et, today)
            if today <= PILOT_END:
                find_entries(state, trades, now_utc, now_et, today)
        else:
            log(f"market closed (next open {clk.get('next_open')})")
        snapshot_portfolio(trades)
        maybe_send_report(state, trades, now_utc, today)
    except Exception:  # noqa: BLE001
        log("tick error: " + traceback.format_exc()[-1500:])
    finally:
        state["last_tick"] = now_utc.isoformat()
        state["tick_log"] = (state["tick_log"] + [{"t": now_utc.isoformat(), "log": LOG[-40:]}])[-150:]
        store.save("state", state)
        store.save("trades", trades)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "tick"
    if cmd == "tick":
        tick()
    elif cmd == "report":
        st, trs = store.load_state(), store.load("trades", [])
        s, txt, _ = build_report(st, trs, datetime.now(timezone.utc))
        print(s)
        print(txt)
    elif cmd == "check":
        print("account:", {k: alpaca.account()[k] for k in ("status", "cash", "equity", "buying_power")})
        print("clock:", alpaca.clock())
        print("news items (2h):", len(news.gather(datetime.now(timezone.utc) - timedelta(hours=2))[0]))
