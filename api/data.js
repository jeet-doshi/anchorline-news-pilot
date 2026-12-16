// Vercel serverless function: live Alpaca paper-account data + the agent's journal from GitHub.
const PAPER = "https://paper-api.alpaca.markets/v2";

async function alpaca(path) {
  const r = await fetch(PAPER + path, {
    headers: {
      "APCA-API-KEY-ID": process.env.ALPACA_KEY_ID || "",
      "APCA-API-SECRET-KEY": process.env.ALPACA_SECRET_KEY || "",
    },
  });
  if (!r.ok) throw new Error(`alpaca ${path} ${r.status}`);
  return r.json();
}

async function repoFile(name, fallback) {
  const repo = process.env.GITHUB_REPO || "";
  const branch = process.env.GITHUB_BRANCH || "main";
  try {
    const r = await fetch(`https://raw.githubusercontent.com/${repo}/${branch}/data/${name}.json?t=${Date.now()}`,
      { cache: "no-store" });
    if (!r.ok) return fallback;
    return await r.json();
  } catch (e) {
    return fallback;
  }
}

export default async function handler(req, res) {
  const out = { generated_at: new Date().toISOString(), errors: [] };
  const safe = async (key, fn) => {
    try { out[key] = await fn(); } catch (e) { out.errors.push(String(e.message || e)); out[key] = null; }
  };
  await Promise.all([
    safe("account", async () => {
      const a = await alpaca("/account");
      return { equity: +a.equity, cash: +a.cash, last_equity: +a.last_equity, buying_power: +a.buying_power, status: a.status };
    }),
    safe("positions", () => alpaca("/positions")),
    safe("history", () => alpaca("/account/portfolio/history?start=2026-12-14T14:30:00Z&timeframe=15Min&extended_hours=false")),
    safe("orders", () => alpaca("/orders?status=all&limit=200&after=2026-12-13T00:00:00Z&direction=desc")),
    safe("clock", () => alpaca("/clock")),
    safe("trades", () => repoFile("trades", [])),
    safe("state", () => repoFile("state", {})),
    safe("costs", () => repoFile("costs", {})),
    safe("families", () => repoFile("families", { families: [] })),
    safe("equity_history", () => repoFile("equity_history", [])),
  ]);
  // No Alpaca keys on Vercel (or Alpaca unreachable): use the snapshot the agent writes every run.
  if (!out.account || !out.positions) {
    const snap = await repoFile("snapshot", null);
    if (snap) {
      out.account = out.account || { equity: snap.equity, cash: snap.cash, last_equity: snap.last_equity || snap.equity };
      out.positions = out.positions || snap.positions || [];
      out.clock = out.clock || { is_open: !!snap.market_open };
      out.snapshot_time = snap.t;
      out.errors = [];
    }
  }
  if (out.state) {
    delete out.state.seen_news;
    delete out.state.seen_emails;
  }
  res.setHeader("Cache-Control", "s-maxage=30, stale-while-revalidate=60");
  res.status(200).json(out);
}
