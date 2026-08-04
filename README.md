# Runner Radar 🛰️

An installable **PWA** that detects **early meme-coin runners on BNB Chain**, powered by the
**AVE.ai** on-chain data API. Built with **FastAPI** (Python) on the backend and a
zero-build vanilla PWA frontend. Designed to deploy on **Vercel** in one push.

- Live scoring of trending BSC tokens into a 0–100 **Runner Score**
- **Fresh Signals** — a self-refreshing feed of *newly-created* coins whose on-chain
  fingerprint resembles your **reference coins**, each one tap-to-scan
- Per-window momentum (5m / 1h / 4h / 24h), volume surge, buy/sell pressure, token age
- Honeypot / mint / LP-lock **safety filtering** baked into the score
- **Tap-to-copy** contract address (or the copy icon beside it) on every card
- Paste any CA to get a deep **risk report** + score
- Fully responsive, offline app-shell, installable to home screen — a "phosphor
  scanner console" UI on the AVE palette
- **Demo mode** so it runs before you even add a key

---

## 1. Quick deploy to Vercel

1. Push this folder to a Git repo (GitHub/GitLab/Bitbucket).
2. In Vercel: **New Project → import the repo**. No build settings needed —
   `vercel.json` and the `api/` + `public/` layout are auto-detected.
3. Add one **Environment Variable**:

   | Key           | Value                         |
   |---------------|-------------------------------|
   | `AVE_API_KEY` | your AVE.ai key               |

   Get a free key at <https://cloud.ave.ai/register>.

   Optional: set `REFERENCE_CAS` to a comma-separated list of contract addresses
   to change which coins the **Fresh Signals** feed matches against (defaults to
   the three you provided).
4. **Deploy.** Done.

> No key yet? It still deploys and runs in **demo mode** with synthetic tokens
> (a yellow "demo data" status shows in the header). Add the key and redeploy to go live.

Or from the CLI:

```bash
npm i -g vercel
vercel            # first deploy (preview)
vercel env add AVE_API_KEY     # paste your key
vercel --prod     # production
```

---

## 2. Run locally

```bash
pip install -r requirements.txt uvicorn
AVE_API_KEY=your_key python dev.py      # live data
# or just:  python dev.py               # demo data
```

Open <http://127.0.0.1:8000>. `dev.py` mirrors Vercel's routing (static `public/`
+ `/api/*` → the FastAPI app), so what you see locally is what deploys.

---

## 3. How the Runner Score works

The backend pulls the AVE.ai **trending** feed for BSC and scores each token out of 100.
Five weighted components, then a safety multiplier:

| Component        | Max | What it rewards |
|------------------|-----|-----------------|
| **Momentum**     | 35  | Positive short-term price change, 5m/1h weighted heaviest (catching the move early) |
| **Volume surge** | 25  | This hour's volume vs the token's own 24h baseline, plus an absolute-flow floor |
| **Buy pressure** | 20  | Net buyers over the last hour (falls back to 24h) |
| **Freshness**    | 10  | Younger tokens score higher — "early" |
| **Liquidity**    | 10  | Enough real liquidity to be tradeable, not dust |

**Safety multiplier** then penalises risk: honeypots are crushed (×0.05), and
`ave_risk_level`, mintable contracts, and unlocked LP each apply a discount. Flags
(honeypot, mintable, lp unlocked, owner not renounced) surface on the card.

Tiers: **🔥 Hot** ≥75 · **Heating** 55–74 · **Watch** 35–54 · Cold below.

Tune the weights in `score_token()` in `api/index.py`.

---

## 3b. Fresh Signals — matching new launches to your reference coins

The **Fresh Signals** panel is a live feed of freshly-created tokens that *look
like* your reference coins. It works in three steps:

1. **Fingerprint the references.** Each reference CA is reduced to a structural
   profile — liquidity, market cap, holder count, buy/sell tax, LP-lock, and
   buy pressure — and averaged into a centroid with a spread per dimension.
2. **Score each fresh launch.** Every new candidate gets a **match %**: for each
   shared dimension it earns `exp(-z²/2)`, where `z` is its distance from the
   reference mean measured in reference spreads. A **safety gate** then suppresses
   risky look-alikes — the reference coins are clean, so a honeypot can never be a
   good match no matter how well its numbers line up.
3. **Surface the newest first.** Matches above the threshold stream into the feed
   newest-first; brand-new arrivals get a `NEW` flag. The list **auto-refreshes
   every 20s** and each card is **tap-to-scan** (runs it through the full risk
   scanner) and **tap-to-copy**.

The bar is set to *balanced* (`min_match=55`). Raise it for near-identical
look-alikes, lower it to cast a wider net. In demo mode a synthetic launch stream
feeds the panel; in live mode the candidate pool is AVE's youngest trending names
(widen `fetch_candidates()` once you confirm a newest-pairs endpoint for your key).

---

## 4. API endpoints

| Method | Path                     | Purpose |
|--------|--------------------------|---------|
| GET    | `/api/health`            | Status + whether a key is configured |
| GET    | `/api/runners`           | Scored, ranked runners. Params: `chain`, `min_score`, `max_age_hours`, `min_tvl`, `limit`, `sort` (`score`\|`momentum`\|`volume`\|`new`) |
| GET    | `/api/similar`           | Fresh launches matching the reference fingerprint, newest first. Params: `chain`, `min_match`, `max_age_hours`, `limit` |
| GET    | `/api/token/{address}`   | Deep lookup: token detail + AVE contract risk report + score. Param: `chain` (default `bsc`) |

The AVE key stays **server-side** — the browser only ever talks to your own `/api`.

---

## 5. Project layout

```
runner-radar/
├── api/
│   └── index.py            FastAPI app — AVE proxy + scoring (Vercel serverless entry)
├── public/                 static PWA (served at /)
│   ├── index.html
│   ├── styles.css
│   ├── app.js
│   ├── manifest.webmanifest
│   ├── sw.js               offline app-shell service worker
│   ├── favicon.svg
│   ├── icon-192.png
│   └── icon-512.png
├── dev.py                  local dev server (mirrors Vercel routing)
├── requirements.txt
├── vercel.json             routing + cache headers
└── .env.example
```

---

*Data from AVE.ai. Not financial advice — always DYOR.*
