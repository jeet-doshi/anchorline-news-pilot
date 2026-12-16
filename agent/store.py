"""JSON state kept in data/ and committed back to the repo after each run."""
import json
from copy import deepcopy

from .config import DATA, DEFAULT_RULES, SOURCE_PRIORS, PRIOR_STRENGTH


def _path(name):
    return DATA / f"{name}.json"


def load(name, default):
    p = _path(name)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return deepcopy(default)


def save(name, obj):
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = _path(name).with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str), encoding="utf-8")
    tmp.replace(_path(name))


def default_state():
    return {
        "rules": deepcopy(DEFAULT_RULES),
        "rule_changes": [],
        "sources": {
            k: {"prior": v, "wins": 0, "losses": 0, "trades": 0, "pnl_usd": 0.0,
                "avg_return_pct": 0.0, "trust": v}
            for k, v in SOURCE_PRIORS.items()
        },
        "seen_news": [],
        "seen_emails": [],
        "inbox_log": [],
        "reports_sent": {},
        "day_notes": {},
        "last_tick": None,
        "last_news_check": None,
        "tick_log": [],
    }


def load_state():
    st = load("state", default_state())
    base = default_state()
    for k, v in base.items():
        st.setdefault(k, v)
    for k, v in DEFAULT_RULES.items():
        st["rules"].setdefault(k, deepcopy(v))
    for k, v in base["sources"].items():
        st["sources"].setdefault(k, v)
    return st


def recompute_trust(src):
    a0 = src["prior"] * PRIOR_STRENGTH
    b0 = (1 - src["prior"]) * PRIOR_STRENGTH
    src["trust"] = round((a0 + src["wins"]) / (a0 + b0 + src["wins"] + src["losses"]), 4)
    return src["trust"]
