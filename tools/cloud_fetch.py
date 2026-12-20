#!/usr/bin/env python3
"""云端采集（GitHub Actions 用）：纯标准库、零第三方依赖。

从 GeckoTerminal 公开 1H OHLCV 接口抓取数据，按时间戳合并进 datasets/<id>.csv。
只读公开行情；不接交易接口、不接触账户或密钥；写入前校验 OHLC 关系与最小行数。
数据集清单见 marketscan/config/real_data.json。
"""
from __future__ import annotations

import csv
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "marketscan" / "config" / "real_data.json"
DATASETS = ROOT / "datasets"
MIN_ROWS = 120
MAX_ROWS = 200_000
UA = {"User-Agent": "marketscan-cloud-fetch/1.0 (public OHLCV only)", "Accept": "application/json"}
API = "https://api.geckoterminal.com/api/v2/networks/{network}/pools/{pool}/ohlcv/{tf}"
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def norm_row(raw: list) -> tuple[int, float, float, float, float, float]:
    if len(raw) < 6:
        raise ValueError(f"K 线字段不足: {raw}")
    ts = int(float(raw[0]))
    ts = ts if ts >= 1e11 else ts * 1000
    o, h, l, c, v = (float(x) for x in raw[1:6])
    if min(o, h, l, c) <= 0 or v < 0:
        raise ValueError(f"价格必须为正、成交量不能为负: {raw}")
    if h < max(o, c) or l > min(o, c) or l > h:
        raise ValueError(f"OHLC 关系不合法: {raw}")
    return ts, o, h, l, c, v


def fetch_entry(entry: dict, limit: int = 1000, pages: int = 2) -> dict[int, tuple]:
    url = API.format(network=entry["network"], pool=entry["pool"], tf=entry.get("timeframe", "hour"))
    out: dict[int, tuple] = {}
    before: int | None = None
    for _ in range(max(1, int(pages))):
        q = f"aggregate=1&limit={limit}&currency={entry.get('currency', 'usd')}"
        if before is not None:
            q += f"&before_timestamp={before}"
        req = urllib.request.Request(f"{url}?{q}", headers=UA)
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        lst = data["data"]["attributes"]["ohlcv_list"]
        if not lst:
            break
        for r in lst:
            row = norm_row(r)
            out.setdefault(row[0], row)          # 较早翻页不覆盖较新数据
        oldest = min(int(float(x[0])) for x in lst)
        before = oldest - 1
        if len(lst) < limit:
            break
    if not out:
        raise RuntimeError(f"{entry.get('id')}: 接口未返回 K 线")
    return out


def load_existing(path: Path) -> dict[int, tuple]:
    rows: dict[int, tuple] = {}
    if not path.exists():
        return rows
    with path.open(encoding="utf-8-sig", newline="") as fp:
        for r in csv.DictReader(fp):
            ts = int(float(r["ts"]))
            ts = ts if ts >= 1e11 else ts * 1000
            rows[ts] = (ts, float(r["open"]), float(r["high"]), float(r["low"]),
                        float(r["close"]), float(r.get("volume") or 0))
    return rows


def update(entry: dict, root: Path = DATASETS, limit: int = 1000, pages: int = 2) -> tuple[int, int]:
    did = str(entry["id"])
    if not _ID_RE.match(did):
        raise ValueError(f"数据集名称非法: {did!r}")
    path = root / f"{did}.csv"
    fresh = fetch_entry(entry, limit=limit, pages=pages)
    merged = load_existing(path)
    merged.update(fresh)
    ordered = [merged[k] for k in sorted(merged)]
    if len(ordered) < MIN_ROWS:
        raise RuntimeError(f"{did}: 仅 {len(ordered)} 根，少于 {MIN_ROWS} 根")
    if len(ordered) > MAX_ROWS:
        ordered = ordered[-MAX_ROWS:]
    root.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fp:
        w = csv.writer(fp, lineterminator="\n")
        w.writerow(["ts", "open", "high", "low", "close", "volume"])
        for ts, o, h, l, c, v in ordered:
            w.writerow([ts, repr(o), repr(h), repr(l), repr(c), repr(v)])
    os.replace(tmp, path)
    print(f"[ok] {did}: 本次 {len(fresh)} 根 -> 合并 {len(ordered)} 根 | {path}")
    return len(fresh), len(ordered)


def main() -> int:
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    entries = list(cfg.get("datasets") or [])
    if not entries:
        print("real_data.json 没有数据集", file=sys.stderr)
        return 2
    failed = 0
    for e in entries:
        try:
            update(e)
        except Exception as exc:  # noqa: BLE001 — 流水线要把失败显性报出来
            failed += 1
            print(f"[fail] {e.get('id')}: {type(exc).__name__}: {exc}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
