"""Daily email report for the investment head."""
import html as H
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import alpaca, store
from .config import STARTING_CAPITAL, DASHBOARD_URL

IST = ZoneInfo("Asia/Kolkata")


def _m(x):
    return f"${x:,.2f}"


def build_report(state, trades, now_utc, final=False):
    since = state.get("last_report_at") or "2000-01-01"
    try:
        acct = alpaca.account()
        equity, cash = float(acct["equity"]), float(acct["cash"])
        last_eq = float(acct.get("last_equity") or equity)
    except Exception:  # noqa: BLE001
        snap = store.load("snapshot", {})
        equity, cash = snap.get("equity", STARTING_CAPITAL), snap.get("cash", STARTING_CAPITAL)
        last_eq = snap.get("last_equity", equity)
    try:
        live = {p["symbol"]: p for p in alpaca.positions()}
    except Exception:  # noqa: BLE001
        live = {}

    bought = [t for t in trades if t.get("decided_at", "") > since and t["status"] != "cancelled"]
    sold = [t for t in trades if t["status"] == "closed" and (t.get("exit_time") or "") > since]
    still_open = [t for t in trades if t["status"] in ("open", "pending")]
    closed = [t for t in trades if t["status"] == "closed"]
    realized = sum(t["pnl_usd"] for t in closed)
    wins = len([t for t in closed if t["pnl_usd"] > 0])
    costs = store.load("costs", {})
    total_cost = sum(c["llm_usd"] for c in costs.values())
    day_ist = now_utc.astimezone(IST).strftime("%a %d %b %Y")
    title = ("FINAL pilot report" if final else "Daily report before US open") + f" - {day_ist}"
    subject = f"Anchorline pilot: {title}"

    L = []
    L.append(f"Anchorline Capital - autonomous news-driven pilot (paper account)\n{title}\n")
    L.append("PORTFOLIO")
    L.append(f"  Value {_m(equity)} | vs start {_m(equity - STARTING_CAPITAL)} "
             f"({(equity / STARTING_CAPITAL - 1) * 100:+.2f}%) | last session {(equity / last_eq - 1) * 100:+.2f}%")
    L.append(f"  Cash {_m(cash)} ({cash / equity * 100:.1f}% of portfolio) | open positions {len(still_open)}")
    L.append(f"  Completed trades {len(closed)} (target 20) | win rate "
             f"{(wins / len(closed) * 100 if closed else 0):.0f}% | realised P&L {_m(realized)}\n")

    L.append("BOUGHT SINCE LAST REPORT")
    if bought:
        for t in bought:
            L.append(f"  - {t['symbol']}: {t['qty']:g} sh @ ~{_m(t['entry_price'])} ({t.get('size_pct')}% of portfolio), "
                     f"source {t['source']} (trust {t.get('source_trust')}), planned exit {t['planned_exit_date']}")
            L.append(f"    Why: {t['reason']}")
            L.append(f"    News: {t['news']['headline'][:140]}\n    Link: {t['news']['url']}")
    else:
        L.append("  None.")
    L.append("")
    L.append("SOLD SINCE LAST REPORT")
    if sold:
        for t in sold:
            L.append(f"  - {t['symbol']}: {_m(t['entry_price'])} -> {_m(t['exit_price'])} = {_m(t['pnl_usd'])} "
                     f"({t['return_pct']:+.2f}%), {t.get('exit_reason')}")
            L.append(f"    Lesson: {t.get('lesson')}")
    else:
        L.append("  None.")
    L.append("")
    L.append("STILL HOLDING")
    if still_open:
        for t in still_open:
            p = live.get(t["symbol"])
            up = f"{float(p['unrealized_plpc']) * 100:+.2f}% ({_m(float(p['unrealized_pl']))})" if p else "awaiting fill"
            L.append(f"  - {t['symbol']}: {t['qty']:g} sh, {up}, must exit by {t.get('deadline') or t['planned_exit_date']}")
    else:
        L.append("  Nothing - fully in cash.")
    L.append("")
    if not bought and not sold:
        notes = [n["note"] for day in sorted(state.get("day_notes", {}))[-2:] for n in state["day_notes"][day]][-3:]
        L.append("WHY NOTHING WAS DONE")
        L.append("  " + (" ".join(notes) if notes else
                         "No trading session has run since the last report (market closed), "
                         "or no news met the bar for a trade."))
        L.append("")
    changes = [c for c in state.get("rule_changes", []) if c["received"] > since]
    L.append("INSTRUCTIONS RECEIVED")
    if changes:
        for c in changes:
            L.append(f"  - {c['subject']}: {c['summary']} -> applied: {'; '.join(c['applied']) or 'nothing to change'}")
    else:
        L.append("  No rule changes since the last report.")
    ignored = [e for e in state.get("inbox_log", []) if e["received"] > since and e.get("action", "").startswith("ignored")]
    for e in ignored:
        L.append(f"  - Ignored email from {e['from']} ('{e['subject']}'): not from the investment head.")
    L.append("")
    L.append("SOURCE TRUST (learned from closed trades)")
    for k, s in state["sources"].items():
        L.append(f"  - {k}: trust {s['trust']:.2f} ({s['wins']}W/{s['losses']}L, P&L {_m(s['pnl_usd'])})")
    L.append("")
    r = state["rules"]
    L.append(f"RULES IN FORCE: max {r['max_position_pct']}% per stock, exit within {r['max_hold_trading_days']} "
             f"trading days, keep >= {r['min_cash_pct']}% cash, stop {r['stop_loss_pct']}%, target {r['take_profit_pct']}%"
             + (", TRADING PAUSED" if not r.get("trading_enabled", True) else ""))
    for ins in r.get("extra_instructions", []):
        L.append(f"  + {ins['text']}")
    L.append("")
    L.append(f"RUNNING COST: AI ${total_cost:.2f} to date; hosting, data and broker $0 (free tiers).")
    if DASHBOARD_URL:
        L.append(f"Dashboard: {DASHBOARD_URL}")
    L.append("\nThis is a paper-trading learning exercise. Nothing here is investment advice.")
    text = "\n".join(L)
    html = ("<div style='font-family:Menlo,Consolas,monospace;font-size:13px;white-space:pre-wrap'>"
            + H.escape(text) + "</div>")
    return subject, text, html
