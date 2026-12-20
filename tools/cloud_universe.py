#!/usr/bin/env python3
"""云端选池（GitHub Actions 用）：纯标准库、零第三方依赖。

从 GeckoTerminal 公开榜单（BSC 24h 成交额榜 + 热门榜）挑候选池，再用 GoPlus
公开代币安全接口核对税率/蜜罐/开源，筛选出「A 线：流动性大、税率低」与
「B 线：较小池、近期涨幅大的迷因币」候选，写入 datasets/universe.json。

只读公开数据；不接交易接口、不接触账户或密钥。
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
UA = {"User-Agent": "marketscan-universe/1.0 (public data only)", "Accept": "application/json"}

GECKO = "https://api.geckoterminal.com/api/v2/networks/bsc"
GOPLUS = "https://api.gopluslabs.io/api/v1/token_security/56"
STABLE_BASES = {"USDT", "USDC", "BUSD", "FDUSD", "TUSD", "DAI", "USDE", "USDS", "USDD", "PYUSD"}
_SYM_RE = re.compile(r"[^A-Za-z0-9]+")


def _get_json(url: str, timeout: int = 30) -> dict:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _age_days(created_at: str, now: float | None = None) -> float:
    if not created_at:
        return 0.0
    try:
        t = datetime.strptime(created_at.replace("Z", "+00:00"), "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        try:
            t = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
    now = now if now is not None else time.time()
    return max(0.0, (now - t.timestamp()) / 86400.0)


def _parse_pool(item: dict, source: str) -> dict | None:
    attr = item.get("attributes") or {}
    rel = item.get("relationships") or {}
    try:
        base_id = str(rel["base_token"]["data"]["id"])
        quote_id = str(rel["quote_token"]["data"]["id"])
        dex_id = str(rel["dex"]["data"]["id"])
    except (KeyError, TypeError):
        return None
    base_addr = base_id.split("_", 1)[-1].lower()
    quote_addr = quote_id.split("_", 1)[-1].lower()
    if not re.fullmatch(r"0x[0-9a-f]{40}", base_addr) or not re.fullmatch(r"0x[0-9a-f]{40}", quote_addr):
        return None
    name = str(attr.get("name") or "")
    sym = name.split("/")[0].strip() if "/" in name else name.strip()
    if not sym or sym.upper() in STABLE_BASES:
        return None
    vol = attr.get("volume_usd") or {}
    chg = attr.get("price_change_percentage") or {}
    try:
        liquidity = float(attr.get("reserve_in_usd") or 0)
        vol24 = float(vol.get("h24") or 0)
        chg24 = float(chg.get("h24") or 0)
        chg6 = float(chg.get("h6") or 0)
    except (TypeError, ValueError):
        return None
    pool = str(attr.get("address") or "").lower()
    if not re.fullmatch(r"0x[0-9a-f]{40}", pool):
        return None
    return {
        "symbol": sym,
        "name": name,
        "token_address": base_addr,
        "quote_address": quote_addr,
        "pool": pool,
        "dex": dex_id,
        "liquidity_usd": round(liquidity, 2),
        "volume_24h_usd": round(vol24, 2),
        "price_change_24h_pct": round(chg24, 2),
        "price_change_6h_pct": round(chg6, 2),
        "pool_created_at": str(attr.get("pool_created_at") or ""),
        "age_days": round(_age_days(str(attr.get("pool_created_at") or "")), 2),
        "source": source,
    }


def fetch_pool_lists(pages: int = 2, limit: int = 20) -> list[dict]:
    pools: list[dict] = []
    for page in range(1, max(1, pages) + 1):
        for src, url in (
            ("top", f"{GECKO}/pools?page={page}&sort=h24_volume_usd_desc"),
            ("trending", f"{GECKO}/trending_pools?page={page}"),
        ):
            try:
                data = _get_json(url)
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] {src} page {page} 拉取失败: {type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            for it in (data.get("data") or [])[:limit]:
                p = _parse_pool(it, src)
                if p:
                    pools.append(p)
    # 同一 base 只留流动性最深的一个池子
    best: dict[str, dict] = {}
    for p in pools:
        cur = best.get(p["token_address"])
        if cur is None or p["liquidity_usd"] > cur["liquidity_usd"]:
            best[p["token_address"]] = p
    return list(best.values())


def fetch_security(addresses: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for i in range(0, len(addresses), 20):
        chunk = addresses[i:i + 20]
        url = GOPLUS + "?contract_addresses=" + urllib.parse.quote(",".join(chunk))
        try:
            data = _get_json(url, timeout=25)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] goplus 查询失败: {type(exc).__name__}: {exc}", file=sys.stderr)
            continue
        res = data.get("result") or {}
        for addr in chunk:
            info = res.get(addr) or res.get(addr.lower()) or {}
            if info:
                out[addr.lower()] = info
    return out


def _tax(info: dict, key: str) -> float | None:
    raw = info.get(key)
    if raw is None or raw == "":
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    if v < 0:
        return None
    return v


def _is_true(info: dict, key: str) -> bool:
    return str(info.get(key, "0")) == "1"


def _clean_id(sym: str, token: str) -> str:
    s = _SYM_RE.sub("", sym).upper()[:12] or "TOK"
    return f"BSC_{s}_{token[-6:].upper()}_1H"


def select(universe_cfg: dict, pools: list[dict], sec: dict[str, dict]) -> list[dict]:
    min_age = float(universe_cfg.get("min_age_days", 7))
    max_total = int(universe_cfg.get("max_candidates", 8))
    a_cfg = universe_cfg["A"]
    b_cfg = universe_cfg["B"]
    eligible_a: list[dict] = []
    eligible_b_only: list[dict] = []
    for p in pools:
        if p["age_days"] < min_age:
            continue
        info = sec.get(p["token_address"])
        if not info:
            continue
        if _is_true(info, "is_honeypot") or not _is_true(info, "is_open_source"):
            continue
        tax_buy = _tax(info, "buy_tax")
        tax_sell = _tax(info, "sell_tax")
        if tax_buy is None or tax_sell is None:
            continue
        p = dict(p, tax_buy=tax_buy, tax_sell=tax_sell,
                 holder_count=int(info.get("holder_count") or 0),
                 tax_source="goplus")
        p["id"] = _clean_id(p["symbol"], p["token_address"])
        p["qualified_a"] = (
            p["liquidity_usd"] >= float(a_cfg["min_liquidity_usd"])
            and p["volume_24h_usd"] >= float(a_cfg["min_volume_24h_usd"])
            and tax_buy <= float(a_cfg["max_tax_buy"])
            and tax_sell <= float(a_cfg["max_tax_sell"])
        )
        p["qualified_b"] = (
            p["liquidity_usd"] >= float(b_cfg["min_liquidity_usd"])
            and p["volume_24h_usd"] >= float(b_cfg["min_volume_24h_usd"])
            and tax_buy <= float(b_cfg["max_tax_buy"])
            and tax_sell <= float(b_cfg["max_tax_sell"])
        )
        if p["qualified_a"]:
            eligible_a.append(p)
        elif p["qualified_b"]:
            eligible_b_only.append(p)
    # A 线：按 24h 成交额挑流动性好的大池
    eligible_a.sort(key=lambda x: (-x["volume_24h_usd"], -x["liquidity_usd"]))
    picked_a = eligible_a[: min(4, max_total)]
    # B 线：小池里挑近期涨幅大、换手强的热点（避免挑到已经暴跌的）
    def b_score(x: dict) -> tuple:
        hot = max(0.0, x["price_change_24h_pct"]) + max(0.0, x["price_change_6h_pct"]) * 0.5
        turn = x["volume_24h_usd"] / max(1.0, x["liquidity_usd"])
        return (hot, turn)
    eligible_b_only = [x for x in eligible_b_only if x["price_change_24h_pct"] > 0]
    eligible_b_only.sort(key=b_score, reverse=True)
    picked_b = eligible_b_only[: max(0, max_total - len(picked_a))]
    seen: set[str] = set()
    picked: list[dict] = []
    for p in picked_a + picked_b:
        if p["token_address"] in seen:
            continue
        seen.add(p["token_address"])
        picked.append(p)
    return picked


def main() -> int:
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    universe_cfg = dict(cfg.get("universe") or {})
    universe_cfg.update(cfg.get("filters") or {})  # 让 select() 能读到 A/B 阈值
    pages = int(os.environ.get("MARKETSCAN_UNIVERSE_PAGES", "2") or 2)
    pools = fetch_pool_lists(pages=pages)
    print(f"榜单候选池（去重后）: {len(pools)} 个")
    sec = fetch_security([p["token_address"] for p in pools])
    print(f"GoPlus 返回安全信息: {len(sec)} 个")
    picked = select(universe_cfg, pools, sec)
    payload = {
        "schema": "bsc-universe/1.0",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "geckoterminal:top+trending / goplus:token_security",
        "count": len(picked),
        "candidates": picked,
    }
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
        print("[warn] 没有候选通过筛选（阈值太严或数据源异常）", file=sys.stderr)
        return 1
    # 顺手拉取每个候选池的 1H K 线（复用 cloud_fetch.update，同样做 OHLC 校验与合并）
    try:
        from tools import cloud_fetch
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 无法导入 cloud_fetch，跳过 K 线抓取: {exc}", file=sys.stderr)
        return 0
    for p in picked:
        entry = {"id": p["id"], "network": "bsc", "pool": p["pool"],
                 "timeframe": "hour", "currency": "usd"}
        try:
            cloud_fetch.update(entry, root=ROOT / "datasets", limit=1000, pages=2)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] {p['id']} K 线抓取失败（保留候选元数据）: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
