#!/usr/bin/env python3
"""再补 10 个 B 线小池：扫交易笔数榜第 1~5 页，挑「40k≤流动性<1M、24h成交≥100k、
买卖税≤0.5%、开源非蜜罐、上市≥5天」且不在 universe 里的池子，追加进 universe.json。"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tools import cloud_universe as cu  # noqa: E402
from tools import cloud_universe_extra as ex  # noqa: E402

UNIVERSE = ROOT / "datasets" / "universe.json"
CONFIG = ROOT / "marketscan" / "config" / "forward_accounts.json"
SYM_RE = re.compile(r"[^A-Za-z0-9]+")
TARGET = 10


def main() -> int:
    if not UNIVERSE.exists():
        print("[warn] no universe.json", file=sys.stderr)
        return 1
    uni = json.loads(UNIVERSE.read_text(encoding="utf-8"))
    existing = list(uni.get("candidates") or [])
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    fb = cfg["filters"]["B"]
    min_age = float((cfg.get("universe") or {}).get("min_age_days", 5))
    seen_addr = {str(c.get("token_address", "")).lower() for c in existing}
    pools = ex.fetch_tx_pools(5)
    print(f"交易笔数榜 5 页原始池: {len(pools)} 个")
    cand = [p for p in pools
            if p["age_days"] >= min_age
            and p["liquidity_usd"] >= float(fb["min_liquidity_usd"])
            and p["liquidity_usd"] < 1_000_000
            and p["volume_24h_usd"] >= float(fb["min_volume_24h_usd"])
            and p["token_address"] not in seen_addr]
    best: dict[str, dict] = {}
    for p in cand:
        cur = best.get(p["token_address"])
        if cur is None or p["liquidity_usd"] > cur["liquidity_usd"]:
            best[p["token_address"]] = p
    cand = list(best.values())
    cand.sort(key=lambda x: (max(0.0, x["price_change_24h_pct"])
                             + max(0.0, x["price_change_6h_pct"]) * 0.5,
                             x["volume_24h_usd"] / max(1.0, x["liquidity_usd"])), reverse=True)
    cand = cand[:30]
    print(f"待核验的小池: {len(cand)} 个")
    sec = cu.fetch_security([p["token_address"] for p in cand]) if cand else {}
    added = []
    for p in cand:
        if len(added) >= TARGET:
            break
        info = sec.get(p["token_address"])
        if not info:
            continue
        if str(info.get("is_honeypot", "0")) == "1" or str(info.get("is_open_source", "0")) != "1":
            continue
        tb, ts = cu._tax(info, "buy_tax"), cu._tax(info, "sell_tax")
        if tb is None or ts is None:
            continue
        if tb > float(fb["max_tax_buy"]) or ts > float(fb["max_tax_sell"]):
            continue
        sym = p["symbol"]
        q = dict(p, tax_buy=tb, tax_sell=ts, tax_source="goplus",
                 holder_count=int(info.get("holder_count") or 0),
                 id=f"BSC_{SYM_RE.sub('', sym).upper()[:12] or 'TOK'}_{p['token_address'][-6:].upper()}_1H",
                 qualified_a=False, qualified_b=True, source="txcount2")
        added.append(q)
    merged = existing + added
    uni["candidates"] = merged
    uni["count"] = len(merged)
    uni["extra2_added"] = [c["id"] for c in added]
    tmp = UNIVERSE.with_name(UNIVERSE.name + ".tmp")
    tmp.write_text(json.dumps(uni, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(UNIVERSE)
    for c in added:
        print(f"[add-B2] {c['id']} {c['symbol']} liq=${c['liquidity_usd']:.0f} "
              f"vol24=${c['volume_24h_usd']:.0f} chg24={c['price_change_24h_pct']:+.1f}% "
              f"tax={c['tax_buy']:.2%}/{c['tax_sell']:.2%}")
    print(f"[done] universe 共 {len(merged)} 个（本次新增 B 线 {len(added)} 个）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
