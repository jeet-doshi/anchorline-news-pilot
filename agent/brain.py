"""Gemini calls: pick trades from news, read Karthik's emails. Every call's cost is logged."""
import json
import time
from datetime import datetime, timezone
from typing import List, Literal, Optional

import requests
from pydantic import BaseModel, Field, ValidationError

from . import store
from .config import GEMINI_API_KEY, MODEL, PRICES

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def _log_cost(kind, usage):
    pin, pout = PRICES.get(MODEL, (0.30, 2.50))
    inp = int(usage.get("promptTokenCount", 0) or 0)
    out = int(usage.get("candidatesTokenCount", 0) or 0) + int(usage.get("thoughtsTokenCount", 0) or 0)
    usd = inp / 1e6 * pin + out / 1e6 * pout
    costs = store.load("costs", {})
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    c = costs.setdefault(day, {"llm_usd": 0.0, "input_tokens": 0, "output_tokens": 0,
                               "calls": 0, "by_kind": {}, "infra_usd": 0.0})
    c["llm_usd"] = round(c["llm_usd"] + usd, 5)
    c["input_tokens"] += inp
    c["output_tokens"] += out
    c["calls"] += 1
    c["by_kind"][kind] = round(c["by_kind"].get(kind, 0.0) + usd, 5)
    c["model"] = MODEL
    store.save("costs", costs)
    return usd


def _call(kind, system, user, schema, effort=None, max_tokens=16000):
    schema_txt = json.dumps(schema.model_json_schema())
    body = {
        "systemInstruction": {"parts": [{"text": system + "\n\nReply with ONLY a JSON object that matches "
                                         "this JSON schema:\n" + schema_txt}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2,
                             "maxOutputTokens": max_tokens},
    }
    last = None
    for attempt in range(3):
        r = requests.post(GEMINI_URL.format(model=MODEL), json=body, timeout=120,
                          headers={"x-goog-api-key": GEMINI_API_KEY})
        if r.status_code in (429, 500, 503):
            last = f"{r.status_code} {r.text[:200]}"
            time.sleep(5 + attempt * 10)
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"Gemini {r.status_code}: {r.text[:300]}")
        data = r.json()
        _log_cost(kind, data.get("usageMetadata", {}))
        try:
            text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
            text = text.strip().removeprefix("```json").removesuffix("```").strip()
            return schema.model_validate_json(text)
        except (KeyError, IndexError, ValidationError, ValueError) as ex:
            last = f"bad output: {ex}"[:300]
    raise RuntimeError(f"Gemini call failed: {last}")


# ---------------------------------------------------------------- trade selection
class TradeIdea(BaseModel):
    news_id: str = Field(description="id of the news item this trade is based on")
    symbol: str
    action: Literal["buy", "skip"]
    conviction: float = Field(description="0 to 1: how likely the price rises over the horizon")
    horizon_days: int = Field(description="0 = sell before today's close, 1 = next day, 2 = two trading days later")
    expected_move_pct: float
    reason: str = Field(description="2-3 plain sentences a committee member can check: what the news says and why it should move the stock")
    risks: str


class Decision(BaseModel):
    ideas: List[TradeIdea]
    market_note: str = Field(description="One or two sentences: what today's news flow looked like and why you did or did not trade")


DECIDE_SYSTEM = """You are the trading analyst for Anchorline Capital's paper-trading pilot (US stocks, long only).
Your job: read fresh company news and SEC filings and decide which items justify a short-term trade.

How to judge:
- Trade only on a specific, concrete, company-level event: earnings beat/miss with guidance, FDA/regulatory decision,
  M&A (target side), large contract win, buyback/dividend initiation, major partnership, guidance raise, analyst
  initiation with large price-target change from a major bank. Ignore opinion pieces, generic market wraps,
  "stocks moving" lists, routine filings (director elections, bylaw changes, shelf registrations, routine
  officer changes), and anything where the ticker is only mentioned in passing.
- Consider whether the move has already happened: the snapshot shows today's % change. A stock already up >15%
  on the news is usually a skip unless the news is still being digested.
- Avoid illiquid names (low volume), penny stocks, SPACs and leveraged ETFs.
- Check us_listed_name: if the news is about a different company (e.g. a UK/European firm sharing the ticker),
  it is a "skip".
- A trade without a good reason is worse than no trade. It is fine to buy nothing in a run.
- Pace: the committee needs about 20 completed trades over the pilot. When a clear, specific catalyst is present
  (guidance raise, beat-and-raise, M&A target, big contract, FDA approval, major upgrade with large target change),
  take it with honest conviction rather than waiting for a perfect setup. Typically 0-3 buys per run.
- Only "buy" (we cannot short). Bad news = skip.
- conviction is your honest probability-like score; it is multiplied by the source's trust score to size the trade.
- Return one idea per news item you considered seriously (include skips for notable items, briefly).
- Obey every rule and instruction in the RULES block; instructions from the investment head override defaults.
"""


def decide(candidates, ctx):
    user = (
        "RULES (current, including any changes from the investment head):\n"
        + json.dumps(ctx["rules"], indent=1)
        + "\n\nSOURCE TRUST (learned from past trades, 0-1):\n" + json.dumps(ctx["trust"])
        + "\n\nPORTFOLIO:\n" + json.dumps(ctx["portfolio"], indent=1)
        + "\n\nRECENT CLOSED TRADES AND LESSONS:\n" + json.dumps(ctx["recent"], indent=1)
        + f"\n\nNow (UTC): {ctx['now']}. Trading days left in pilot incl. today: {ctx['days_left']}. "
        f"Completed trades so far: {ctx['completed']} (committee wants >=20, but never at the cost of quality).\n\n"
        "FRESH NEWS ITEMS (with live price snapshot):\n" + json.dumps(candidates, indent=1)
    )
    return _call("trade_decision", DECIDE_SYSTEM, user, Decision, effort="medium")


# ---------------------------------------------------------------- email handling
class RuleChanges(BaseModel):
    max_position_pct: Optional[float] = None
    max_hold_trading_days: Optional[int] = None
    min_cash_pct: Optional[float] = None
    stop_loss_pct: Optional[float] = None
    take_profit_pct: Optional[float] = None
    max_new_trades_per_day: Optional[int] = None
    max_open_positions: Optional[int] = None
    trading_enabled: Optional[bool] = None
    banned_symbols_add: List[str] = []
    banned_symbols_remove: List[str] = []
    allowed_symbols_only: Optional[List[str]] = None
    close_symbols_now: List[str] = []
    close_all_now: bool = False
    extra_recipients: List[str] = []
    new_instruction: Optional[str] = Field(
        default=None,
        description="Any rule that does not fit the fields above, rewritten as one clear standing instruction for the trading model (e.g. 'Do not trade technology stocks')")


class EmailRead(BaseModel):
    category: Literal["rule_change", "question", "other"]
    summary: str
    changes: RuleChanges
    reply: str = Field(description="Short, polite reply confirming exactly what will change and from when, or answering the question")


EMAIL_SYSTEM = """You read emails sent to Anchorline Capital's autonomous paper-trading system.
The sender has already been verified as the investment head (Karthik), who may change the pilot's conditions.
Extract any change to the pilot's conditions into the structured fields. Only fill fields the email actually
changes; leave the rest null/empty. Percentages are numbers (5% -> 5). If the change does not fit a field, put
it in new_instruction. If the email is a question, answer it in reply using the STATUS given. Be precise.
"""


def read_email(sender, subject, body, status):
    user = (f"CURRENT RULES:\n{json.dumps(status['rules'], indent=1)}\n\nSTATUS:\n"
            f"{json.dumps(status['summary'], indent=1)}\n\nEMAIL from {sender}\nSubject: {subject}\n\n{body[:6000]}")
    return _call("email_read", EMAIL_SYSTEM, user, EmailRead, effort="medium", max_tokens=8000)
