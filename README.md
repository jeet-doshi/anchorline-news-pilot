# Anchorline Capital: autonomous news-driven trading pilot

This system trades the $100,000 **Alpaca paper** account on its own during the test window (14–18 Dec 2026). Every position comes from a specific news event and is closed within 3 trading days. Each trade has a written reason and the link to the news it came from.

## How it runs (no human needed)

```
GitHub Actions cron (every 10 min in US hours, every 2 h otherwise)
   └─ python -m agent.main tick
        1. Inbox (Gmail IMAP): emails from the investment head are read by Claude, turned into rule
           changes and applied immediately; a confirmation reply is sent. Other senders are logged and ignored.
        2. Reconcile: fills from Alpaca; closed trades update the source's trust score (learning).
        3. Exits: stop-loss, take-profit, cap trims, holding deadline (market-on-close order parked on exit day).
        4. Entries: fresh news (Alpaca/Benzinga feed + SEC EDGAR 8-K filings with exhibit text)
           -> filters (price, banned list, already held) -> Claude picks trades with a written reason
           -> score = conviction x source trust -> size (<= 90% of the per-stock cap) -> cash check -> market order.
        5. Daily email report to squad_1@pg27.mesaschool.co, sent once per day from 18:30 IST, before the US open.
   └─ journal (data/*.json) committed back to the repo
Vercel: index.html + /api/data (live Alpaca account + journal) -> 3 dashboard views
```

## Risk rules (default; Karthik can change them by email)
| Rule | Default |
|---|---|
| Max per stock | 10% (new positions sized at no more than 9%; anything that grows above the cap is trimmed) |
| Holding limit | 3 trading days; positions are force-closed on the last pilot day |
| Cash | at least 10% kept in cash, no margin, long only |
| Stop / target | -4% / +6% |
| New trades per day | 10 |
| Minimum score to trade | 0.33 (conviction × trust) |

## Source trust learning
Each source starts from a prior trust (SEC 8-K 0.62, Benzinga 0.58) worth 6 pseudo-trades. After each closed trade, trust = (prior wins + wins) / (prior trades + trades). A source that keeps leading the system wrong gets smaller trades, and eventually none.

## Dashboard views
* **Investment head (Karthik):** every trade with its reason, news link, source trust, order ID and outcome; positions; rules; cost per day; emails received; model notes; agent log.
* **Client family:** a selector for the 14 families, showing each family's share, gain, holdings and trades in plain words.
* **Owner (Mr Anand):** value, return, best and worst trade, progress chart.

## Setup
Secrets (GitHub Actions + `.env` locally): `ALPACA_KEY_ID`, `ALPACA_SECRET_KEY`, `BOT_EMAIL`, `BOT_EMAIL_APP_PASSWORD`, `ANTHROPIC_API_KEY`.
Vercel env: `ALPACA_KEY_ID`, `ALPACA_SECRET_KEY`, `GITHUB_REPO` (owner/name).

Paper trading only. The code hard-codes the paper endpoint. This is a learning exercise and nothing here is investment advice.
