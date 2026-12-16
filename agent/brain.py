"""Claude calls: pick trades from news, read Karthik's emails. Every call's cost is logged."""
import json
from datetime import datetime, timezone
from typing import List, Literal, Optional

import anthropic
from pydantic import BaseModel, Field

from . import store
from .config import ANTHROPIC_API_KEY, MODEL, PRICES

client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY or None, max_retries=3)


def _log_cost(kind, usage):
    pin, pout = PRICES.get(MODEL, (4.0, 20.0))
    inp = (usage.input_tokens or 0) + (getattr(usage, "cache_read_input_tokens", 0) or 0) \
        + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
    out = usage.output_tokens or 0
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
    store.save("costs", costs)
    return usd


def _call(kind, system, user, schema, effort="medium", max_tokens=16000):
    resp = client.messages.parse(
        model=MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_format=schema,
        output_config={"effort": effort},
    )
    _log_cost(kind, resp.usage)
    if resp.stop_reason == "refusal" or resp.parsed_output is None:
        raise RuntimeError(f"model gave no usable output (stop_reason={resp.stop_reason})")
    return resp.parsed_output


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
- A trade without a good reason is worse than no trade. Most items should be "skip". It is fine to buy nothing.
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
