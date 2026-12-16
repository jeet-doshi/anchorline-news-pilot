"""Settings, paths and default pilot rules."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"


def _load_dotenv():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


_load_dotenv()

ALPACA_KEY_ID = os.environ.get("ALPACA_KEY_ID", "")
ALPACA_SECRET_KEY = os.environ.get("ALPACA_SECRET_KEY", "")
# Paper endpoint only. There is deliberately no switch to a live endpoint.
ALPACA_TRADING_URL = "https://paper-api.alpaca.markets/v2"
ALPACA_DATA_URL = "https://data.alpaca.markets"

BOT_EMAIL = os.environ.get("BOT_EMAIL", "")
BOT_EMAIL_APP_PASSWORD = os.environ.get("BOT_EMAIL_APP_PASSWORD", "").replace(" ", "")
OWNER_EMAIL = os.environ.get("OWNER_EMAIL", "squad_1@pg27.mesaschool.co").lower()
REPORT_TO = os.environ.get("REPORT_TO", OWNER_EMAIL)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
MODEL = os.environ.get("LLM_MODEL", "gemini-2.5-flash")
# USD per million tokens (input, output) for cost tracking on the dashboard.
PRICES = {
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.0),
    "gemini-3-flash": (0.50, 3.00),
    "gemini-3-pro": (2.00, 12.0),
}

DASHBOARD_URL = os.environ.get("DASHBOARD_URL") or "https://anchorline-news-pilot-zeta.vercel.app"

PILOT_START = "2026-12-14"
PILOT_END = "2026-12-18"
STARTING_CAPITAL = 100_000.0

DEFAULT_RULES = {
    "max_position_pct": 10.0,      # brief: no stock above 10% of portfolio
    "max_hold_trading_days": 3,    # brief: sold within three trading days
    "min_cash_pct": 10.0,          # never run out of cash: keep a reserve
    "stop_loss_pct": 4.0,
    "take_profit_pct": 6.0,
    "max_new_trades_per_day": 10,
    "max_open_positions": 10,
    "min_score": 0.33,             # conviction x source trust needed to trade
    "min_price": 5.0,
    "trading_enabled": True,
    "allow_short": False,
    "banned_symbols": [],
    "allowed_symbols_only": [],
    "extra_instructions": [],      # free-text rules from Karthik, given to the model every run
}

# Starting trust per source (0..1). Updated after each closed trade.
SOURCE_PRIORS = {
    "sec_edgar_8k": 0.62,
    "alpaca_benzinga": 0.58,
}
PRIOR_STRENGTH = 6.0  # pseudo-trades behind each prior
