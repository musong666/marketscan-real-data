#!/usr/bin/env python3
"""云端选池（GitHub Actions）：纯标准库。

GeckoTerminal 榜单（24h 成交额 3 页 + 热门 2 页）→ 粗筛 → GoPlus 逐个查税率/蜜罐/开源 →
分成 A 线（流动性大、税低）与 B 线（小池、无税/低税、近期涨得凶）候选 → 写 datasets/universe.json。
K 线由下一步 tools/cloud_retry_fetch.py 逐个抓取（本脚本不再重复请求，避免 429）。
只读公开数据，不接交易接口。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
CONFIG = ROOT / "marketscan" / "config" / "forward_accounts.json"
OUT = ROOT / "datasets" / "universe.json"
GECKO = "https://api.geckoterminal.com/api/v2/networks/bsc"
GOPLUS = "https://api.gopluslabs.io/api/v1/token_security/56"
UA = {"User-Agent": "marketscan-universe/1.0 (public data only)", "Accept": "application/json"}
STABLE = {"USDT", "USDC", "BUSD", "FDUSD", "TUSD", "DAI", "USDE", "USDS", "USDD", "PYUSD"}
_SYM = re.compile(r"[^A-Za-z0-9]+")


def _json(url: str, timeout: int = 25) -> dict:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _age(created: str) -> float:
    if not created:
        return 0.0
    try:
        t = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return max(0.0, (time.time() - t.timestamp()) / 86400.0)


def _pool(item: dict, source: str) -> dict | None:
    a = item.get("attributes") or {}
    rel = item.get("relationships") or {}
    try:
        base = str(rel["base_token"]["data"]["id"]).split("_", 1)[-1].lower()
        quote = str(rel["quote_token"]["data"]["id"]).split("_", 1)[-1].lower()
        dex = str(rel["dex"]["data"]["id"])
        name = str(a.get("name") or "")
        sym = name.split("/")[0].strip()
        pool = str(a.get("address") or "").lower()
        liq = float(a.get("reserve_in_usd") or 0)
        vol_all = a.get("volume_usd") or {}
        chg_all = a.get("price_change_percentage") or {}
        vol24 = float(vol_all.get("h24") or 0)
        chg24 = float(chg_all.get("h24") or 0)
        chg6 = float(chg_all.get("h6") or 0)
        created = str(a.get("pool_created_at") or "")
    except (KeyError, TypeError, ValueError):
        return None
    if (not sym or sym.upper() in STABLE
            or not re.fullmatch(r"0x[0-9a-f]{40}", base)
            or not re.fullmatch(r"0x[0-9a-f]{40}", quote)
            or not re.fullmatch(r"0x[0-9a-f]{40}", pool)):
        return None
    return {"symbol": sym, "name": name, "token_address": base, "quote_address": quote,
            "pool": pool, "dex": dex, "liquidity_usd": round(liq, 2),
            "volume_24h_usd": round(vol24, 2), "price_change_24h_pct": round(chg24, 2),
            "price_change_6h_pct": round(chg6, 2), "pool_created_at": created,
            "age_days": round(_age(created), 2), "source": source}


def fetch_pools(pages: int = 3, limit: int = 50) -> list[dict]:
    best: dict[str, dict] = {}
    for page in range(1, pages + 1):
        sources = [("top", f"{GECKO}/pools?page={page}&sort=h24_volume_usd_desc")]
        if page <= 2:
            sources.append(("trending", f"{GECKO}/trending_pools?page={page}"))
        for src, url in sources:
            try:
                data = _json(url)
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] {src} p{page}: {type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            for it in (data.get("data") or [])[:limit]:
                p = _pool(it, src)
                if p and (p["token_address"] not in best
                          or p["liquidity_usd"] > best[p["token_address"]]["liquidity_usd"]):
                    best[p["token_address"]] = p
            time.sleep(0.8)
    return list(best.values())


def fetch_security(addresses: list[str]) -> dict[str, dict]:
    """GoPlus 批量参数只返回第一个地址，这里逐个查（带间隔与重试）。"""
    out: dict[str, dict] = {}
    for i, addr in enumerate(addresses):
        info: dict = {}
        for attempt in range(2):
            try:
                data = _json(f"{GOPLUS}?contract_addresses={urllib.parse.quote(addr)}", timeout=20)
                res = data.get("result") or {}
                info = res.get(addr) or res.get(addr.lower()) or {}
                if info:
                    break
            except Exception as exc:  # noqa: BLE001
                if attempt == 1:
                    print(f"[warn] goplus {addr}: {type(exc).__name__}: {exc}", file=sys.stderr)
            time.sleep(0.2)
        if info:
            out[addr.lower()] = info
        if i and i % 10 == 0:
            time.sleep(0.5)
    return out


def _tax(info: dict, key: str) -> float | None:
    try:
        v = float(info.get(key))
    except (TypeError, ValueError):
        return None
    return v if v >= 0 else None


def select(cfg: dict, pools: list[dict], sec: dict[str, dict]) -> list[dict]:
    min_age = float(cfg.get("min_age_days", 5))
    fa, fb = cfg["A"], cfg["B"]
    rows: list[dict] = []
    for p in pools:
        info = sec.get(p["token_address"])
        if not info or p["age_days"] < min_age:
            continue
        if str(info.get("is_honeypot", "0")) == "1" or str(info.get("is_open_source", "0")) != "1":
            continue
        tb, ts = _tax(info, "buy_tax"), _tax(info, "sell_tax")
        if tb is None or ts is None:
            continue
        q = dict(p, tax_buy=tb, tax_sell=ts, tax_source="goplus",
                 holder_count=int(info.get("holder_count") or 0),
                 id=f"BSC_{_SYM.sub('', p['symbol']).upper()[:12] or 'TOK'}_{p['token_address'][-6:].upper()}_1H")
        q["qualified_a"] = (q["liquidity_usd"] >= float(fa["min_liquidity_usd"])
                            and q["volume_24h_usd"] >= float(fa["min_volume_24h_usd"])
                            and tb <= float(fa["max_tax_buy"]) and ts <= float(fa["max_tax_sell"]))
        q["qualified_b"] = (q["liquidity_usd"] >= float(fb["min_liquidity_usd"])
                            and q["volume_24h_usd"] >= float(fb["min_volume_24h_usd"])
                            and tb <= float(fb["max_tax_buy"]) and ts <= float(fb["max_tax_sell"]))
        rows.append(q)

    def hot(x: dict) -> tuple:
        return (max(0.0, x["price_change_24h_pct"]) + max(0.0, x["price_change_6h_pct"]) * 0.5,
                x["volume_24h_usd"] / max(1.0, x["liquidity_usd"]))

    # A 线：大池、低税，按 24h 成交额取 5 个
    a_all = sorted([x for x in rows if x["qualified_a"]],
                   key=lambda x: (-x["volume_24h_usd"], -x["liquidity_usd"]))
    picked_a = a_all[:5]
    a_addrs = {x["token_address"] for x in picked_a}

    # B 线：优先「小池（流动性 < $1.5M）+ 低税 + 近期涨得凶」，且尽量不与 A 重复
    b_small = [x for x in rows if x["qualified_b"] and x["liquidity_usd"] < 1_500_000
               and x["token_address"] not in a_addrs and x["price_change_24h_pct"] > -5]
    b_small.sort(key=hot, reverse=True)
    picked_b = b_small[:7]
    if len(picked_b) < 4:
        b_other = [x for x in rows if x["qualified_b"] and x["token_address"] not in a_addrs
                   and x not in picked_b and x["price_change_24h_pct"] > -5]
        b_other.sort(key=hot, reverse=True)
        picked_b += b_other[: 7 - len(picked_b)]
    picked, seen = [], set()
    for x in picked_a + picked_b:
        if x["token_address"] not in seen:
            seen.add(x["token_address"])
            picked.append(x)
    return picked


def main() -> int:
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    uc = dict(cfg.get("universe") or {})
    uc.update(cfg.get("filters") or {})
    pages = int(os.environ.get("MARKETSCAN_UNIVERSE_PAGES", "3") or 3)
    pools = fetch_pools(pages=pages)
    print(f"榜单候选池（去重后）: {len(pools)} 个")
    min_age = float(uc.get("min_age_days", 5))
    fa, fb = uc["A"], uc["B"]
    a_pre = sorted([p for p in pools if p["age_days"] >= min_age
                    and p["liquidity_usd"] >= float(fa["min_liquidity_usd"])
                    and p["volume_24h_usd"] >= float(fa["min_volume_24h_usd"])],
                   key=lambda x: -x["volume_24h_usd"])[:20]
    b_pre = [p for p in pools if p["age_days"] >= min_age
             and p["liquidity_usd"] >= float(fb["min_liquidity_usd"])
             and p["liquidity_usd"] < 1_500_000
             and p["volume_24h_usd"] >= float(fb["min_volume_24h_usd"])]
    b_pre.sort(key=lambda x: (max(0.0, x["price_change_24h_pct"])
                              + max(0.0, x["price_change_6h_pct"]) * 0.5,
                              x["volume_24h_usd"] / max(1.0, x["liquidity_usd"])), reverse=True)
    pre, seen_addr = [], set()
    for p in a_pre + b_pre[:25]:
        if p["token_address"] not in seen_addr:
            seen_addr.add(p["token_address"])
            pre.append(p)
    pre = pre[:45]
    print(f"进入安全核验: {len(pre)} 个（A候选20 + B候选25）")
    sec = fetch_security([p["token_address"] for p in pre])
    print(f"GoPlus 有返回: {len(sec)} 个")
    picked = select(uc, pre, sec)
    payload = {"schema": "bsc-universe/1.0",
               "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "source": "geckoterminal:top3+trending2 / goplus:token_security",
               "count": len(picked), "candidates": picked}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_name(OUT.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, OUT)
    for p in picked:
        tags = ("A" if p["qualified_a"] else "") + ("B" if p["qualified_b"] else "")
        print(f"[pick] {p['id']} {p['symbol']} liq=${p['liquidity_usd']:.0f} "
              f"vol24=${p['volume_24h_usd']:.0f} chg24={p['price_change_24h_pct']:+.1f}% "
              f"tax={p['tax_buy']:.2%}/{p['tax_sell']:.2%} => {tags}")
    if not picked:
        print("[warn] 无候选通过筛选", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
