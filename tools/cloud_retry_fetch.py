#!/usr/bin/env python3
"""按 datasets/universe.json 逐个抓候选池 1H K 线（带限频等待与重试）。

GeckoTerminal 免费接口限频很严，GitHub Actions 共享出口经常 429/403；
这里与 tools/cloud_fetch.py 共用节流与退避参数（默认池间隔 10 秒、Retry-After 优先），
并跳过本轮手工池步骤里已经成功更新的池，省下配额给真正缺数据的池。
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import cloud_fetch  # noqa: E402

UNIVERSE = ROOT / "datasets" / "universe.json"
STATUS_FILE = ROOT / "datasets" / "fetch_status.json"
SKIP_WINDOW_S = 45 * 60


def _recent_ok_ids() -> set[str]:
    """本轮手工池步骤里刚成功的池（避免重复抓、浪费限频配额）。"""
    if not STATUS_FILE.exists():
        return set()
    try:
        st = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        ts = st.get("updated_at")
        if ts:
            age = datetime.now(timezone.utc) - datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            if age.total_seconds() > SKIP_WINDOW_S:
                return set()
        return {str(r.get("id")) for r in (st.get("results") or []) if r.get("ok")}
    except Exception:  # noqa: BLE001
        return set()


def main() -> int:
    if not UNIVERSE.exists():
        print("[warn] 没有 universe.json", file=sys.stderr)
        return 1
    data = json.loads(UNIVERSE.read_text(encoding="utf-8"))
    candidates = data.get("candidates") or []
    if not candidates:
        print("[warn] universe.json 没有候选", file=sys.stderr)
        return 1
    skip = _recent_ok_ids()
    deadline = time.monotonic() + cloud_fetch.BUDGET_S
    print(f"[start] 候选池 {len(candidates)} 个（已新鲜跳过 {len(skip)} 个）；"
          f"间隔 {cloud_fetch.INTERVAL}s、预算 {cloud_fetch.BUDGET_S:.0f}s")
    ok = failed = skipped = 0
    for c in candidates:
        did = str(c.get("id") or "")
        pool = str(c.get("pool") or "")
        if not did or not pool:
            continue
        if did in skip:
            skipped += 1
            continue
        if time.monotonic() + cloud_fetch.INTERVAL > deadline:
            failed += 1
            print(f"[skip] {did}: 预算耗尽，留待下一轮", file=sys.stderr)
            continue
        time.sleep(cloud_fetch.INTERVAL)
        entry = {"id": did, "network": "bsc", "pool": pool,
                 "timeframe": "hour", "currency": "usd"}
        stat: dict = {"attempts": 0, "http": None}
        try:
            cloud_fetch.update(entry, root=ROOT / "datasets", limit=1000, pages=1,
                               deadline=deadline, stat=stat)
            ok += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"[warn] {did} 抓取失败（尝试 {stat['attempts']} 次，HTTP {stat['http']}）: "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
    print(f"[done] 候选 K 线 ok={ok} skipped={skipped} failed={failed}")
    return 0 if ok or skipped else 1


if __name__ == "__main__":
    raise SystemExit(main())
