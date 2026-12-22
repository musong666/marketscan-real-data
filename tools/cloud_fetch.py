#!/usr/bin/env python3
"""云端采集（GitHub Actions 用）：纯标准库、零第三方依赖。

从 GeckoTerminal 公开 1H OHLCV 接口抓取数据，按时间戳合并进 datasets/<id>.csv。
只读公开行情；不接交易接口、不接触账户或密钥；写入前校验 OHLC 关系与最小行数。
数据集清单见 marketscan/config/real_data.json（A/B/C 三线冻结观察池，必须每轮抓齐）。

免费接口限频约 30 次/分钟，GitHub Actions 共享出口很容易触发 429；
这里每个池之间固定等待 FETCH_INTERVAL（默认 4.5 秒）、翻页之间再等 1.5 秒，
遇 429/5xx/网络异常按 Retry-After 头或线性退避重试，避免整批静默漏抓。
"""
from __future__ import annotations

import csv
import json
import os
import re
import sys
import time
import urllib.error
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

# 限频保护参数（可用环境变量覆盖，便于测试）
INTERVAL = float(os.environ.get("FETCH_INTERVAL", "4.5"))
PAGE_GAP = float(os.environ.get("FETCH_PAGE_GAP", "1.5"))
MAX_ATTEMPTS = int(os.environ.get("FETCH_ATTEMPTS", "3"))
RETRY_BASE = float(os.environ.get("FETCH_RETRY_BASE", "15"))
RETRY_CAP = float(os.environ.get("FETCH_RETRY_CAP", "60"))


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


def _retry_delay(exc: Exception | None, attempt: int) -> float:
    """优先用 Retry-After 头；否则线性退避（15s、30s…），并封顶。"""
    headers = getattr(exc, "headers", None)
    if headers is not None:
        raw = headers.get("Retry-After")
        if raw:
            try:
                return min(RETRY_CAP, max(1.0, float(raw)))
            except (TypeError, ValueError):
                pass
    return min(RETRY_CAP, RETRY_BASE * (attempt + 1))


def _request_json(url: str, tag: str) -> dict:
    last: Exception | None = None
    for attempt in range(MAX_ATTEMPTS):
        req = urllib.request.Request(url, headers=UA)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last = exc
            retryable = exc.code == 429 or 500 <= exc.code < 600
            if not retryable or attempt >= MAX_ATTEMPTS - 1:
                raise
            wait = _retry_delay(exc, attempt)
            print(f"[warn] {tag} HTTP {exc.code}，等 {wait:.0f}s 重试"
                  f"（{attempt + 1}/{MAX_ATTEMPTS - 1}）", file=sys.stderr)
            time.sleep(wait)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
            if attempt >= MAX_ATTEMPTS - 1:
                raise
            wait = _retry_delay(None, attempt)
            print(f"[warn] {tag} 网络异常 {type(exc).__name__}，等 {wait:.0f}s 重试"
                  f"（{attempt + 1}/{MAX_ATTEMPTS - 1}）", file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError(f"{tag} 重试耗尽: {last}")


def fetch_entry(entry: dict, limit: int = 1000, pages: int = 2) -> dict[int, tuple]:
    url = API.format(network=entry["network"], pool=entry["pool"], tf=entry.get("timeframe", "hour"))
    out: dict[int, tuple] = {}
    before: int | None = None
    for page in range(max(1, int(pages))):
        if page:
            time.sleep(PAGE_GAP)
        q = f"aggregate=1&limit={limit}&currency={entry.get('currency', 'usd')}"
        if before is not None:
            q += f"&before_timestamp={before}"
        data = _request_json(f"{url}?{q}", str(entry.get("id") or "?"))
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
    print(f"[start] 手工池 {len(entries)} 个；间隔 {INTERVAL}s、翻页间隔 {PAGE_GAP}s、"
          f"最多 {MAX_ATTEMPTS} 次尝试")
    ok = failed = 0
    failed_ids: list[str] = []
    for idx, e in enumerate(entries):
        # 每个池（含第一个）之前都等一个间隔，避免紧接上一阶段消耗后立刻撞 429
        time.sleep(INTERVAL)
        try:
            update(e)
            ok += 1
        except Exception as exc:  # noqa: BLE001 — 流水线要把失败显性报出来
            failed += 1
            failed_ids.append(str(e.get("id")))
            print(f"[fail] {idx + 1}/{len(entries)} {e.get('id')}: "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
    print(f"[done] ok={ok} failed={failed}"
          + (f" failed_ids={','.join(failed_ids)}" if failed_ids else ""))
    # 只要有一个固定池没抓成就返回非零，让 Actions 显红，避免停更无声累积
    return 0 if (ok and not failed) else 1


if __name__ == "__main__":
    raise SystemExit(main())
