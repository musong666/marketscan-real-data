#!/usr/bin/env python3
"""按 datasets/universe.json 逐个抓候选池 1H K 线（带限频等待与重试）。

GeckoTerminal 免费接口约 30 次/分钟，GitHub Actions 共享出口容易触发 429；
这里每个池只请求 1 页 1000 根，请求间隔 4 秒，遇 429 退避重试。
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import cloud_fetch  # noqa: E402

UNIVERSE = ROOT / "datasets" / "universe.json"


def main() -> int:
    if not UNIVERSE.exists():
        print("[warn] 没有 universe.json", file=sys.stderr)
        return 1
    data = json.loads(UNIVERSE.read_text(encoding="utf-8"))
    candidates = data.get("candidates") or []
    if not candidates:
        print("[warn] universe.json 没有候选", file=sys.stderr)
        return 1
    ok = failed = 0
    for c in candidates:
        did = str(c.get("id") or "")
        pool = str(c.get("pool") or "")
        if not did or not pool:
            continue
        entry = {"id": did, "network": "bsc", "pool": pool,
                 "timeframe": "hour", "currency": "usd"}
        done = False
        for attempt in range(4):
            try:
                cloud_fetch.update(entry, root=ROOT / "datasets", limit=1000, pages=1)
                ok += 1
                done = True
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt < 3:
                    wait = 20 * (attempt + 1)
                    print(f"[warn] {did} 429 限频，等 {wait}s 重试", file=sys.stderr)
                    time.sleep(wait)
                    continue
                print(f"[warn] {did} HTTP {exc.code}: {exc}", file=sys.stderr)
                break
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] {did} 抓取失败: {type(exc).__name__}: {exc}", file=sys.stderr)
                break
        if not done:
            failed += 1
        time.sleep(4)
    print(f"[done] 候选 K 线 ok={ok} failed={failed}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
