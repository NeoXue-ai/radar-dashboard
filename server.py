#!/usr/bin/env python3
"""Minimal zero-dependency local dashboard for trends-hotspot-radar & sitemap-monitor.

Usage:
  python3 server.py              # 启动本地看板 (http://127.0.0.1:8765)
  python3 server.py --open       # 启动并自动在浏览器打开
  python3 server.py --port 8766  # 指定端口
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from datetime import date, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
INDEX_FILE = ROOT / "index.html"
SNAPSHOT_FILE = ROOT / "data" / "snapshot.json"

SITEMAP_DIR = Path(os.environ.get("SITEMAP_DIR") or (ROOT.parent / "sitemap-monitor")).resolve()
TRENDS_DIR = Path(os.environ.get("TRENDS_DIR") or (ROOT.parent / "trends-hotspot-radar")).resolve()

SITEMAP_SITES_FILE = SITEMAP_DIR / "sites.json"
SITEMAP_DB_FILE = SITEMAP_DIR / "data" / "seen.db"

TRENDS_SEEDS_FILE = TRENDS_DIR / "seeds.txt"
TRENDS_PROXIES_FILE = TRENDS_DIR / "proxies.txt"
TRENDS_OUTPUT_DIR = TRENDS_DIR / "output"
TRENDS_DEBUG_FILE = TRENDS_OUTPUT_DIR / "latest_debug.json"
TRENDS_CSV_FILE = TRENDS_OUTPUT_DIR / "latest.csv"
TRENDS_STATE_FILE = TRENDS_OUTPUT_DIR / "state.json"
TRENDS_HISTORY_FILE = TRENDS_OUTPUT_DIR / "seen_history.json"

SNAPSHOT_RE = re.compile(r"^hotspots-(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})\.csv$")


# ── Helpers ────────────────────────────────────────────────────────────────


def _read_json_safe(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _sitemap_domain(url: str) -> str:
    host = (urllib.parse.urlparse(url).netloc or "").lower()
    return host[4:] if host.startswith("www.") else host


def _url_to_keyword(url: str) -> str:
    path = urllib.parse.urlparse(url).path.rstrip("/")
    slug = path.rsplit("/", 1)[-1] if path else ""
    slug = re.sub(r"\.(?:html?|php|aspx?)$", "", slug, flags=re.I)
    return re.sub(r"[-_]+", " ", slug).strip() or url


def _sitemap_trends_link(url: str) -> str:
    kw = _url_to_keyword(url)
    return "https://trends.google.com/trends/explore?date=now+7-d&q=" + urllib.parse.quote_plus(kw)


def _trends_compare_url(term: str, benchmark: str, geo: str, timeframe: str) -> str:
    q = term if term.lower() == benchmark.lower() else f"{term},{benchmark}"
    params = {"date": timeframe, "q": q}
    if geo.upper() != "GLOBAL":
        params["geo"] = geo.upper()
    return "https://trends.google.com/explore?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


def _trends_90d_url(term: str, geo: str) -> str:
    params = {"date": "today 3-m", "q": term}
    if geo.upper() != "GLOBAL":
        params["geo"] = geo.upper()
    return "https://trends.google.com/explore?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


def _google_search_url(term: str) -> str:
    return "https://www.google.com/search?" + urllib.parse.urlencode({"q": term}, quote_via=urllib.parse.quote)


def _format_generated_at(raw: str) -> str:
    if not raw:
        return ""
    for fmt in ("%Y%m%d-%H%M%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            continue
    return raw


def _date_from_ts(raw: str) -> str:
    if not raw:
        return ""
    m = re.match(r"^(\d{4})(\d{2})(\d{2})-", raw)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m2 = re.match(r"^(\d{4}-\d{2}-\d{2})", raw)
    return m2.group(1) if m2 else ""


def _count_seeds(path: Path) -> int:
    if not path.exists():
        return 0
    seen: set[str] = set()
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.split("#", 1)[0].strip().lower()
            if s:
                seen.add(s)
    except OSError:
        return 0
    return len(seen)


def _count_proxies_info(path: Path) -> tuple[int, int]:
    """Return `(total_entries, subscription_count)` from `proxies.txt`."""
    if not path.exists():
        return (0, 0)
    seen: set[str] = set()
    subs = 0
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.split("#", 1)[0].strip()
            if not s or s in seen:
                continue
            seen.add(s)
            low = s.lower()
            if low.startswith("sub:"):
                subs += 1
            elif low.startswith("http://") or low.startswith("https://"):
                parsed = urllib.parse.urlsplit(s)
                if (parsed.path and parsed.path != "/") or bool(parsed.query):
                    subs += 1
    except OSError:
        return (0, 0)
    return (len(seen), subs)


def _count_proxies(path: Path) -> int:
    return _count_proxies_info(path)[0]


def _load_sites_config() -> list[dict[str, Any]]:
    raw = _read_json_safe(SITEMAP_SITES_FILE)
    if not isinstance(raw, list):
        return []
    items: list[dict[str, Any]] = []
    for entry in raw:
        if isinstance(entry, str):
            url = entry.strip()
            if not url:
                continue
            items.append(
                {
                    "sitemap": url,
                    "name": _sitemap_domain(url),
                    "enabled": True,
                    "shard_match": "",
                    "include_path": "",
                    "exclude_path": "",
                }
            )
        elif isinstance(entry, dict):
            url = str(entry.get("sitemap") or "").strip()
            if not url:
                continue
            items.append(
                {
                    "sitemap": url,
                    "name": str(entry.get("name") or _sitemap_domain(url)).strip(),
                    "enabled": bool(entry.get("enabled", True)),
                    "shard_match": str(entry.get("shard_match") or "").strip(),
                    "include_path": str(entry.get("include_path") or "").strip(),
                    "exclude_path": str(entry.get("exclude_path") or "").strip(),
                }
            )
    return items


def _save_sites_config(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        raise ValueError("sites 必须是数组")
    serialized: list[Any] = []
    normalized: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for idx, raw in enumerate(items, 1):
        if isinstance(raw, str):
            raw = {"sitemap": raw}
        if not isinstance(raw, dict):
            raise ValueError(f"第 {idx} 项格式无效")

        url = str(raw.get("sitemap") or "").strip()
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"第 {idx} 项 Sitemap URL 无效：{url or '空'}")
        if url in seen_urls:
            raise ValueError(f"存在重复的 Sitemap URL：{url}")
        seen_urls.add(url)

        enabled = bool(raw.get("enabled", True))
        custom_name = str(raw.get("name") or "").strip()
        default_name = _sitemap_domain(url)
        shard_match = str(raw.get("shard_match") or "").strip()
        include_path = str(raw.get("include_path") or "").strip()
        exclude_path = str(raw.get("exclude_path") or "").strip()

        for field_name, pattern in (
            ("shard_match", shard_match),
            ("include_path", include_path),
            ("exclude_path", exclude_path),
        ):
            if pattern:
                try:
                    re.compile(pattern)
                except re.error as exc:
                    raise ValueError(f"{default_name} 的 {field_name} 正则无效：{exc}") from exc

        has_extra = (
            not enabled
            or bool(shard_match)
            or bool(include_path)
            or bool(exclude_path)
            or (bool(custom_name) and custom_name != default_name)
        )
        if not has_extra:
            serialized.append(url)
        else:
            obj: dict[str, Any] = {"sitemap": url}
            if custom_name and custom_name != default_name:
                obj["name"] = custom_name
            if shard_match:
                obj["shard_match"] = shard_match
            if include_path:
                obj["include_path"] = include_path
            if exclude_path:
                obj["exclude_path"] = exclude_path
            if not enabled:
                obj["enabled"] = False
            serialized.append(obj)

        normalized.append(
            {
                "sitemap": url,
                "name": custom_name or default_name,
                "enabled": enabled,
                "shard_match": shard_match,
                "include_path": include_path,
                "exclude_path": exclude_path,
            }
        )

    _atomic_write_text(SITEMAP_SITES_FILE, json.dumps(serialized, ensure_ascii=False, indent=2) + "\n")
    return normalized


# ── Trends Daily Snapshots & Data Loader ───────────────────────────────────


def _parse_trends_csv(csv_path: Path, default_benchmark: str = "gpts", geo: str = "GLOBAL", timeframe: str = "now 7-d") -> tuple[list[dict[str, Any]], str]:
    """Parse a hotspots-*.csv or latest.csv file into normalized winner dicts + detected benchmark."""
    winners: list[dict[str, Any]] = []
    detected_bench = default_benchmark
    try:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            headers = reader.fieldnames or []
            for h in headers:
                m = re.match(r"^近24h相对(.+)倍数$", h)
                if m:
                    detected_bench = m.group(1)
                    break

            for row in reader:
                term = (row.get("入库词") or "").strip()
                if not term:
                    continue
                aliases = [a.strip() for a in (row.get("合并变体") or "").split(",") if a.strip()]
                status_text = (row.get("发现状态") or "").strip()
                m_days = re.search(r"第(\d+)天", status_text)
                seen_days = int(m_days.group(1)) if m_days else 1
                is_new = ("新发现" in status_text) or seen_days <= 1
                is_rising = "仍在涨" in status_text

                type_raw = (row.get("90天属性") or "").strip()
                if "新" in type_raw:
                    hotspot_type = "new"
                elif "常青" in type_raw:
                    hotspot_type = "evergreen"
                else:
                    hotspot_type = "unknown"

                ret_str = (row.get("未回落留存%") or "0").strip().rstrip("%")
                hit_parts = (row.get("抽样命中") or "0/0").split("/")
                ratio_24h = 0.0
                ratio_7d = 0.0
                for k, v in row.items():
                    if not k:
                        continue
                    if k.startswith("近24h相对"):
                        try:
                            ratio_24h = float(v or 0)
                        except ValueError:
                            ratio_24h = 0.0
                    elif k.startswith("7天均量相对"):
                        try:
                            ratio_7d = float(v or 0)
                        except ValueError:
                            ratio_7d = 0.0

                try:
                    lift = float(row.get("90天抬升倍数") or 0)
                except ValueError:
                    lift = 0.0
                try:
                    retention = float(ret_str or 0) / 100.0
                except ValueError:
                    retention = 0.0

                winners.append(
                    {
                        "term": term,
                        "aliases": aliases,
                        "discovery_status": status_text,
                        "status_kind": "new" if is_new else ("rising" if is_rising else "returning"),
                        "first_seen": (row.get("首次发现日") or "").strip(),
                        "seen_days_count": seen_days,
                        "hotspot_type": hotspot_type,
                        "baseline_lift": lift,
                        "match_stage": "direct" if "原词" in (row.get("命中阶段") or "") else "base_term",
                        "origin_query": (row.get("来源Rising原词") or term).strip(),
                        "seed": (row.get("所属词根") or "").strip(),
                        "ratio_recent": ratio_24h,
                        "ratio_avg": ratio_7d,
                        "retention": retention,
                        "score_label": (row.get("Rising幅度") or "").strip(),
                        "samples_hit": int(hit_parts[0]) if hit_parts and hit_parts[0].strip().isdigit() else 0,
                        "samples_total": int(hit_parts[1]) if len(hit_parts) > 1 and hit_parts[1].strip().isdigit() else 0,
                        "benchmark": detected_bench,
                        "trends_url": (row.get("Google Trends对比链接") or "").strip()
                        or _trends_compare_url(term, detected_bench, geo, timeframe),
                        "trends_90d_url": (row.get("90天曲线链接") or "").strip()
                        or _trends_90d_url(term, geo),
                        "google_url": (row.get("Google搜索链接") or "").strip() or _google_search_url(term),
                    }
                )
    except OSError:
        return [], detected_bench
    return winners, detected_bench


def _normalize_debug_winners(
    winners_raw: list[dict[str, Any]], *, benchmark: str, geo: str, timeframe: str
) -> list[dict[str, Any]]:
    winners: list[dict[str, Any]] = []
    for w in winners_raw:
        if not isinstance(w, dict):
            continue
        term = str(w.get("term") or "").strip()
        if not term:
            continue
        b = str(w.get("benchmark") or benchmark)
        status_text = str(w.get("discovery_status") or "")
        seen_days = int(w.get("seen_days_count") or 1)
        is_new = ("新发现" in status_text) or seen_days <= 1
        is_rising = "仍在涨" in status_text
        winners.append(
            {
                "term": term,
                "aliases": [str(a) for a in (w.get("aliases") or []) if str(a).strip()],
                "discovery_status": status_text,
                "status_kind": "new" if is_new else ("rising" if is_rising else "returning"),
                "first_seen": str(w.get("first_seen") or ""),
                "seen_days_count": seen_days,
                "hotspot_type": str(w.get("hotspot_type") or "unknown"),
                "baseline_lift": float(w.get("baseline_lift") or 0.0),
                "match_stage": str(w.get("match_stage") or "direct"),
                "origin_query": str(w.get("origin_query") or term),
                "seed": str(w.get("seed") or ""),
                "ratio_recent": float(w.get("ratio_recent") or 0.0),
                "ratio_avg": float(w.get("ratio_avg") or 0.0),
                "retention": float(w.get("retention") or 0.0),
                "score_label": str(w.get("score_label") or ""),
                "samples_hit": int(w.get("samples_hit") or 0),
                "samples_total": int(w.get("samples_total") or 0),
                "benchmark": b,
                "trends_url": _trends_compare_url(term, b, geo, timeframe),
                "trends_90d_url": _trends_90d_url(term, geo),
                "google_url": _google_search_url(term),
            }
        )
    return winners


def _count_csv_rows(path: Path) -> int:
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            next(reader, None)  # skip header
            return sum(1 for row in reader if row and row[0].strip())
    except OSError:
        return 0


def _scan_daily_snapshots() -> dict[str, dict[str, Any]]:
    """Group output/hotspots-YYYYMMDD-HHMMSS.csv by day (YYYY-MM-DD), keeping the latest run per day."""
    by_day: dict[str, dict[str, Any]] = {}
    if not TRENDS_OUTPUT_DIR.exists():
        return by_day
    for p in TRENDS_OUTPUT_DIR.glob("hotspots-*.csv"):
        m = SNAPSHOT_RE.match(p.name)
        if not m:
            continue
        day_str = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        ts_key = f"{m.group(1)}{m.group(2)}{m.group(3)}-{m.group(4)}{m.group(5)}{m.group(6)}"
        updated_str = f"{day_str} {m.group(4)}:{m.group(5)}"
        prev = by_day.get(day_str)
        if prev is None or ts_key > prev["ts_key"]:
            by_day[day_str] = {
                "date": day_str,
                "ts_key": ts_key,
                "updated_at": updated_str,
                "path": p,
                "runs_count": (prev["runs_count"] + 1) if prev else 1,
            }
        else:
            prev["runs_count"] += 1
    return by_day


def load_trends_data(selected_date: str = "") -> dict[str, Any]:
    debug_data = _read_json_safe(TRENDS_DEBUG_FILE)
    state_data = _read_json_safe(TRENDS_STATE_FILE)
    history_data = _read_json_safe(TRENDS_HISTORY_FILE)

    geo = "GLOBAL"
    timeframe = "now 7-d"
    benchmark = "gpts"
    incomplete = False
    candidates_count = 0
    evergreen_filtered = 0
    debug_ts = ""
    debug_day = ""

    if isinstance(debug_data, dict):
        geo = str(debug_data.get("geo") or "GLOBAL")
        timeframe = str(debug_data.get("timeframe") or "now 7-d")
        benchmark = str(debug_data.get("benchmark") or "gpts")
        incomplete = bool(debug_data.get("incomplete"))
        debug_ts = str(debug_data.get("generated_at") or "")
        debug_day = _date_from_ts(debug_ts)

    daily_map = _scan_daily_snapshots()

    # Ensure debug_day is represented even if CSV wasn't written yet
    if debug_day and debug_day not in daily_map:
        daily_map[debug_day] = {
            "date": debug_day,
            "ts_key": debug_ts,
            "updated_at": _format_generated_at(debug_ts),
            "path": None,
            "runs_count": 1,
        }

    sorted_days = sorted(daily_map.keys(), reverse=True)
    latest_day = sorted_days[0] if sorted_days else ""

    dates_meta: list[dict[str, Any]] = []
    for d in sorted_days:
        info = daily_map[d]
        use_debug = bool(
            isinstance(debug_data, dict)
            and d == debug_day
            and (info["path"] is None or debug_ts >= info["ts_key"])
        )
        cnt = int(debug_data.get("winners_count") or len(debug_data.get("winners") or [])) if use_debug else (
            _count_csv_rows(info["path"]) if info["path"] else 0
        )
        dates_meta.append(
            {
                "date": d,
                "updated_at": _format_generated_at(debug_ts) if use_debug else info["updated_at"],
                "count": cnt,
                "runs_count": info["runs_count"],
                "is_latest": d == latest_day,
            }
        )

    req_date = selected_date.strip()
    active_date = req_date if (req_date and req_date in daily_map) else latest_day
    is_latest_view = (active_date == latest_day) if active_date else True

    winners: list[dict[str, Any]] = []
    generated_at = ""

    if active_date:
        info = daily_map[active_date]
        use_debug = bool(
            isinstance(debug_data, dict)
            and active_date == debug_day
            and (info["path"] is None or debug_ts >= info["ts_key"])
        )
        if use_debug and isinstance(debug_data, dict):
            generated_at = _format_generated_at(debug_ts)
            winners = _normalize_debug_winners(
                list(debug_data.get("winners") or []),
                benchmark=benchmark,
                geo=geo,
                timeframe=timeframe,
            )
            candidates_count = int(debug_data.get("candidates_count") or 0)
            all_dbg = debug_data.get("all_candidates_debug") or []
            evergreen_filtered = sum(1 for d in all_dbg if isinstance(d, dict) and d.get("filtered_evergreen"))
        elif info["path"] is not None:
            generated_at = info["updated_at"]
            winners, benchmark = _parse_trends_csv(
                info["path"], default_benchmark=benchmark, geo=geo, timeframe=timeframe
            )
    elif TRENDS_CSV_FILE.exists():
        winners, benchmark = _parse_trends_csv(TRENDS_CSV_FILE, default_benchmark=benchmark, geo=geo, timeframe=timeframe)
        generated_at = datetime.fromtimestamp(TRENDS_CSV_FILE.stat().st_mtime).strftime("%Y-%m-%d %H:%M")

    # Saved state.json progress (useful for resume banner even when interrupted mid-run)
    state_progress = {
        "completed_seeds": 0,
        "total_seeds": 0,
        "draws_done": 0,
        "draws_total": 0,
        "bench_cached": 0,
        "newness_cached": 0,
        "percent_hint": 0,
    }
    state_incomplete = incomplete
    if isinstance(state_data, dict):
        seeds_list = state_data.get("seeds") or []
        seed_runs = state_data.get("seed_runs") or {}
        samples_n = max(1, int(state_data.get("samples") or 3))
        comp = len(state_data.get("completed_seeds") or [])
        tot = len(seeds_list)
        draws_done = sum(len(v) for v in seed_runs.values() if isinstance(v, list)) if isinstance(seed_runs, dict) else 0
        draws_total = tot * samples_n
        bench_c = len(state_data.get("bench_cache") or {})
        new_c = len(state_data.get("newness_cache") or {})
        state_progress["completed_seeds"] = comp
        state_progress["total_seeds"] = tot
        state_progress["draws_done"] = draws_done
        state_progress["draws_total"] = draws_total
        state_progress["bench_cached"] = bench_c
        state_progress["newness_cached"] = new_c
        if tot > 0:
            if comp < tot:
                frac = (draws_done / draws_total) if draws_total > 0 else (comp / tot)
                state_progress["percent_hint"] = max(2, min(44, int(3 + frac * 42)))
            elif new_c > 0:
                state_progress["percent_hint"] = 90
            elif bench_c > 0:
                state_progress["percent_hint"] = 65
            else:
                state_progress["percent_hint"] = 45
        # KeyboardInterrupt during Phase 1/2 saves state.json without setting "incomplete" key
        if "incomplete" in state_data:
            state_incomplete = bool(state_data.get("incomplete"))
        elif tot > 0:
            state_incomplete = True
        if tot > 0 and comp < tot:
            state_incomplete = True

    new_count = sum(1 for w in winners if w["status_kind"] == "new")
    rising_count = sum(1 for w in winners if w["status_kind"] == "rising")

    proxies_total, proxies_subs = _count_proxies_info(TRENDS_PROXIES_FILE)

    return {
        "exists": TRENDS_DIR.exists(),
        "selected_date": active_date,
        "latest_date": latest_day,
        "is_latest": is_latest_view,
        "dates": dates_meta,
        "generated_at": generated_at,
        "geo": geo,
        "timeframe": timeframe,
        "benchmark": benchmark,
        "incomplete": state_incomplete,
        "can_resume": TRENDS_STATE_FILE.exists() and state_incomplete,
        "state_progress": state_progress,
        "seeds_count": _count_seeds(TRENDS_SEEDS_FILE),
        "proxies_count": proxies_total,
        "proxies_sub_count": proxies_subs,
        "history_count": len(history_data) if isinstance(history_data, dict) else 0,
        "winners_count": len(winners),
        "new_count": new_count,
        "rising_count": rising_count,
        "candidates_count": candidates_count,
        "evergreen_filtered": evergreen_filtered,
        "winners": winners,
    }


def load_sitemap_data(days: int = 7) -> dict[str, Any]:
    sites_cfg = _load_sites_config()
    enabled_sites = [s for s in sites_cfg if s["enabled"]]

    rows: list[dict[str, Any]] = []
    stats: list[dict[str, Any]] = []
    total_seen = 0
    total_new_in_window = 0
    last_run = ""

    if SITEMAP_DB_FILE.exists():
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{SITEMAP_DB_FILE}?mode=ro", uri=True, timeout=5.0)
            total_seen = int(conn.execute("SELECT COUNT(*) FROM seen_urls").fetchone()[0])

            if days > 0:
                cutoff = (date.today() - timedelta(days=days - 1)).isoformat()
                total_new_in_window = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM seen_urls WHERE is_baseline = 0 AND first_seen >= ?",
                        (cutoff,),
                    ).fetchone()[0]
                )
                cur = conn.execute(
                    "SELECT site, url, first_seen FROM seen_urls "
                    "WHERE is_baseline = 0 AND first_seen >= ? "
                    "ORDER BY first_seen DESC, site ASC, url ASC LIMIT 2000",
                    (cutoff,),
                )
            else:
                total_new_in_window = int(
                    conn.execute("SELECT COUNT(*) FROM seen_urls WHERE is_baseline = 0").fetchone()[0]
                )
                cur = conn.execute(
                    "SELECT site, url, first_seen FROM seen_urls "
                    "WHERE is_baseline = 0 "
                    "ORDER BY first_seen DESC, site ASC, url ASC LIMIT 2000"
                )

            for site, url, first_seen in cur.fetchall():
                rows.append(
                    {
                        "site": site,
                        "url": url,
                        "kw": _url_to_keyword(url),
                        "date": first_seen,
                        "trends_url": _sitemap_trends_link(url),
                    }
                )

            for site, last_count, last_new, status, last_error, run_at in conn.execute(
                "SELECT site, last_count, last_new, status, last_error, last_run FROM site_stats ORDER BY site ASC"
            ).fetchall():
                formatted_run = _format_generated_at(str(run_at or ""))
                if formatted_run > last_run:
                    last_run = formatted_run
                stats.append(
                    {
                        "site": site,
                        "count": int(last_count or 0),
                        "new": int(last_new or 0),
                        "status": str(status or "ok"),
                        "error": str(last_error or ""),
                        "last_run": formatted_run,
                    }
                )
        except sqlite3.Error:
            pass
        finally:
            if conn is not None:
                conn.close()

    ok_sites = sum(1 for s in stats if s["status"] == "ok")
    err_sites = sum(1 for s in stats if s["status"] != "ok")

    return {
        "exists": SITEMAP_DIR.exists(),
        "days": days,
        "last_run": last_run,
        "sites_count": len(enabled_sites),
        "sites_total_configured": len(sites_cfg),
        "ok_sites": ok_sites,
        "err_sites": err_sites,
        "total_seen": total_seen,
        "new_count": total_new_in_window,
        "truncated": total_new_in_window > len(rows),
        "rows": rows,
        "stats": stats,
    }


def export_snapshot(out_path: Path = SNAPSHOT_FILE) -> dict[str, Any]:
    """Export all daily Trends snapshots, Sitemap new URLs/stats, and public configs to a static JSON file."""
    base_trends = load_trends_data()
    by_date: dict[str, Any] = {}
    for d_info in base_trends.get("dates") or []:
        day = d_info["date"]
        day_data = load_trends_data(selected_date=day)
        by_date[day] = {
            "generated_at": day_data.get("generated_at") or d_info.get("updated_at") or "",
            "benchmark": day_data.get("benchmark") or base_trends.get("benchmark") or "gpts",
            "winners": day_data.get("winners") or [],
            "new_count": day_data.get("new_count") or 0,
            "rising_count": day_data.get("rising_count") or 0,
            "evergreen_filtered": day_data.get("evergreen_filtered") or 0,
        }

    sitemap_all = load_sitemap_data(days=0)
    seeds_text = TRENDS_SEEDS_FILE.read_text(encoding="utf-8") if TRENDS_SEEDS_FILE.exists() else ""

    snapshot: dict[str, Any] = {
        "mode": "static",
        "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "trends": {
            "latest_date": base_trends.get("latest_date") or "",
            "dates": base_trends.get("dates") or [],
            "geo": base_trends.get("geo") or "GLOBAL",
            "timeframe": base_trends.get("timeframe") or "now 7-d",
            "benchmark": base_trends.get("benchmark") or "gpts",
            "seeds_count": base_trends.get("seeds_count") or 0,
            "history_count": base_trends.get("history_count") or 0,
            "by_date": by_date,
        },
        "sitemap": {
            "last_run": sitemap_all.get("last_run") or "",
            "sites_count": sitemap_all.get("sites_count") or 0,
            "sites_total_configured": sitemap_all.get("sites_total_configured") or 0,
            "ok_sites": sitemap_all.get("ok_sites") or 0,
            "err_sites": sitemap_all.get("err_sites") or 0,
            "total_seen": sitemap_all.get("total_seen") or 0,
            "rows": sitemap_all.get("rows") or [],
            "stats": sitemap_all.get("stats") or [],
        },
        "config": {
            "seeds_text": seeds_text,
            "sites": _load_sites_config(),
        },
    }
    _atomic_write_text(out_path, json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
    return snapshot


# ── Real-Time Progress Parsers (structured state only, no log viewer) ──────


class _TrendsProgressParser:
    """Parse detector.py / run.py stdout lines into a clean 0..100% structured progress state."""

    def __init__(self, *, resume: bool = False) -> None:
        self.draws_total = 3
        self.draw_idx = 1
        self.groups_total = 1
        self.group_idx = 0
        self.group_done = 0
        self.batch_done = 0
        self.p4_total = 0
        self.p4_done = 0
        self.state: dict[str, Any] = {
            "phase": 0,
            "phase_total": 4,
            "phase_label": "加载断点" if resume else "启动中",
            "detail": "",
            "percent": 1,
            "warning": "",
        }

    def feed(self, line: str) -> None:
        st = self.state

        if "正在拉取订阅" in line:
            st["phase_label"] = "拉取订阅"
            st["detail"] = "正在下载节点列表"
            return

        m = re.search(r"已解析\s*(\d+)\s*个节点，正在并发测速\s*(\d+)\s*个", line)
        if m:
            st["phase_label"] = "测速节点"
            st["detail"] = f"{m.group(1)} 节点 · 测速 {m.group(2)}"
            return

        m = re.search(r"测速可用\s*(\d+)\s*个节点，已分配\s*(\d+)\s*路并发", line)
        if m:
            st["phase_label"] = "节点就绪"
            st["detail"] = f"{m.group(2)} 路并发（可用 {m.group(1)}）"
            st["percent"] = max(st["percent"], 2)
            return

        m = re.search(r"已加载断点状态：已完成词根\s*(\d+)/(\d+)", line)
        if m:
            done, tot = int(m.group(1)), max(int(m.group(2)), 1)
            st["phase"] = 1
            st["phase_label"] = "抽样词根"
            st["detail"] = f"词根 {done}/{tot}"
            st["percent"] = max(st["percent"], min(45, int(3 + (done / tot) * 42)))
            return

        m = re.search(r"开始全局分阶段热点扫描：(\d+)\s*个词根.*每词根抽\s*(\d+)\s*次", line)
        if m:
            self.draws_total = max(int(m.group(2)), 1)
            st["phase"] = 1
            st["phase_label"] = "抽样词根"
            st["detail"] = f"{m.group(1)} 词根 · {self.draws_total} 轮"
            st["percent"] = max(st["percent"], 2)
            return

        if "=== 阶段 1/4" in line:
            st["phase"] = 1
            st["phase_label"] = "抽样词根"
            st["percent"] = max(st["percent"], 3)
            st["warning"] = ""
            return

        m = re.search(r"第\s*(\d+)/(\d+)\s*轮抽样（(\d+)\s*个词根，打包为\s*(\d+)\s*组", line)
        if m:
            self.draw_idx = int(m.group(1))
            self.draws_total = max(int(m.group(2)), 1)
            self.groups_total = max(int(m.group(4)), 1)
            self.group_idx = 0
            self.group_done = 0
            st["phase"] = 1
            st["detail"] = f"第 {self.draw_idx}/{self.draws_total} 轮 · {self.groups_total} 组"
            return

        m = re.search(r"\[第(\d+)抽\s*·\s*组\s*(\d+)/(\d+)\]\s*(.+)", line)
        if m:
            self.draw_idx = int(m.group(1))
            self.group_idx = max(self.group_idx, int(m.group(2)))
            self.groups_total = max(int(m.group(3)), 1)
            terms = m.group(4).strip()
            done_ref = max(self.group_done, self.group_idx - 0.5)
            frac = ((self.draw_idx - 1) + min(done_ref, self.groups_total) / self.groups_total) / max(self.draws_total, 1)
            st["phase"] = 1
            st["phase_label"] = "抽样词根"
            st["percent"] = max(st["percent"], min(44, int(3 + frac * 42)))
            st["detail"] = f"{self.draw_idx}/{self.draws_total}轮 · {self.group_done}/{self.groups_total}组 · {terms[:48]}"
            return

        if st["phase"] == 1 and "↳ " in line:
            self.group_done = min(self.groups_total, self.group_done + 1)
            frac = ((self.draw_idx - 1) + self.group_done / max(self.groups_total, 1)) / max(self.draws_total, 1)
            st["percent"] = max(st["percent"], min(45, int(3 + frac * 42)))
            st["detail"] = f"{self.draw_idx}/{self.draws_total}轮 · {self.group_done}/{self.groups_total}组"
            st["warning"] = ""
            return

        m = re.search(r"\[(\d+)/(\d+)\]\s*词根\s*`([^`]+)`", line)
        if m and st["phase"] <= 1:
            idx, tot, seed = int(m.group(1)), max(int(m.group(2)), 1), m.group(3)
            st["phase"] = 1
            st["phase_label"] = "抽样词根"
            st["percent"] = max(st["percent"], min(44, int(3 + (idx / tot) * 42)))
            st["detail"] = f"{idx}/{tot} · {seed}"
            return

        m = re.search(r"=== 阶段 2/4：.*得\s*(\d+)\s*个候选词（待比\s*(\d+)\s*个）", line)
        if m:
            self.batch_done = 0
            st["phase"] = 2
            st["phase_label"] = "原词对比"
            st["percent"] = max(st["percent"], 46)
            st["detail"] = f"待比 {m.group(2)} 词"
            st["warning"] = ""
            return

        if "=== 阶段 3/4" in line:
            self.batch_done = 0
            st["phase"] = 3
            st["warning"] = ""
            if "无需去词根" in line:
                st["phase_label"] = "去词根对比"
                st["percent"] = max(st["percent"], 88)
                st["detail"] = "跳过"
            else:
                m3 = re.search(r"得\s*(\d+)\s*个本词（待比\s*(\d+)\s*个）", line)
                st["phase_label"] = "去词根对比"
                st["percent"] = max(st["percent"], 72)
                st["detail"] = f"待比 {m3.group(2)} 词" if m3 else ""
            return

        m = re.search(r"·\s*(拆批|刻度重测)?第\s*(\d+)/(\d+)\s*批（\d+\s*词 vs\s*`[^`]+`）：(.+)", line)
        if m and st["phase"] in (2, 3):
            sub_kind = m.group(1) or ""
            b_idx, b_tot = int(m.group(2)), max(int(m.group(3)), 1)
            terms = m.group(4).strip()
            if not sub_kind:
                self.batch_done = min(b_tot, self.batch_done + 1)
                if st["phase"] == 2:
                    st["percent"] = max(st["percent"], min(71, int(46 + (self.batch_done / b_tot) * 25)))
                else:
                    st["percent"] = max(st["percent"], min(87, int(72 + (self.batch_done / b_tot) * 15)))
            prefix = f"{sub_kind} " if sub_kind else ""
            shown_idx = self.batch_done if not sub_kind else b_idx
            st["detail"] = f"{prefix}{shown_idx}/{b_tot}批 · {terms[:48]}"
            st["warning"] = ""
            return

        m = re.search(r"=== 阶段 4/4：对\s*(\d+)\s*个达标词查 90 天基线", line)
        if m:
            self.p4_total = max(int(m.group(1)), 1)
            self.p4_done = 0
            st["phase"] = 4
            st["phase_label"] = "90天核验"
            st["percent"] = max(st["percent"], 88)
            st["detail"] = f"0/{self.p4_total}"
            st["warning"] = ""
            return

        if st["phase"] == 4:
            m4 = re.search(r"(?:过滤常青老词|标注常青老词|确认新热点|90天数据不足，暂保留)\]\s*(.+?)(?:\s*→|$)", line)
            if m4:
                self.p4_done += 1
                st["percent"] = max(st["percent"], min(99, int(88 + (self.p4_done / max(self.p4_total, 1)) * 11)))
                st["detail"] = f"{self.p4_done}/{self.p4_total} · {m4.group(1).strip()[:48]}"
                st["warning"] = ""
                return
            m4w = re.search(r"`([^`]+)`\s*90天", line)
            if m4w:
                self.p4_done += 1
                st["percent"] = max(st["percent"], min(99, int(88 + (self.p4_done / max(self.p4_total, 1)) * 11)))
                st["detail"] = f"{self.p4_done}/{self.p4_total} · {m4w.group(1).strip()[:48]}"

        # Live soft-limit / fallback / captcha notices
        if "⛔" in line:
            st["warning"] = line.split("⛔", 1)[1].strip()[:80]
        elif "软限流" in line or "HTTP 429" in line or "429" in line:
            st["warning"] = "限流重试中"
        elif "旧版" in line and "兜底" in line:
            st["warning"] = "已切兜底池"


class _SitemapProgressParser:
    def __init__(self) -> None:
        self.total = 0
        self.done = 0
        self.state: dict[str, Any] = {
            "phase": 1,
            "phase_total": 1,
            "phase_label": "拉取中",
            "detail": "",
            "percent": 5,
            "warning": "",
        }

    def feed(self, line: str) -> None:
        st = self.state
        m = re.search(r"开始拉取\s*(\d+)\s*个站点", line)
        if m:
            self.total = max(int(m.group(1)), 1)
            self.done = 0
            st["detail"] = f"0/{self.total}"
            st["percent"] = 10
            return
        m = re.match(r"^\s*([✓❌🚨])\s+(\S+)", line)
        if m:
            self.done += 1
            site = m.group(2)
            st["percent"] = min(98, int(10 + (self.done / max(self.total, 1)) * 88))
            st["detail"] = f"{self.done}/{max(self.total, self.done)} · {site}"
            if m.group(1) != "✓":
                st["warning"] = f"{site} 异常"


# ── Background Job Manager (progress state only, no log viewer) ────────────


class JobManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {
            "sitemap": self._empty_state(),
            "trends": self._empty_state(),
        }
        self._procs: dict[str, subprocess.Popen[str] | None] = {
            "sitemap": None,
            "trends": None,
        }

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "running": False,
            "mode": "",
            "started_at": "",
            "started_at_ts": None,
            "finished_at": "",
            "exit_code": None,
            "error": "",
            "progress": None,
        }

    @staticmethod
    def _build_env() -> dict[str, str]:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        extra_bins = [
            str(Path.home() / ".local" / "bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
        ]
        cur_path = env.get("PATH", "")
        parts = [p for p in cur_path.split(os.pathsep) if p]
        for b in reversed(extra_bins):
            if b not in parts and Path(b).exists():
                parts.insert(0, b)
        env["PATH"] = os.pathsep.join(parts)
        return env

    def start(self, name: str, *, resume: bool = False) -> tuple[bool, str]:
        if name not in self._jobs:
            return False, f"未知任务：{name}"

        if name == "sitemap":
            cwd = SITEMAP_DIR
            script = SITEMAP_DIR / "monitor.py"
            cmd = [sys.executable, str(script)]
            mode = "run"
            parser: Any = _SitemapProgressParser()
        else:
            cwd = TRENDS_DIR
            script = TRENDS_DIR / "run.py"
            cmd = [sys.executable, str(script)]
            if resume:
                cmd.append("--resume")
            mode = "resume" if resume else "run"
            parser = _TrendsProgressParser(resume=resume)

        if not script.exists():
            return False, f"未找到脚本：{script}"

        with self._lock:
            if self._jobs[name]["running"]:
                return False, "任务正在运行中"

            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                env=self._build_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self._procs[name] = proc
            self._jobs[name] = {
                "running": True,
                "mode": mode,
                "started_at": datetime.now().strftime("%H:%M:%S"),
                "started_at_ts": time.time(),
                "finished_at": "",
                "exit_code": None,
                "error": "",
                "progress": dict(parser.state),
            }

        t = threading.Thread(target=self._watch, args=(name, proc, parser), daemon=True)
        t.start()
        return True, "ok"

    def _watch(self, name: str, proc: subprocess.Popen[str], parser: Any) -> None:
        last_line = ""
        try:
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    last_line = line
                    parser.feed(line)
                    with self._lock:
                        self._jobs[name]["progress"] = dict(parser.state)
        finally:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            code = proc.wait()
            with self._lock:
                st = self._jobs[name]
                st["running"] = False
                st["finished_at"] = datetime.now().strftime("%H:%M:%S")
                st["exit_code"] = code
                prog = dict(st.get("progress") or {})
                if code == 0:
                    paused = False
                    if name == "trends":
                        sd = _read_json_safe(TRENDS_STATE_FILE)
                        paused = bool(isinstance(sd, dict) and sd.get("incomplete"))
                    if paused:
                        prog["phase_label"] = "已暂停"
                    else:
                        prog["phase"] = prog.get("phase_total", 1) + 1
                        prog["phase_label"] = "已完成"
                        prog["percent"] = 100
                        prog["detail"] = ""
                        prog["warning"] = ""
                elif code in (-signal.SIGINT, 130):
                    prog["phase_label"] = "已停止"
                    prog["detail"] = ""
                else:
                    st["error"] = last_line[:120] or f"退出码 {code}"
                    prog["phase_label"] = "扫描失败"
                    prog["warning"] = st["error"]
                st["progress"] = prog
                self._procs[name] = None

    def stop(self, name: str) -> tuple[bool, str]:
        if name not in self._jobs:
            return False, f"未知任务：{name}"
        with self._lock:
            proc = self._procs.get(name)
            if proc is None or proc.poll() is not None:
                return False, "任务未在运行"
        try:
            proc.send_signal(signal.SIGINT)
        except OSError:
            pass

        def _force_if_needed() -> None:
            try:
                proc.wait(timeout=6.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.terminate()
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

        threading.Thread(target=_force_if_needed, daemon=True).start()
        return True, "已发送停止信号"

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            out: dict[str, dict[str, Any]] = {}
            for k, v in self._jobs.items():
                copy_v = dict(v)
                if copy_v.get("progress") is not None:
                    copy_v["progress"] = dict(copy_v["progress"])
                out[k] = copy_v
            return out

    def shutdown_all(self) -> None:
        for name in list(self._jobs.keys()):
            self.stop(name)


JOBS = JobManager()


# ── HTTP Handler ───────────────────────────────────────────────────────────


class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html_bytes: bytes) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(html_bytes)))
        self.end_headers()
        self.wfile.write(html_bytes)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 2 * 1024 * 1024:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            try:
                self._send_html(INDEX_FILE.read_bytes())
            except OSError as exc:
                self._send_json({"error": f"缺少前端文件：{exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/data/snapshot.json":
            if SNAPSHOT_FILE.exists():
                try:
                    raw = SNAPSHOT_FILE.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                except OSError:
                    pass
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            return

        if path == "/api/state":
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                days = int((qs.get("days") or ["7"])[0])
                days = max(0, min(days, 365))
            except ValueError:
                days = 7
            selected_date = (qs.get("date") or [""])[0]
            local_ready = TRENDS_DIR.exists() or SITEMAP_DIR.exists()
            if not local_ready and SNAPSHOT_FILE.exists():
                snap = _read_json_safe(SNAPSHOT_FILE)
                if isinstance(snap, dict):
                    self._send_json(snap)
                    return
            self._send_json(
                {
                    "mode": "local",
                    "now": datetime.now().strftime("%H:%M:%S"),
                    "server_ts": time.time(),
                    "jobs": JOBS.snapshot(),
                    "trends": load_trends_data(selected_date=selected_date),
                    "sitemap": load_sitemap_data(days=days),
                }
            )
            return

        if path == "/api/config/sites":
            self._send_json({"sites": _load_sites_config(), "path": str(SITEMAP_SITES_FILE)})
            return

        if path == "/api/config/seeds":
            text = TRENDS_SEEDS_FILE.read_text(encoding="utf-8") if TRENDS_SEEDS_FILE.exists() else ""
            self._send_json(
                {
                    "text": text,
                    "count": _count_seeds(TRENDS_SEEDS_FILE),
                    "path": str(TRENDS_SEEDS_FILE),
                }
            )
            return

        if path == "/api/config/proxies":
            text = TRENDS_PROXIES_FILE.read_text(encoding="utf-8") if TRENDS_PROXIES_FILE.exists() else ""
            self._send_json(
                {
                    "text": text,
                    "count": _count_proxies(TRENDS_PROXIES_FILE),
                    "path": str(TRENDS_PROXIES_FILE),
                }
            )
            return

        self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_PUT(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json({"error": f"无效请求：{exc}"}, HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/config/sites":
            try:
                saved = _save_sites_config(body.get("sites"))
                self._send_json({"ok": True, "sites": saved})
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except OSError as exc:
                self._send_json({"error": f"写入失败：{exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/config/seeds":
            text = body.get("text")
            if not isinstance(text, str):
                self._send_json({"error": "text 必须是字符串"}, HTTPStatus.BAD_REQUEST)
                return
            normalized = "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").splitlines()).rstrip("\n") + "\n"
            try:
                _atomic_write_text(TRENDS_SEEDS_FILE, normalized)
                self._send_json({"ok": True, "count": _count_seeds(TRENDS_SEEDS_FILE)})
            except OSError as exc:
                self._send_json({"error": f"写入失败：{exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/config/proxies":
            text = body.get("text")
            if not isinstance(text, str):
                self._send_json({"error": "text 必须是字符串"}, HTTPStatus.BAD_REQUEST)
                return
            normalized = "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").splitlines()).rstrip("\n") + "\n"
            try:
                _atomic_write_text(TRENDS_PROXIES_FILE, normalized)
                self._send_json({"ok": True, "count": _count_proxies(TRENDS_PROXIES_FILE)})
            except OSError as exc:
                self._send_json({"error": f"写入失败：{exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json({"error": f"无效请求：{exc}"}, HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/run/sitemap":
            ok, msg = JOBS.start("sitemap")
            self._send_json({"ok": ok, "message": msg, "jobs": JOBS.snapshot()}, HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
            return

        if path == "/api/run/trends":
            ok, msg = JOBS.start("trends", resume=bool(body.get("resume")))
            self._send_json({"ok": ok, "message": msg, "jobs": JOBS.snapshot()}, HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
            return

        if path in ("/api/stop/sitemap", "/api/stop/trends"):
            name = path.rsplit("/", 1)[-1]
            ok, msg = JOBS.stop(name)
            self._send_json({"ok": ok, "message": msg, "jobs": JOBS.snapshot()}, HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
            return

        self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)


def main() -> int:
    parser = argparse.ArgumentParser(description="极简雷达仪表盘（Trends + Sitemap）")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="端口（默认 8765）")
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    parser.add_argument("--export", action="store_true", help="导出静态快照到 data/snapshot.json 并退出")
    args = parser.parse_args()

    if args.export:
        snap = export_snapshot(SNAPSHOT_FILE)
        t_days = len(snap["trends"]["dates"])
        s_rows = len(snap["sitemap"]["rows"])
        print(f"已导出静态快照：{SNAPSHOT_FILE}（Trends {t_days} 天存档 · Sitemap {s_rows} 条新增）")
        return 0

    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    url = f"http://{args.host}:{args.port}"
    print(f"Radar Dashboard 已启动：{url}")
    print(f"  · Trends : {TRENDS_DIR}")
    print(f"  · Sitemap: {SITEMAP_DIR}")
    print("按 Ctrl+C 退出。", flush=True)

    if args.open:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在退出...")
    finally:
        JOBS.shutdown_all()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
