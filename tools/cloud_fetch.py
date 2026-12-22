#!/usr/bin/env python3
"""云端采集（GitHub Actions 用）：纯标准库、零第三方依赖。

从 GeckoTerminal 公开 1H OHLCV 接口抓取数据，按时间戳合并进 datasets/<id>.csv。
只读公开行情；不接交易接口、不接触账户或密钥；写入前校验 OHLC 关系与最小行数。
数据集清单见 marketscan/config/real_data.json（A/B/C 三线冻结观察池，必须每轮抓齐）。

免费接口限频很严，GitHub Actions 共享出口经常 429/403；这里：
- 每个池之间固定等待 FETCH_INTERVAL（默认 10 秒）；
- 已有完整历史的池只拉当前页（1 页），新池才翻 2 页；
- 遇 429/403/5xx/网络异常按 Retry-After 头（不小于 5 秒）或线性退避重试；
- 整个步骤设时间预算 FETCH_BUDGET_S（默认 900 秒），预算耗尽就提前收尾并如实报告；
- 每轮把逐池结果写入 datasets/fetch_status.json，便于排查与监控。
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
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "marketscan" / "config" / "real_data.json"
DATASETS = ROOT / "datasets"
STATUS_FILE = "fetch_status.json"
MIN_ROWS = 120
MAX_ROWS = 200_000
UA = {"User-Agent": "marketscan-cloud-fetch/2.0 (public OHLCV only)", "Accept": "application/json"}
API = "https://api.geckoterminal.com/api/v2/networks/{network}/pools/{pool}/ohlcv/{tf}"
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# 限频保护参数（可用环境变量覆盖，便于测试）
INTERVAL = float(os.environ.get("FETCH_INTERVAL", "10"))
PAGE_GAP = float(os.environ.get("FETCH_PAGE_GAP", "2"))
MAX_ATTEMPTS = int(os.environ.get("FETCH_ATTEMPTS", "4"))
RETRY_BASE = float(os.environ.get("FETCH_RETRY_BASE", "20"))
RETRY_CAP = float(os.environ.get("FETCH_RETRY_CAP", "90"))
BUDGET_S = float(os.environ.get("FETCH_BUDGET_S", "900"))


class BudgetExceeded(RuntimeError):
    """整轮时间预算用尽，提前收尾。"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def _is_retryable_http(code: int) -> bool:
    return code in (403, 408, 425, 429) or 500 <= code < 600


def _retry_delay(exc: Exception | None, attempt: int) -> float:
    """优先用 Retry-After 头（不小于 5 秒）；否则线性退避（20s、40s…），并封顶。"""
    headers = getattr(exc, "headers", None)
    if headers is not None:
        raw = headers.get("Retry-After")
        if raw:
            try:
                return min(RETRY_CAP, max(5.0, float(raw)))
            except (TypeError, ValueError):
                pass
    return min(RETRY_CAP, RETRY_BASE * (attempt + 1))


def _request_json(url: str, tag: str, deadline: float, stat: dict) -> dict:
    last: Exception | None = None
    for attempt in range(MAX_ATTEMPTS):
        if time.monotonic() > deadline:
            raise BudgetExceeded(f"{tag}: 预算耗尽")
        stat["attempts"] = attempt + 1
        req = urllib.request.Request(url, headers=UA)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last = exc
            stat["http"] = exc.code
            if not _is_retryable_http(exc.code) or attempt >= MAX_ATTEMPTS - 1:
                raise
            wait = _retry_delay(exc, attempt)
            if time.monotonic() + wait > deadline:
                raise BudgetExceeded(f"{tag}: 预算耗尽（HTTP {exc.code}）") from exc
            print(f"[warn] {tag} HTTP {exc.code}，等 {wait:.0f}s 重试"
                  f"（{attempt + 1}/{MAX_ATTEMPTS - 1}）", file=sys.stderr)
            time.sleep(wait)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
            if attempt >= MAX_ATTEMPTS - 1:
                raise
            wait = _retry_delay(None, attempt)
            if time.monotonic() + wait > deadline:
                raise BudgetExceeded(f"{tag}: 预算耗尽（网络异常）") from exc
            print(f"[warn] {tag} 网络异常 {type(exc).__name__}，等 {wait:.0f}s 重试"
                  f"（{attempt + 1}/{MAX_ATTEMPTS - 1}）", file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError(f"{tag} 重试耗尽: {last}")


def fetch_entry(entry: dict, limit: int = 1000, pages: int = 2,
                deadline: float | None = None, stat: dict | None = None) -> dict[int, tuple]:
    url = API.format(network=entry["network"], pool=entry["pool"], tf=entry.get("timeframe", "hour"))
    out: dict[int, tuple] = {}
    before: int | None = None
    deadline = deadline if deadline is not None else time.monotonic() + BUDGET_S
    stat = stat if stat is not None else {}
    for page in range(max(1, int(pages))):
        if page:
            time.sleep(PAGE_GAP)
        q = f"aggregate=1&limit={limit}&currency={entry.get('currency', 'usd')}"
        if before is not None:
            q += f"&before_timestamp={before}"
        data = _request_json(f"{url}?{q}", str(entry.get("id") or "?"), deadline, stat)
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


def update(entry: dict, root: Path = DATASETS, limit: int = 1000, pages: int = 2,
           deadline: float | None = None, stat: dict | None = None) -> tuple[int, int]:
    did = str(entry["id"])
    if not _ID_RE.match(did):
        raise ValueError(f"数据集名称非法: {did!r}")
    path = root / f"{did}.csv"
    fresh = fetch_entry(entry, limit=limit, pages=pages, deadline=deadline, stat=stat)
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


def write_status(root: Path, payload: dict) -> Path:
    """写本轮逐池采集状态（随 datasets 一起提交，便于远端排查）。"""
    root.mkdir(parents=True, exist_ok=True)
    path = root / STATUS_FILE
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return path


def _iso_from_ms(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main() -> int:
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    entries = list(cfg.get("datasets") or [])
    if not entries:
        print("real_data.json 没有数据集", file=sys.stderr)
        return 2
    deadline = time.monotonic() + BUDGET_S
    print(f"[start] 手工池 {len(entries)} 个；间隔 {INTERVAL}s、翻页间隔 {PAGE_GAP}s、"
          f"最多 {MAX_ATTEMPTS} 次尝试、预算 {BUDGET_S:.0f}s")
    ok = failed = 0
    failed_ids: list[str] = []
    results: list[dict] = []
    for idx, e in enumerate(entries):
        did = str(e.get("id") or "")
        stat: dict = {"attempts": 0, "http": None}
        rec: dict = {"id": did, "ok": False, "status": "failed", "attempts": 0,
                     "http": None, "error": None, "bars_added": 0, "total_rows": 0,
                     "last_bar": None}
        if time.monotonic() + INTERVAL > deadline:
            rec.update(status="skipped", error="预算耗尽，留待下一轮")
            results.append(rec)
            failed += 1
            failed_ids.append(did)
            print(f"[skip] {idx + 1}/{len(entries)} {did}: 预算耗尽", file=sys.stderr)
            continue
        # 每个池（含第一个）之前都等一个间隔，避免紧接上一阶段消耗后立刻撞限频
        time.sleep(INTERVAL)
        try:
            have = (DATASETS / f"{did}.csv").exists()
            pages = 1 if have else 2      # 已有历史只需最新一页 1000 根
            added, total = update(e, deadline=deadline, stat=stat, pages=pages)
            merged = load_existing(DATASETS / f"{did}.csv")
            rec.update(ok=True, status="ok", bars_added=added, total_rows=total,
                       last_bar=_iso_from_ms(max(merged)) if merged else None)
            ok += 1
        except BudgetExceeded as exc:
            rec.update(status="skipped", error=str(exc))
            failed += 1
            failed_ids.append(did)
            print(f"[skip] {idx + 1}/{len(entries)} {did}: {exc}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 — 流水线要把失败显性报出来
            rec.update(error=f"{type(exc).__name__}: {exc}")
            failed += 1
            failed_ids.append(did)
            print(f"[fail] {idx + 1}/{len(entries)} {did}: "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
        rec["attempts"] = stat["attempts"]
        rec["http"] = stat["http"]
        results.append(rec)
    payload = {
        "updated_at": _now_iso(),
        "kind": "manual",
        "interval_s": INTERVAL,
        "budget_s": BUDGET_S,
        "ok": ok,
        "failed": failed,
        "failed_ids": failed_ids,
        "results": results,
    }
    write_status(DATASETS, payload)
    print(f"[done] ok={ok} failed={failed}"
          + (f" failed_ids={','.join(failed_ids)}" if failed_ids else ""))
    # 只要有一个固定池没抓成就返回非零，让 Actions 显红，避免停更无声累积
    return 0 if (ok and not failed) else 1


if __name__ == "__main__":
    raise SystemExit(main())
