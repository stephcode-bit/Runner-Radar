"""
Runner Radar — BNB Chain early meme-coin runner detector.

FastAPI backend that proxies the AVE.ai v2 API (keeping the API key server-side)
and scores tokens for "early runner" momentum. Deployed as a Vercel Python
serverless function; the ASGI `app` object below is what Vercel serves.

Endpoints
    GET  /api/health            -> service + key status
    GET  /api/runners           -> scored, ranked runners on a chain
    GET  /api/token/{address}   -> deep lookup + risk report + score for one CA

Environment
    AVE_API_KEY   Your AVE.ai API key (get one at https://cloud.ave.ai/register)
    DEMO_MODE     "1" to serve synthetic data when no key is set (auto-on if key missing)
"""

import os
import time
import math
import random
import hashlib
import asyncio
from typing import Any, Optional

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

AVE_BASE = "https://prod.ave-api.com/v2"
AVE_API_KEY = os.environ.get("AVE_API_KEY", "").strip()
# Demo mode turns on automatically when no key is present, so the PWA is fully
# testable before the key is wired in. Force it with DEMO_MODE=1.
DEMO_MODE = os.environ.get("DEMO_MODE", "").strip() == "1" or not AVE_API_KEY

REQUEST_TIMEOUT = 12.0
TRENDING_PAGES = 2          # 2 x 50 = up to 100 tokens scanned per refresh
CACHE_TTL = 20              # seconds; smooths refreshes & respects rate limits


def _parse_cas(env_val: str, default: list[str]) -> list[str]:
    vals = [x.strip().lower() for x in (env_val or "").split(",") if x.strip()]
    return vals or default


# The "reference" coins whose structural fingerprint newly-created tokens are
# matched against. Override with a comma-separated REFERENCE_CAS env var.
REFERENCE_CAS = _parse_cas(
    os.environ.get("REFERENCE_CAS", ""),
    [
        "0xe9337dde3dd9e97f1f45a56412767ce5098e7777",
        "0x9dbef6496134c151b9f9855cc5a1ee77f0324444",
        "0xc16cdc50b544fcf60a164e65ebe467111e217777",
    ],
)

SIMILAR_INTERVAL = 60       # demo: a fresh look-alike launches every 60s
SIMILAR_STREAM_LEN = 45     # demo: keep the most recent N launches in the pool
NEW_CONTACT_WINDOW = 75     # seconds a match keeps its "new" highlight
REF_PROFILE_TTL = 600       # seconds to cache the reference fingerprint

# Addresses the server has already surfaced in the similar feed (for is_new).
_seen_similar: dict[str, float] = {}

app = FastAPI(title="Runner Radar API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

# --------------------------------------------------------------------------- #
# Tiny in-process TTL cache (best-effort; warm serverless instances only)
# --------------------------------------------------------------------------- #
_cache: dict[str, tuple[float, Any]] = {}


def cache_get(key: str):
    hit = _cache.get(key)
    if hit and (time.time() - hit[0]) < CACHE_TTL:
        return hit[1]
    return None


def cache_set(key: str, value: Any):
    _cache[key] = (time.time(), value)


# --------------------------------------------------------------------------- #
# Parsing helpers — AVE returns most numerics as strings, booleans as bool/"0"
# --------------------------------------------------------------------------- #
def _f(v: Any, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _truthy(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes")
    return False


# --------------------------------------------------------------------------- #
# Runner scoring engine
# --------------------------------------------------------------------------- #
def _clamp_pct(p: float, full: float) -> float:
    """Positive percent change mapped to 0..1, saturating at `full`%."""
    if p <= 0:
        return 0.0
    return min(p / full, 1.0)


def score_token(t: dict) -> dict:
    """
    Produce a 0-100 'Runner Score' plus a component breakdown and safety flags.

    Weighting (before safety multiplier):
        Momentum        35  short-term price acceleration (5m/1h weighted heaviest)
        Volume surge    25  recent hourly volume vs its own 24h baseline + abs floor
        Buy pressure    20  net buyers over the last hour (fallback 24h)
        Freshness       10  younger tokens score higher ("early")
        Liquidity       10  enough real liquidity to be tradeable, not dust
    A safety multiplier then penalises honeypots / risky contracts.
    """
    p5 = _f(t.get("token_price_change_5m"))
    p1h = _f(t.get("token_price_change_1h"))
    p4h = _f(t.get("token_price_change_4h"))
    p24 = _f(t.get("token_price_change_24h"))

    v1h = _f(t.get("token_tx_volume_usd_1h"))
    v24 = _f(t.get("token_tx_volume_usd_24h"))

    buy1h = _f(t.get("token_buy_tx_count_1h"))
    sell1h = _f(t.get("token_sell_tx_count_1h"))
    buy24 = _f(t.get("token_buy_tx_count_24h"))
    sell24 = _f(t.get("token_sell_tx_count_24h"))

    tvl = _f(t.get("tvl"))
    mcap = _f(t.get("market_cap")) or _f(t.get("fdv"))
    created = _f(t.get("created_at"))
    now = time.time()
    age_h: Optional[float] = ((now - created) / 3600.0) if created > 0 else None
    if age_h is not None and age_h < 0:
        age_h = 0.0

    # -- Momentum (0..35) -- recent windows weighted more than older ones
    momentum = min(
        _clamp_pct(p5, 8) * 10
        + _clamp_pct(p1h, 25) * 13
        + _clamp_pct(p4h, 60) * 7
        + _clamp_pct(p24, 150) * 5,
        35.0,
    )

    # -- Volume surge (0..25) --
    surge = 0.0
    if v24 > 0:
        # normal share of 24h volume that falls in one hour is 1/24;
        # ratio > 1 means this hour is busier than average. 4x -> full marks.
        surge_ratio = (v1h * 24.0) / v24
        surge = min(surge_ratio / 4.0, 1.0)
    vol_abs = min(v1h / 20000.0, 1.0)  # $20k+/hr of flow -> full absolute marks
    volume = (0.6 * surge + 0.4 * vol_abs) * 25.0

    # -- Buy pressure (0..20) --
    b, s = (buy1h, sell1h) if (buy1h + sell1h) > 0 else (buy24, sell24)
    if (b + s) > 0:
        ratio = b / (b + s)                       # 0.5 neutral
        buy_pressure = min(max((ratio - 0.5) / 0.35, 0.0), 1.0) * 20.0
    else:
        ratio = 0.5
        buy_pressure = 0.0

    # -- Freshness (0..10) --
    if age_h is None:
        freshness = 3.0
    elif age_h <= 24:
        freshness = 10.0
    elif age_h >= 24 * 30:
        freshness = 0.0
    else:
        freshness = 10.0 * (1 - (age_h - 24) / (24 * 30 - 24))
    freshness = max(0.0, min(freshness, 10.0))

    # -- Liquidity adequacy (0..10) --
    if tvl <= 0:
        liquidity = 0.0
    elif tvl < 3000:
        liquidity = 2.0 * (tvl / 3000.0)
    else:
        liquidity = min(2.0 + 8.0 * min((tvl - 3000) / 47000.0, 1.0), 10.0)

    raw = momentum + volume + buy_pressure + freshness + liquidity

    # -- Safety multiplier & flags --
    mult = 1.0
    flags: list[str] = []
    if _truthy(t.get("is_honeypot")):
        mult *= 0.05
        flags.append("honeypot")
    risk = int(_f(t.get("ave_risk_level")))
    if risk == 1:
        mult *= 0.90
    elif risk == 2:
        mult *= 0.70
        flags.append("risk")
    elif risk >= 3:
        mult *= 0.40
        flags.append("high risk")
    if _truthy(t.get("has_mint_method")):
        mult *= 0.90
        flags.append("mintable")
    if _truthy(t.get("is_lp_not_locked")):
        mult *= 0.92
        flags.append("lp unlocked")
    if _truthy(t.get("has_not_renounced")):
        flags.append("owner not renounced")

    score = round(max(0.0, min(raw * mult, 100.0)), 1)

    if score >= 75:
        tier = "hot"
    elif score >= 55:
        tier = "heating"
    elif score >= 35:
        tier = "watch"
    else:
        tier = "cold"

    return {
        "score": score,
        "tier": tier,
        "components": {
            "momentum": round(momentum, 1),
            "volume": round(volume, 1),
            "buy_pressure": round(buy_pressure, 1),
            "freshness": round(freshness, 1),
            "liquidity": round(liquidity, 1),
        },
        "buy_ratio": round(ratio, 3),
        "age_hours": round(age_h, 2) if age_h is not None else None,
        "flags": flags,
        "safety_multiplier": round(mult, 2),
        "price_changes": {"m5": p5, "h1": p1h, "h4": p4h, "h24": p24},
        "volume_1h": v1h,
        "volume_24h": v24,
        "tvl": tvl,
        "market_cap": mcap,
    }


def shape_token(t: dict) -> dict:
    """Merge raw AVE fields with the computed score into a stable client model."""
    sc = score_token(t)
    return {
        "address": t.get("token"),
        "chain": t.get("chain", "bsc"),
        "name": t.get("name") or "Unknown",
        "symbol": t.get("symbol") or "?",
        "logo": t.get("logo_url") or "",
        "price_usd": _f(t.get("current_price_usd")),
        "holders": int(_f(t.get("holders"))),
        "created_at": int(_f(t.get("created_at"))),
        "main_pair": t.get("main_pair"),
        **sc,
    }


# --------------------------------------------------------------------------- #
# AVE.ai client
# --------------------------------------------------------------------------- #
async def ave_get(client: httpx.AsyncClient, path: str, params: dict | None = None) -> dict:
    r = await client.get(
        f"{AVE_BASE}{path}",
        params=params,
        headers={"X-API-KEY": AVE_API_KEY, "Accept": "application/json"},
    )
    if r.status_code == 401 or r.status_code == 403:
        raise HTTPException(502, "AVE.ai rejected the API key (check AVE_API_KEY).")
    r.raise_for_status()
    data = r.json()
    if data.get("status") != 1:
        raise HTTPException(502, f"AVE.ai error: {data.get('msg', 'unknown')}")
    return data.get("data")


async def fetch_trending(chain: str) -> list[dict]:
    if DEMO_MODE:
        return _demo_trending(chain)

    cache_key = f"trending:{chain}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    tokens: list[dict] = []
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        for page in range(TRENDING_PAGES):
            data = await ave_get(
                client,
                "/tokens/trending",
                {"chain": chain, "current_page": page, "page_size": 50},
            )
            page_tokens = (data or {}).get("tokens", [])
            tokens.extend(page_tokens)
            if (data or {}).get("next_page") in (None, "", 0) and page > 0:
                break

    cache_set(cache_key, tokens)
    return tokens


async def fetch_token_detail(address: str, chain: str) -> dict:
    token_id = f"{address}-{chain}"
    if DEMO_MODE:
        return _demo_detail(address, chain)

    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        detail_task = ave_get(client, f"/tokens/{token_id}")
        risk_task = ave_get(client, f"/contracts/{token_id}")
        detail, risk = await asyncio.gather(
            detail_task, risk_task, return_exceptions=True
        )

    if isinstance(detail, Exception):
        raise HTTPException(404, "Token not found on AVE.ai for this chain.")
    token = (detail or {}).get("token", {})

    # Fold the richer contract risk report into the token dict so the scorer and
    # the client can surface honeypot / mint / lock intelligence.
    risk_report = {} if isinstance(risk, Exception) else (risk or {})
    for k in ("is_honeypot", "has_mint_method", "risk_score"):
        if k in risk_report:
            token[k] = risk_report[k]

    shaped = shape_token(token)
    shaped["risk"] = _shape_risk(risk_report)
    shaped["pairs"] = [
        {
            "pair": p.get("pair"),
            "amm": p.get("amm"),
            "tvl": _f(p.get("total_supply")) or _f(token.get("tvl")),
            "quote": p.get("token1_symbol"),
        }
        for p in (detail or {}).get("pairs", [])[:5]
    ]
    return shaped


def _shape_risk(r: dict) -> dict:
    if not r:
        return {}
    return {
        "risk_score": int(_f(r.get("risk_score"))),
        "is_honeypot": _truthy(r.get("is_honeypot")) if r.get("is_honeypot") not in (-1, "-1") else None,
        "buy_tax": _f(r.get("buy_tax")),
        "sell_tax": _f(r.get("sell_tax")),
        "has_mint_method": _truthy(r.get("has_mint_method")),
        "owner_renounced": r.get("owner") in ("0x0000000000000000000000000000000000000000", None, ""),
        "lp_lock_percent": round(_f(r.get("pair_lock_percent")) * 100, 2),
        "holders": int(_f(r.get("holders"))),
        "creator_percent": round(_f(r.get("creator_percent")) * 100, 4),
        "can_take_back_ownership": _truthy(r.get("can_take_back_ownership")),
        "cannot_sell_all": _truthy(r.get("cannot_sell_all")),
    }


# --------------------------------------------------------------------------- #
# Similarity engine — fingerprint the reference coins, match fresh launches
# --------------------------------------------------------------------------- #
# dim -> (weight, sigma_floor, is_log)  ; weights are renormalised over the
# dims that are actually present on both the candidate and the reference.
_SIM_DIMS = {
    "log_tvl":     (0.20, 0.35, True),
    "log_mcap":    (0.16, 0.35, True),
    "log_holders": (0.12, 0.30, True),
    "buy_ratio":   (0.14, 0.08, False),
    "buy_tax":     (0.12, 3.00, False),
    "sell_tax":    (0.12, 3.00, False),
    "lp_lock":     (0.14, 0.15, False),
}


def _structural(m: dict) -> dict:
    """Reduce a raw metrics blob to the structural fingerprint used for matching.
    Missing dimensions come back as None and are dropped from the comparison."""
    tvl = _f(m.get("tvl"))
    mcap = _f(m.get("market_cap")) or _f(m.get("fdv"))
    holders = _f(m.get("holders"))
    b = _f(m.get("token_buy_tx_count_1h")) or _f(m.get("token_buy_tx_count_24h"))
    s = _f(m.get("token_sell_tx_count_1h")) or _f(m.get("token_sell_tx_count_24h"))
    buy_ratio = (b / (b + s)) if (b + s) > 0 else None

    buy_tax = _f(m["buy_tax"]) if m.get("buy_tax") is not None else None
    sell_tax = _f(m["sell_tax"]) if m.get("sell_tax") is not None else None

    if m.get("lp_lock_percent") is not None:
        lp_lock = _f(m["lp_lock_percent"]) / 100.0
    elif "is_lp_not_locked" in m:
        lp_lock = 0.0 if _truthy(m.get("is_lp_not_locked")) else 1.0
    else:
        lp_lock = None

    if "has_not_renounced" in m:
        renounced = not _truthy(m.get("has_not_renounced"))
    else:
        renounced = m.get("owner_renounced")

    return {
        "log_tvl": math.log10(tvl + 1) if tvl > 0 else None,
        "log_mcap": math.log10(mcap + 1) if mcap > 0 else None,
        "log_holders": math.log10(holders + 1) if holders > 0 else None,
        "buy_ratio": buy_ratio,
        "buy_tax": buy_tax,
        "sell_tax": sell_tax,
        "lp_lock": lp_lock,
        "honeypot": _truthy(m.get("is_honeypot")),
        "mintable": _truthy(m.get("has_mint_method")),
        "renounced": renounced,
    }


def _aggregate_reference(profiles: list[dict]) -> dict:
    """Per-dimension mean + std across the reference structural profiles."""
    agg: dict = {"dims": {}, "renounced_ratio": 0.0, "n": len(profiles)}
    ren = [1.0 if p.get("renounced") else 0.0 for p in profiles if p.get("renounced") is not None]
    agg["renounced_ratio"] = (sum(ren) / len(ren)) if ren else 0.0
    for dim in _SIM_DIMS:
        vals = [p[dim] for p in profiles if p.get(dim) is not None]
        if not vals:
            continue
        mean = sum(vals) / len(vals)
        var = sum((v - mean) ** 2 for v in vals) / len(vals)
        agg["dims"][dim] = {"mean": mean, "std": math.sqrt(var)}
    return agg


def similarity(cand: dict, ref: dict) -> tuple[float, dict]:
    """Return (match_percent 0..100, {dim: per-dim similarity 0..100}).

    Each shared dimension contributes a Gaussian similarity exp(-z^2/2) where
    z is the candidate's distance from the reference mean in units of the
    reference spread (floored so a tight reference set doesn't over-punish).
    A safety gate then suppresses risky look-alikes — the reference coins are
    clean, so a honeypot can never be a good 'match' no matter its metrics.
    """
    parts: dict = {}
    wsum = ssum = 0.0
    for dim, (w, sfloor, _is_log) in _SIM_DIMS.items():
        rr = ref.get("dims", {}).get(dim)
        cv = cand.get(dim)
        if rr is None or cv is None:
            continue
        sigma = max(rr["std"], sfloor)
        z = (cv - rr["mean"]) / sigma
        sim = math.exp(-0.5 * z * z)
        parts[dim] = round(sim * 100, 1)
        wsum += w
        ssum += w * sim
    base = (ssum / wsum) if wsum > 0 else 0.0

    gate = 1.0
    if cand.get("honeypot"):
        gate *= 0.15
    if cand.get("mintable"):
        gate *= 0.92
    if ref.get("renounced_ratio", 0.0) >= 0.5 and cand.get("renounced") is False:
        gate *= 0.90

    match = round(max(0.0, min(base * gate * 100.0, 100.0)), 1)
    return match, parts


async def build_reference_profile(chain: str) -> dict:
    """Fingerprint the reference coins (cached). Demo mode uses a stable
    archetype; live mode pulls each reference CA's detail + contract from AVE."""
    key = f"refprofile:{chain}"
    hit = _cache.get(key)
    if hit and (time.time() - hit[0]) < REF_PROFILE_TTL:
        return hit[1]

    profiles: list[dict] = []
    refs: list[dict] = []

    if DEMO_MODE:
        for ca in REFERENCE_CAS:
            m = _demo_reference_metrics(ca)
            profiles.append(_structural(m))
            refs.append({"address": ca, "symbol": m["symbol"]})
    else:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            for ca in REFERENCE_CAS:
                tid = f"{ca}-{chain}"
                try:
                    detail = await ave_get(client, f"/tokens/{tid}")
                    risk = await ave_get(client, f"/contracts/{tid}")
                except Exception:  # noqa: BLE001 — skip a bad reference gracefully
                    continue
                tok = (detail or {}).get("token", {}) or {}
                r = risk or {}
                blob = dict(tok)
                blob["buy_tax"] = _f(r.get("buy_tax"))
                blob["sell_tax"] = _f(r.get("sell_tax"))
                blob["lp_lock_percent"] = round(_f(r.get("pair_lock_percent")) * 100, 2)
                blob["is_honeypot"] = _truthy(r.get("is_honeypot"))
                blob["has_mint_method"] = _truthy(r.get("has_mint_method"))
                blob["has_not_renounced"] = r.get("owner") not in (
                    "0x0000000000000000000000000000000000000000", None, "")
                profiles.append(_structural(blob))
                refs.append({"address": ca, "symbol": tok.get("symbol", "?")})

    agg = _aggregate_reference(profiles) if profiles else {"dims": {}, "renounced_ratio": 0.0, "n": 0}
    result = {"profile": agg, "refs": refs, "cas": REFERENCE_CAS}
    _cache[key] = (time.time(), result)
    return result


async def fetch_candidates(chain: str) -> list[dict]:
    """The pool of freshly-created tokens to match against the reference.
    Demo: a synthetic stream. Live: the youngest names from AVE trending
    (widen this once you confirm AVE's newest-pairs endpoint for your key)."""
    if DEMO_MODE:
        return _demo_fresh(chain)
    return await fetch_trending(chain)


def _flags_from_raw(t: dict) -> list[str]:
    f: list[str] = []
    if _truthy(t.get("is_honeypot")):
        f.append("honeypot")
    if _truthy(t.get("has_mint_method")):
        f.append("mintable")
    lp = t.get("lp_lock_percent")
    if _truthy(t.get("is_lp_not_locked")) or (lp is not None and _f(lp) < 50):
        f.append("lp unlocked")
    if _truthy(t.get("has_not_renounced")):
        f.append("owner not renounced")
    if (_f(t.get("buy_tax")) + _f(t.get("sell_tax"))) > 10:
        f.append("high tax")
    return f


# --------------------------------------------------------------------------- #
# Routes  (paths include the /api prefix so they match on Vercel behind rewrite)
# --------------------------------------------------------------------------- #
@app.get("/api/health")
async def health():
    return {
        "ok": True,
        "demo": DEMO_MODE,
        "has_key": bool(AVE_API_KEY),
        "chain": "bsc",
        "ts": int(time.time()),
    }


@app.get("/api/runners")
async def runners(
    chain: str = Query("bsc"),
    min_score: float = Query(30, ge=0, le=100),
    max_age_hours: Optional[float] = Query(None, ge=0),
    min_tvl: float = Query(0, ge=0),
    limit: int = Query(60, ge=1, le=200),
    sort: str = Query("score", pattern="^(score|momentum|volume|new)$"),
):
    try:
        raw = await fetch_trending(chain)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Failed to reach AVE.ai: {e}")

    items = [shape_token(t) for t in raw if t.get("token")]

    # de-dup by address, keep highest score
    seen: dict[str, dict] = {}
    for it in items:
        a = it["address"]
        if a not in seen or it["score"] > seen[a]["score"]:
            seen[a] = it
    items = list(seen.values())

    def keep(it: dict) -> bool:
        if it["score"] < min_score:
            return False
        if min_tvl and it["tvl"] < min_tvl:
            return False
        if max_age_hours is not None:
            ah = it.get("age_hours")
            if ah is None or ah > max_age_hours:
                return False
        return True

    items = [it for it in items if keep(it)]

    keys = {
        "score": lambda x: x["score"],
        "momentum": lambda x: x["components"]["momentum"],
        "volume": lambda x: x["volume_1h"],
        "new": lambda x: -(x["age_hours"] if x["age_hours"] is not None else 1e12),
    }
    items.sort(key=keys[sort], reverse=True)

    return JSONResponse(
        {
            "chain": chain,
            "demo": DEMO_MODE,
            "count": len(items[:limit]),
            "scanned": len(raw),
            "generated_at": int(time.time()),
            "runners": items[:limit],
        }
    )


@app.get("/api/token/{address}")
async def token(address: str, chain: str = Query("bsc")):
    address = address.strip()
    if not address:
        raise HTTPException(400, "Missing contract address.")
    try:
        return await fetch_token_detail(address, chain)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Lookup failed: {e}")


@app.get("/api/similar")
async def similar(
    chain: str = Query("bsc"),
    min_match: float = Query(55, ge=0, le=100),
    max_age_hours: float = Query(6, ge=0),
    limit: int = Query(24, ge=1, le=100),
):
    """Fresh-launch look-alikes: newly created tokens whose structural
    fingerprint resembles the reference coins, newest first."""
    try:
        refwrap = await build_reference_profile(chain)
        cands = await fetch_candidates(chain)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Similar scan failed: {e}")

    ref = refwrap["profile"]
    ref_set = {r.lower() for r in REFERENCE_CAS}
    now = time.time()
    matches: list[dict] = []

    for c in cands:
        addr = (c.get("token") or "").lower()
        if not addr or addr in ref_set:
            continue
        created = _f(c.get("created_at"))
        age_min = ((now - created) / 60.0) if created > 0 else None
        if age_min is not None and age_min > max_age_hours * 60:
            continue

        match, parts = similarity(_structural(c), ref)
        if match < min_match:
            continue

        first_seen = _seen_similar.get(addr)
        if first_seen is None:
            first_seen = now
            _seen_similar[addr] = now

        b = _f(c.get("token_buy_tx_count_1h")) or _f(c.get("token_buy_tx_count_24h"))
        s = _f(c.get("token_sell_tx_count_1h")) or _f(c.get("token_sell_tx_count_24h"))
        matches.append({
            "address": c.get("token"),
            "symbol": c.get("symbol") or "?",
            "name": c.get("name") or "Unknown",
            "logo": c.get("logo_url") or "",
            "match": match,
            "match_parts": parts,
            "age_minutes": round(age_min, 1) if age_min is not None else None,
            "price_usd": _f(c.get("current_price_usd")),
            "price_change_1h": _f(c.get("token_price_change_1h")),
            "tvl": _f(c.get("tvl")),
            "market_cap": _f(c.get("market_cap")) or _f(c.get("fdv")),
            "holders": int(_f(c.get("holders"))),
            "buy_ratio": round(b / (b + s), 3) if (b + s) > 0 else None,
            "flags": _flags_from_raw(c),
            "first_seen": int(first_seen),
            "is_new": (now - first_seen) < NEW_CONTACT_WINDOW,
        })

    # keep the seen-set from growing without bound on a warm instance
    if len(_seen_similar) > 2000:
        cutoff = now - 3600
        for k in [k for k, v in _seen_similar.items() if v < cutoff]:
            _seen_similar.pop(k, None)

    # newest first; ties broken by strongest match
    matches.sort(key=lambda m: (m["age_minutes"] if m["age_minutes"] is not None else 1e12,
                                -m["match"]))

    return JSONResponse({
        "chain": chain,
        "demo": DEMO_MODE,
        "threshold": min_match,
        "reference": {
            "cas": REFERENCE_CAS,
            "refs": refwrap.get("refs", []),
            "profile": {d: round(v["mean"], 3) for d, v in ref.get("dims", {}).items()},
        },
        "count": len(matches[:limit]),
        "scanned": len(cands),
        "matches": matches[:limit],
        "generated_at": int(now),
    })


@app.get("/")
async def root():
    return {"service": "Runner Radar API", "docs": "/api/health"}


# --------------------------------------------------------------------------- #
# Demo data — synthetic BNB tokens so the PWA is fully functional without a key
# --------------------------------------------------------------------------- #
_DEMO_CAS = [
    ("0xe9337dde3dd9e97f1f45a56412767ce5098e7777", "TURBO7", "Turbo Seven"),
    ("0x9dbef6496134c151b9f9855cc5a1ee77f0324444", "QUAD4", "Quad Four"),
    ("0xc16cdc50b544fcf60a164e65ebe467111e217777", "LUCKY7", "Lucky Seven"),
    ("0x10ed43c718714eb63d5aa57b78b54704e256024e", "MOONBNB", "Moon BNB"),
    ("0x55d398326f99059ff775485246999027b3197955", "PEPEBNB", "Pepe BNB"),
    ("0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c", "DEGEN", "Degen Ape"),
    ("0x2170ed0880ac9a755fd29b2688956bd959f933f8", "ROCKET", "Rocket Fuel"),
    ("0x0e09fabb73bd3ade0a17ecc321fd13a19e81ce82", "SNIPE", "Sniper Cat"),
]


def _demo_trending(chain: str) -> list[dict]:
    rnd = random.Random(int(time.time()) // CACHE_TTL)  # rotates each cache window
    now = int(time.time())
    out = []
    for i, (ca, sym, name) in enumerate(_DEMO_CAS):
        heat = rnd.random()
        p5 = round(rnd.uniform(-3, 12) * heat, 2)
        p1h = round(rnd.uniform(-8, 55) * heat, 2)
        p4h = round(rnd.uniform(-15, 120) * heat, 2)
        p24 = round(rnd.uniform(-40, 600) * heat, 2)
        v24 = rnd.uniform(20_000, 4_000_000) * (0.4 + heat)
        v1h = v24 * rnd.uniform(0.04, 0.35) * (0.5 + heat)
        buys = int(rnd.uniform(50, 3000) * (0.5 + heat))
        sells = int(buys * rnd.uniform(0.4, 1.1))
        age_h = rnd.choice([0.5, 2, 6, 14, 30, 72, 240, 1200])
        out.append(
            {
                "token": ca,
                "chain": chain,
                "name": name,
                "symbol": sym,
                "logo_url": "",
                "current_price_usd": round(rnd.uniform(0.0000001, 0.05), 9),
                "holders": int(rnd.uniform(30, 40000)),
                "created_at": now - int(age_h * 3600),
                "main_pair": "0x" + "".join(rnd.choice("0123456789abcdef") for _ in range(40)),
                "market_cap": v24 * rnd.uniform(1, 20),
                "fdv": v24 * rnd.uniform(1, 25),
                "tvl": rnd.uniform(1_000, 900_000) * (0.3 + heat),
                "token_price_change_5m": p5,
                "token_price_change_1h": p1h,
                "token_price_change_4h": p4h,
                "token_price_change_24h": p24,
                "token_tx_volume_usd_1h": v1h,
                "token_tx_volume_usd_24h": v24,
                "token_buy_tx_count_1h": buys,
                "token_sell_tx_count_1h": sells,
                "token_buy_tx_count_24h": buys * 6,
                "token_sell_tx_count_24h": sells * 6,
                "has_mint_method": rnd.random() < 0.15,
                "is_lp_not_locked": rnd.random() < 0.2,
                "has_not_renounced": rnd.random() < 0.3,
                "is_honeypot": rnd.random() < 0.06,
                "ave_risk_level": rnd.choice([0, 0, 0, 1, 1, 2, 3]),
            }
        )
    return out


def _demo_detail(address: str, chain: str) -> dict:
    base = next((c for c in _demo_trending(chain) if c["token"].lower() == address.lower()), None)
    if base is None:
        base = _demo_trending(chain)[0]
        base["token"] = address
    shaped = shape_token(base)
    _flags = shaped.get("flags", [])
    shaped["risk"] = {
        "risk_score": random.randint(10, 70),
        "is_honeypot": False,
        "buy_tax": 0.0,
        "sell_tax": 0.0,
        "has_mint_method": "mintable" in _flags,
        "owner_renounced": "owner not renounced" not in _flags,
        "lp_lock_percent": round(random.uniform(0, 100), 1),
        "holders": base["holders"],
        "creator_percent": round(random.uniform(0, 8), 3),
        "can_take_back_ownership": False,
        "cannot_sell_all": False,
    }
    shaped["pairs"] = [{"pair": base["main_pair"], "amm": "pancakev2", "tvl": base["tvl"], "quote": "WBNB"}]
    return shaped


# Stable structural archetype for each reference CA (demo mode). These define
# the fingerprint the fresh feed matches against: real-but-modest liquidity,
# small-cap, healthy holder base, zero tax, locked LP, renounced, clean.
#              symbol     tvl      mcap       holders  bt st  lp   buy_ratio
_DEMO_REF_META = {
    "0xe9337dde3dd9e97f1f45a56412767ce5098e7777": ("TURBO7", 92_000, 1_400_000, 2100, 0, 0, 96, 0.61),
    "0x9dbef6496134c151b9f9855cc5a1ee77f0324444": ("QUAD4",  58_000,   720_000, 1250, 0, 0, 88, 0.58),
    "0xc16cdc50b544fcf60a164e65ebe467111e217777": ("LUCKY7", 120_000, 2_050_000, 3050, 0, 0, 100, 0.64),
}


def _demo_reference_metrics(ca: str) -> dict:
    sym, tvl, mcap, holders, bt, st, lp, br = _DEMO_REF_META.get(
        ca.lower(), ("REF", 80_000, 1_000_000, 1500, 0, 0, 90, 0.60))
    buys, sells = int(1000 * br), int(1000 * (1 - br))
    return {
        "symbol": sym, "tvl": tvl, "market_cap": mcap, "holders": holders,
        "token_buy_tx_count_24h": buys, "token_sell_tx_count_24h": sells,
        "buy_tax": bt, "sell_tax": st, "lp_lock_percent": lp,
        "is_honeypot": False, "has_mint_method": False, "has_not_renounced": False,
    }


_FRESH_PREFIX = ["Turbo", "Quad", "Lucky", "Hyper", "Mega", "Nano", "Ultra", "Astro",
                 "Pepe", "Doge", "Shiba", "Rocket", "Moon", "Giga", "Based", "Degen",
                 "Alpha", "Sonic", "Neon", "Vault", "Blaze", "Comet"]
_FRESH_SUFFIX = ["Inu", "Bnb", "Cat", "Ape", "Fi", "X", "Dao", "Coin", "Chad", "Run",
                 "Pump", "Labs", "Swap", "Gem", "AI", "Node"]


def _demo_fresh(chain: str) -> list[dict]:
    """A deterministic stream of freshly 'launched' tokens on a fixed time grid:
    a new one enters every SIMILAR_INTERVAL seconds, so the feed keeps surfacing
    genuinely new CAs while older ones age out. ~38% are engineered close to the
    reference archetype (strong matches); the rest are varied noise."""
    now = int(time.time())
    latest = (now // SIMILAR_INTERVAL) * SIMILAR_INTERVAL
    out: list[dict] = []
    for i in range(SIMILAR_STREAM_LEN):
        ts = latest - i * SIMILAR_INTERVAL
        rnd = random.Random(ts)                 # stable per launch timestamp
        near = rnd.random() < 0.38              # close to the archetype?
        if near:
            tvl = rnd.uniform(45_000, 130_000)
            mcap = rnd.uniform(500_000, 2_200_000)
            holders = int(rnd.uniform(900, 3200))
            bt = rnd.choice([0, 0, 0, 1, 2])
            st = rnd.choice([0, 0, 0, 1, 3])
            lp = rnd.uniform(80, 100)
            br = rnd.uniform(0.55, 0.68)
            honey = False
            mint = rnd.random() < 0.05
            not_ren = rnd.random() < 0.10
        else:
            tvl = rnd.uniform(500, 400_000)
            mcap = rnd.uniform(20_000, 6_000_000)
            holders = int(rnd.uniform(20, 8000))
            bt = rnd.choice([0, 0, 3, 5, 8, 10])
            st = rnd.choice([0, 0, 4, 6, 9, 12])
            lp = rnd.uniform(0, 100)
            br = rnd.uniform(0.35, 0.70)
            honey = rnd.random() < 0.08
            mint = rnd.random() < 0.25
            not_ren = rnd.random() < 0.50

        sym = rnd.choice(_FRESH_PREFIX).upper()[:5]
        if rnd.random() < 0.5:
            sym += rnd.choice(_FRESH_SUFFIX).upper()
        sym = sym[:9] or "GEM"
        name = f"{rnd.choice(_FRESH_PREFIX)} {rnd.choice(_FRESH_SUFFIX)}"
        addr = "0x" + hashlib.sha1(f"fresh-{ts}".encode()).hexdigest()  # 40 hex
        p1h = round(rnd.uniform(-5, 45), 2)
        buys, sells = int(br * 800), int((1 - br) * 800)
        out.append({
            "token": addr, "chain": chain, "symbol": sym, "name": name, "logo_url": "",
            "current_price_usd": rnd.uniform(1e-8, 5e-3), "created_at": ts,
            "tvl": tvl, "market_cap": mcap, "fdv": mcap * 1.1, "holders": holders,
            "token_price_change_5m": round(p1h / 4, 2), "token_price_change_1h": p1h,
            "token_price_change_4h": p1h, "token_price_change_24h": p1h,
            "token_tx_volume_usd_1h": tvl * rnd.uniform(0.10, 0.60),
            "token_tx_volume_usd_24h": tvl * rnd.uniform(0.50, 3.0),
            "token_buy_tx_count_1h": buys, "token_sell_tx_count_1h": sells,
            "token_buy_tx_count_24h": buys, "token_sell_tx_count_24h": sells,
            "buy_tax": bt, "sell_tax": st, "lp_lock_percent": lp,
            "is_lp_not_locked": lp < 50, "is_honeypot": honey,
            "has_mint_method": mint, "has_not_renounced": not_ren,
            "ave_risk_level": 3 if honey else (2 if (bt > 8 or st > 8) else (1 if mint else 0)),
        })
    return out
