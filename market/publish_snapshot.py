#!/usr/bin/env python3
"""Publish a sanitized, read-only market snapshot to this static site.

Runs on the Bourse Alert VPS. The SQLite database is opened read-only; only
public JSON/XLSX files in the checked-out website are written.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from collections import defaultdict

try:
    from .queue_data import build_queue_rows
except ImportError:
    from queue_data import build_queue_rows
import statistics
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo
from xml.sax.saxutils import escape

try:
    from .universe import aggregate_industries, aggregate_rows, analytical_rows
except ImportError:
    from universe import aggregate_industries, aggregate_rows, analytical_rows

if __package__:
    from .export_signals import export as export_signals
    from .leveraged_snapshots import read_latest as read_leveraged
    from .chart_data import load_daily_chart_rows
    from .export_options import export_from_scores_db
    from .score_candles import build_candles
    from .tsetmc_enrichment import enrich_stocks
    from .build_investment_companies import build_payload as build_investment_payload
else:
    from export_signals import export as export_signals
    from leveraged_snapshots import read_latest as read_leveraged
    from chart_data import load_daily_chart_rows
    from export_options import export_from_scores_db
    from score_candles import build_candles
    from tsetmc_enrichment import enrich_stocks
    from build_investment_companies import build_payload as build_investment_payload

PUBLISHED_FILES = (
    "market/data/market.json",
    "market/data/signals.json",
    "market/data/options.json",
    "market/data/options-chain.json",
    "market/data/investment-companies.json",
    "market/data/investment-turnover-15.json",
    "market/data/investment-portfolio-reports.json",
    "market/history/data/history.json",
    "market/history/data/score-candles.json",
    "market/history/data/market-score-history.xlsx",
)

DB = Path(os.environ.get("BOURSE_DB", "/root/bourse-alert/scores_history.db"))
SITE = Path(os.environ.get("SITE_REPO", "/root/bourse-site"))
MARKET_OUT = SITE / "market/data/market.json"
HISTORY_OUT = SITE / "market/history/data/history.json"
XLSX_OUT = SITE / "market/history/data/market-score-history.xlsx"
TEHRAN = ZoneInfo("Asia/Tehran")


def is_publish_window(now: datetime | None = None) -> bool:
    """Allow scheduled publication only during the Tehran market window."""
    now = now or datetime.now(TEHRAN)
    if now.weekday() not in (0, 1, 2, 5, 6):
        return False
    start = now.replace(hour=8, minute=45, second=0, microsecond=0)
    end = now.replace(hour=12, minute=30, second=0, microsecond=0)
    return start <= now < end


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            handle.write("\n")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def load_queue_intraday(conn: sqlite3.Connection, trading_date: str, available: set[str]) -> list[dict]:
    """Aggregate real queue values at each intraday snapshot timestamp."""
    required = {"timestamp", "buy_queue_value_toman", "sell_queue_value_toman", "valid"}
    if not required.issubset(available):
        return []
    rows = conn.execute(
        "SELECT timestamp, SUM(COALESCE(buy_queue_value_toman,0)), SUM(COALESCE(sell_queue_value_toman,0)) "
        "FROM stock_snapshots WHERE trading_date=? AND valid=1 GROUP BY timestamp ORDER BY timestamp",
        (trading_date,),
    ).fetchall()
    output = []
    for timestamp, buy, sell in rows:
        try:
            output.append({"timestamp": timestamp, "time": str(timestamp)[11:16], "buy_value_hmt": float(buy or 0) / 1e12, "sell_value_hmt": float(sell or 0) / 1e12})
        except (TypeError, ValueError):
            continue
    return output


def build_money_behind(conn: sqlite3.Connection, current_rows: list[dict], current_timestamp: str) -> dict:
    """Build the two-session «پول پشتشه» candidate and signal contract."""
    available = {row[1] for row in conn.execute("PRAGMA table_info(stock_snapshots)")}
    required = {"symbol", "trading_date", "timestamp", "valid", "score", "trade_value_toman", "buy_queue_value_toman"}
    empty = {"status": "unavailable", "candidate_count": 0, "candidates": [], "signals": []}
    if not required.issubset(available) or not current_timestamp:
        return empty
    current_day = str(current_timestamp)[:10]
    previous = conn.execute("SELECT MAX(trading_date) FROM stock_snapshots WHERE valid=1 AND trading_date < ?", (current_day,)).fetchone()[0]
    if not previous:
        return {**empty, "status": "waiting"}
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "v2_days" not in tables:
        return empty
    complete_days = [row[0] for row in conn.execute("SELECT day FROM v2_days WHERE complete=1 AND day < ? ORDER BY day DESC LIMIT 15", (previous,))]
    if not complete_days:
        return {**empty, "status": "waiting"}
    marks = ",".join("?" for _ in complete_days)
    averages = {row[0]: row[1] for row in conn.execute(
        f"SELECT symbol, AVG(trade_value_toman) FROM (SELECT symbol, trade_value_toman, ROW_NUMBER() OVER (PARTITION BY symbol, trading_date ORDER BY timestamp DESC) AS rn FROM stock_snapshots WHERE valid=1 AND trade_volume>0 AND trading_date IN ({marks})) WHERE rn=1 GROUP BY symbol", complete_days
    )}
    prior_rows = conn.execute("SELECT * FROM stock_snapshots WHERE trading_date=? AND valid=1 ORDER BY timestamp DESC", (previous,)).fetchall()
    prior = {}
    for raw in prior_rows:
        item = dict(raw)
        prior.setdefault(str(item.get("symbol") or ""), item)
    candidates = []
    for symbol, row in prior.items():
        try:
            qualifies = float(row.get("score")) > 3 and float(row.get("trade_value_toman")) > 2 * float(averages.get(symbol))
        except (TypeError, ValueError):
            qualifies = False
        if qualifies:
            candidates.append({"symbol": symbol, "prior_score": row.get("score"), "prior_trade_value_toman": row.get("trade_value_toman"), "avg15_trade_value_toman": averages.get(symbol)})
    candidates.sort(key=lambda row: row["symbol"])
    if not candidates:
        return {"status": "waiting", "candidate_count": 0, "candidates": [], "signals": []}
    symbols = sorted(row["symbol"] for row in candidates)
    marks = ",".join("?" for _ in symbols)
    morning = conn.execute(
        f"SELECT symbol,timestamp,buy_queue_value_toman FROM stock_snapshots WHERE trading_date=? AND valid=1 AND timestamp>=? AND timestamp<? AND symbol IN ({marks}) ORDER BY symbol,timestamp",
        (current_day, f"{current_day}T09:00:00", f"{current_day}T09:20:00", *symbols)
    ).fetchall()
    signal_time, previous_queue = {}, {}
    for symbol_raw, timestamp, queue_raw in morning:
        symbol = str(symbol_raw)
        try:
            queue = float(queue_raw or 0)
        except (TypeError, ValueError):
            queue = 0
        if queue > 0 and previous_queue.get(symbol, 0) <= 0 and symbol not in signal_time:
            signal_time[symbol] = str(timestamp)
        previous_queue[symbol] = queue
    rankable = [row for row in current_rows if row.get("symbol") and row.get("score") is not None]
    rankable.sort(key=lambda row: (-float(row.get("score") or -1e99), str(row.get("symbol"))))
    ranks = {str(row["symbol"]): (index + 1, len(rankable)) for index, row in enumerate(rankable)}
    latest = {str(row.get("symbol")): row for row in current_rows}
    signals = []
    for symbol, started_at in sorted(signal_time.items()):
        row, position = latest.get(symbol, {}), ranks.get(symbol)
        signals.append({"symbol": symbol, "queue_started_at": started_at, "score": row.get("score"), "score_rank": position[0] if position else None, "score_rank_total": position[1] if position else None, "score_position_pct": round(position[0] / position[1] * 100) if position else None})
    status = "closed" if str(current_timestamp) >= f"{current_day}T09:20:00" else "active"
    return {"status": status, "candidate_count": len(candidates), "candidates": candidates, "signals": signals}


def persist_money_behind(conn: sqlite3.Connection, payload: dict, current_day: str) -> None:
    """Freeze the initial list and retain morning signals in the source DB."""
    if not current_day or not isinstance(payload, dict):
        return
    has_snapshots = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stock_snapshots'"
    ).fetchone()
    if not has_snapshots:
        return
    candidate_day = conn.execute(
        "SELECT MAX(trading_date) FROM stock_snapshots WHERE valid=1 AND trading_date < ?", (current_day,)
    ).fetchone()[0]
    if not candidate_day:
        return
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS money_behind_candidates(
            candidate_day TEXT NOT NULL,
            symbol TEXT NOT NULL,
            prior_score REAL,
            prior_trade_value_toman REAL,
            avg15_trade_value_toman REAL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(candidate_day, symbol)
        );
        CREATE TABLE IF NOT EXISTS money_behind_signals(
            trading_date TEXT NOT NULL,
            symbol TEXT NOT NULL,
            queue_started_at TEXT NOT NULL,
            score REAL,
            score_rank INTEGER,
            score_rank_total INTEGER,
            score_position_pct REAL,
            recorded_at TEXT NOT NULL,
            PRIMARY KEY(trading_date, symbol)
        );
    """)
    now = datetime.now(TEHRAN).isoformat()
    conn.executemany(
        "INSERT OR IGNORE INTO money_behind_candidates VALUES (?,?,?,?,?,?)",
        [(candidate_day, row.get("symbol"), row.get("prior_score"), row.get("prior_trade_value_toman"), row.get("avg15_trade_value_toman"), now) for row in payload.get("candidates", []) if row.get("symbol")]
    )
    conn.executemany(
        "INSERT OR REPLACE INTO money_behind_signals VALUES (?,?,?,?,?,?,?,?)",
        [(current_day, row.get("symbol"), row.get("queue_started_at"), row.get("score"), row.get("score_rank"), row.get("score_rank_total"), row.get("score_position_pct"), now) for row in payload.get("signals", []) if row.get("symbol") and row.get("queue_started_at")]
    )
    conn.commit()


def build_buy_the_dip(conn: sqlite3.Connection, current_timestamp: str) -> dict:
    """Build the «پایینشو بخر» two-stage opening/fade signal."""
    empty = {"status": "unavailable", "anchor_time": None, "rows": []}
    if not current_timestamp:
        return empty
    available = {row[1] for row in conn.execute("PRAGMA table_info(stock_snapshots)")}
    required = {"symbol", "trading_date", "timestamp", "valid", "score", "last_price"}
    if not required.issubset(available):
        return empty
    day = str(current_timestamp)[:10]
    previous = conn.execute("SELECT MAX(trading_date) FROM stock_snapshots WHERE valid=1 AND trading_date < ?", (day,)).fetchone()[0]
    if not previous:
        return {**empty, "status": "waiting"}
    columns = ["symbol", "timestamp", "score", "last_price"]
    for candidate in ("close_price", "yesterday_price", "upper_price", "max_price", "price_limit"):
        if candidate in available:
            columns.append(candidate)
    anchor_rows = conn.execute(
        f"SELECT {','.join(columns)} FROM stock_snapshots WHERE trading_date=? AND valid=1 AND timestamp<=? AND score>5 ORDER BY symbol,timestamp DESC",
        (previous, f"{previous}T12:20:00+03:30"),
    ).fetchall()
    anchors = {}
    for raw in anchor_rows:
        anchors.setdefault(str(raw["symbol"]), dict(raw))
    if not anchors:
        return {"status": "waiting", "anchor_time": f"{previous}T12:20:00+03:30", "rows": []}
    symbols = sorted(anchors)
    marks = ",".join("?" for _ in symbols)
    current_rows = conn.execute(
        f"SELECT {','.join(columns)} FROM stock_snapshots WHERE trading_date=? AND valid=1 AND timestamp>=? AND timestamp<? AND symbol IN ({marks}) ORDER BY symbol,timestamp",
        (day, f"{day}T08:45:00+03:30", f"{day}T09:30:00+03:30", *symbols),
    ).fetchall()
    by_symbol = {}
    for raw in current_rows:
        by_symbol.setdefault(str(raw["symbol"]), []).append(dict(raw))

    def number(row, field):
        try:
            value = float(row.get(field))
            return value if math.isfinite(value) else None
        except (TypeError, ValueError):
            return None

    output = []
    for symbol in symbols:
        anchor = anchors[symbol]
        base = number(anchor, "close_price") or number(anchor, "last_price")
        if base is None or base <= 0:
            continue
        observations = by_symbol.get(symbol, [])
        preopen = [row for row in observations if str(row.get("timestamp", "")) < f"{day}T09:00:00+03:30"]
        opening = preopen[-1] if preopen else None
        if opening:
            match = number(opening, "last_price")
            explicit_limit = next((number(opening, field) for field in ("upper_price", "max_price", "price_limit") if field in opening and number(opening, field) is not None), None)
            limit = explicit_limit if explicit_limit is not None else base * 1.05
            if match is not None and match < limit:
                output.append({"symbol": symbol, "signal": "opening_below_limit", "prior_score": number(anchor, "score"), "matched_price": match, "prior_close_price": base, "match_pct": (match - base) / base * 100, "limit_up_price": limit, "limit_source": "source" if explicit_limit is not None else "calculated_5pct", "observed_at": opening.get("timestamp")})
                continue
        fade = next((row for row in observations if str(row.get("timestamp", "")) >= f"{day}T09:00:00+03:30" and number(row, "score") is not None and number(row, "score") < 3.5), None)
        if fade:
            price = number(fade, "last_price")
            output.append({"symbol": symbol, "signal": "buy_queue_fading", "prior_score": number(anchor, "score"), "current_score": number(fade, "score"), "matched_price": price, "prior_close_price": base, "match_pct": None if price is None else (price - base) / base * 100, "observed_at": fade.get("timestamp")})
    return {"status": "active" if str(current_timestamp) < f"{day}T09:30:00+03:30" else "closed", "anchor_time": f"{previous}T12:20:00+03:30", "rows": output}


def attach_history_metrics(conn: sqlite3.Connection, rows: list[dict[str, object]], before_day: str) -> None:
    """Publish ten-day score totals and current industry positions explicitly."""
    days = [row[0] for row in conn.execute(
        "SELECT day FROM v2_days WHERE complete=1 AND day < ? ORDER BY day DESC LIMIT 10",
        (before_day,),
    )]
    by_symbol_day = defaultdict(lambda: defaultdict(list))
    if days:
        marks = ",".join("?" for _ in days)
        for symbol, day, score in conn.execute(
            f"SELECT symbol,trading_date,score FROM stock_snapshots WHERE valid=1 AND score IS NOT NULL AND trading_date IN ({marks})",
            days,
        ):
            try:
                by_symbol_day[str(symbol)][str(day)].append(float(score))
            except (TypeError, ValueError):
                continue
    totals = {}
    coverage = {}
    for symbol, day_map in by_symbol_day.items():
        medians = [statistics.median(values) for values in day_map.values() if values]
        totals[symbol] = sum(medians) if medians else None
        coverage[symbol] = len(medians)
    for row in rows:
        symbol = str(row.get("symbol") or "")
        row["score_10d_total"] = totals.get(symbol)
        row["score_10d_days"] = coverage.get(symbol, 0)
        row["score_10d_expected_days"] = len(days)
    groups = defaultdict(list)
    for row in rows:
        if row.get("industry"):
            groups[str(row["industry"])].append(row)
    for members in groups.values():
        members.sort(key=lambda row: (row.get("score") is None, -(float(row.get("score") or 0)), str(row.get("symbol") or "")))
        total = len(members)
        for rank, row in enumerate(members, 1):
            row["industry_rank"] = rank
            row["industry_rank_total"] = total
            row["industry_position_pct"] = round(rank / total * 100) if total else None


def build_market(conn: sqlite3.Connection) -> dict:
    latest = conn.execute(
        "SELECT timestamp FROM stock_snapshots WHERE valid=1 ORDER BY timestamp DESC LIMIT 1"
    ).fetchone()["timestamp"]
    market = dict(conn.execute(
        "SELECT * FROM market_snapshots WHERE timestamp <= ? ORDER BY timestamp DESC LIMIT 1",
        (latest,),
    ).fetchone())
    groups = [dict(row) for row in conn.execute(
        "SELECT * FROM group_snapshots WHERE timestamp=? AND group_name IN (?, ?, ?)",
        (latest, "لیدرها", "اهرمی‌ها", "اهرمی\u200cها"),
    )]
    available = {row[1] for row in conn.execute("PRAGMA table_info(stock_snapshots)")}
    queue_intraday = load_queue_intraday(conn, latest[:10], available)
    wanted = "symbol,instrument,industry,instrument_type,trading_date,timestamp,yesterday_price,close_price,last_price,last_pct,trade_volume,trade_value_toman,buy_queue_volume,sell_queue_volume,buy_queue_value_toman,sell_queue_value_toman,score".split(",")
    columns = ",".join(column for column in wanted if column in available)
    rows = conn.execute(
        f"SELECT {columns} FROM stock_snapshots WHERE timestamp=? AND valid=1 AND trade_volume>0 ORDER BY score DESC, symbol ASC",
        (latest,),
    ).fetchall()
    stocks, seen = [], set()
    for row in rows:
        if row["symbol"] not in seen:
            stocks.append(dict(row))
            seen.add(row["symbol"])
    analytical = analytical_rows(stocks)
    market.update(aggregate_rows(analytical))
    top_stocks = analytical[:10]
    # Same ranking basis as Telegram's #صف_خرید_برتر: valid traded stocks
    # with a positive buy queue, ordered by queue value. Missing history stays
    # null; the public UI must never invent a value.
    complete_days = [row[0] for row in conn.execute(
        "SELECT day FROM v2_days WHERE complete=1 AND day < ? ORDER BY day DESC LIMIT 15",
        (latest[:10],),
    )]
    avg_by_symbol = {}
    avg_volume_by_symbol = {}
    if complete_days:
        placeholders = ",".join("?" for _ in complete_days)
        for row in conn.execute(
            f"SELECT symbol, AVG(trade_value_toman) FROM ("
            f"SELECT symbol, trade_value_toman, ROW_NUMBER() OVER ("
            f"PARTITION BY symbol, trading_date ORDER BY timestamp DESC) AS rn "
            f"FROM stock_snapshots WHERE valid=1 AND trade_volume>0 "
            f"AND trading_date IN ({placeholders})) WHERE rn=1 GROUP BY symbol",
            complete_days,
        ):
            avg_by_symbol[row[0]] = row[1]
        for row in conn.execute(
            f"SELECT symbol, AVG(trade_volume) FROM ("
            f"SELECT symbol, trade_volume, ROW_NUMBER() OVER ("
            f"PARTITION BY symbol, trading_date ORDER BY timestamp DESC) AS rn "
            f"FROM stock_snapshots WHERE valid=1 AND trade_volume>0 "
            f"AND trading_date IN ({placeholders})) WHERE rn=1 GROUP BY symbol",
            complete_days,
        ):
            avg_volume_by_symbol[row[0]] = row[1]
    # Attach the prior-15-complete-trading-day average to every displayed stock.
    # The current snapshot day is deliberately excluded by the query above.
    for item in analytical:
        item["avg15_trade_value_toman"] = avg_by_symbol.get(item.get("symbol"))
        item["avg15_trade_volume"] = avg_volume_by_symbol.get(item.get("symbol"))
    average_by_symbol = {item.get("symbol"): item.get("avg15_trade_value_toman") for item in analytical}
    for item in stocks:
        item["avg15_trade_value_toman"] = average_by_symbol.get(item.get("symbol"))
    attach_history_metrics(conn, analytical, latest[:10])
    score_total = len(analytical)
    for score_rank, item in enumerate(analytical, start=1):
        item["score_rank"] = score_rank
        item["score_rank_total"] = score_total
        item["score_position_pct"] = round(score_rank / score_total * 100) if score_total else None
    queue_rows = build_queue_rows(analytical, datetime.fromisoformat(latest), conn)
    selected_industries = (
        "خودرو", "بانک", "شیمیایی", "استخراج کانه فلزی",
        "شرکتهای چند رشته ای", "فلزات اساسی", "فراورده های نفتی",
        "انبوه سازی، املاک و مستغلات", "سرمایه گذاریها", "محصولات فلزی",
        "بیمه وصندوق بازنشستگی به جزتامین اجتماعی", "محصولات دارویی",
        "سیمان", "محصولات غذایی", "زراعت", "کاشی سرامیک",
        "سایر محصولات کانی غیرفلزی",
    )
    placeholders = ",".join("?" for _ in selected_industries)
    industries = aggregate_industries(analytical, selected_industries, limit=6)
    daily = load_daily_chart_rows(conn)
    money_behind = build_money_behind(conn, analytical, latest)
    buy_the_dip = build_buy_the_dip(conn, latest)
    return {
        "schema_version": 1,
        "source": "scores_history.db",
        "generated_at": latest,
        "market": market,
        "groups": groups,
        "top_stocks": top_stocks,
        "top_buy_queue": queue_rows[:10],
        "stocks": [row for row in stocks if row.get("industry")],
        "leveraged": read_leveraged(conn, latest),
        "industries": industries,
        "daily": daily,
        "queue_intraday": queue_intraday,
        "money_behind": money_behind,
        "buy_the_dip": buy_the_dip,
        "options": {"status": "connecting", "message": "داده معتبر آپشن بعد از نهایی شدن قرارداد داده اضافه می‌شود."},
    }


def _rows_as_dicts(cursor: sqlite3.Cursor) -> list[dict]:
    """Return query rows as mappings without changing the connection factory."""
    columns = [column[0] for column in cursor.description or ()]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def build_history(conn: sqlite3.Connection) -> dict:
    """Build complete-day history from raw snapshots, never stale v2 rows.

    v2_days is the explicit completeness/finalization fence. For every fenced
    day, scores are recomputed from valid stock_snapshots. This deliberately
    keeps mean, median, min, max, and last distinct: the old exporter copied
    incomplete v2_daily_scores and silently lost days after 2026-10-05.
    """
    days = _rows_as_dicts(conn.execute(
        "SELECT day,turnover,source FROM v2_days WHERE complete=1 ORDER BY day"
    ))
    complete_days = {d["day"] for d in days}
    observed = {}
    available_tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    for table in ("chart_snapshots", "stock_snapshots"):
        if table not in available_tables:
            continue
        for row in _rows_as_dicts(conn.execute(
            f"""SELECT trading_date, COUNT(*) AS snapshot_count,
                    COUNT(DISTINCT timestamp) AS timestamp_count,
                    MIN(timestamp) AS first_timestamp, MAX(timestamp) AS last_timestamp,
                    SUM(CASE WHEN valid=1 THEN 1 ELSE 0 END) AS valid_snapshot_count
               FROM {table} GROUP BY trading_date ORDER BY trading_date"""
        )):
            current = observed.get(row["trading_date"])
            if current is None:
                observed[row["trading_date"]] = row
            else:
                for key in ("snapshot_count", "timestamp_count", "valid_snapshot_count"):
                    current[key] += row[key] or 0
                current["first_timestamp"] = min(current["first_timestamp"], row["first_timestamp"])
                current["last_timestamp"] = max(current["last_timestamp"], row["last_timestamp"])

    rows = []
    for day in days:
        day_key = day["day"]
        samples = {}
        # score IS NOT NULL matches the producer's score eligibility. Do not
        # invent a score from another table or mutate the production database.
        # The collector changed storage tables on 2026-10-05. Older valid
        # scores live in chart_snapshots, while newer rows live in
        # stock_snapshots. Prefer the richer stock table when it has data for a
        # day, otherwise use the historical chart table; never fill a gap with
        # zero or with a neighboring day's value.
        source_table = "stock_snapshots"
        source_count = conn.execute(
            "SELECT COUNT(*) FROM stock_snapshots WHERE trading_date=? AND valid=1 AND score IS NOT NULL",
            (day_key,),
        ).fetchone()[0] if "stock_snapshots" in available_tables else 0
        if not source_count and "chart_snapshots" in available_tables:
            source_table = "chart_snapshots"
        if source_table not in available_tables:
            continue
        for row in _rows_as_dicts(conn.execute(
            f"""SELECT symbol, score, timestamp FROM {source_table}
               WHERE trading_date=? AND valid=1 AND score IS NOT NULL
               ORDER BY symbol, timestamp""",
            (day_key,),
        )):
            samples.setdefault(row["symbol"], []).append((row["timestamp"], float(row["score"])))
        for symbol in sorted(samples):
            values = samples[symbol]
            scores = [v for _, v in values]
            stats = {
                "count": len(scores),
                "mean": sum(scores) / len(scores),
                "median": statistics.median(scores),
                "min": min(scores),
                "max": max(scores),
                "last": values[-1][1],
            }
            stats.update({"day": day_key, "symbol": symbol, "source": source_table})
            stats["quality"] = "review" if any(abs(score) > 20 for score in scores) else "valid"
            rows.append(stats)

    coverage = []
    for day_key, meta in observed.items():
        coverage.append({
            "day": day_key,
            "complete": day_key in complete_days,
            "snapshot_count": meta["snapshot_count"],
            "valid_snapshot_count": meta["valid_snapshot_count"],
            "timestamp_count": meta["timestamp_count"],
            "first_timestamp": meta["first_timestamp"],
            "last_timestamp": meta["last_timestamp"],
            "included": day_key in complete_days,
            "note": "complete fence in v2_days" if day_key in complete_days else "raw snapshots observed but no complete v2_days fence",
        })
    symbols = sorted({row["symbol"] for row in rows})
    return {
        "schema_version": 2,
        "source": "scores_history.db / v2_days completeness fence + stock_snapshots raw scores",
        "generated_at": days[-1]["day"] if days else None,
        "valid_day_count": len(days),
        "valid_days": days,
        "symbols": symbols,
        "row_count": len(rows),
        "rows": rows,
        "coverage": coverage,
        "excluded_raw_days": [c["day"] for c in coverage if not c["complete"]],
    }


def _col(n: int) -> str:
    out = ""
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _sheet_xml(rows: list[list[object]]) -> str:
    cells = []
    for r, row in enumerate(rows, 1):
        parts = []
        for c, value in enumerate(row, 1):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                parts.append(f'<c r="{_col(c)}{r}"><v>{value}</v></c>')
                continue
            text = escape("" if value is None else str(value))
            parts.append(f'<c r="{_col(c)}{r}" t="inlineStr"><is><t>{text}</t></is></c>')
        cells.append(f'<row r="{r}">' + "".join(parts) + "</row>")
    return '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' + "".join(cells) + "</sheetData></worksheet>"


def write_xlsx(target: Path, history: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp.xlsx")
    readme = [["آرشیو امتیاز نبض بازار"], ["روزهای کامل و تأییدشده", history["valid_day_count"]], ["تعداد نمادها", len(history["symbols"])], ["تعداد ردیف‌های امتیاز", history["row_count"]], ["منبع", "scores_history.db / v2_days + v2_daily_scores"]]
    summary = [["تاریخ", "ارزش معاملات (تومان)", "وضعیت", "منبع تأیید"]] + [[d["day"], d["turnover"], "کامل و تأییدشده", d["source"]] for d in history["valid_days"]]
    scores = [["تاریخ", "نماد", "تعداد نمونه", "میانگین", "میانه", "کمینه", "بیشینه", "آخرین", "کیفیت"]] + [[r.get("day"), r.get("symbol"), r.get("count"), r.get("mean"), r.get("median"), r.get("min"), r.get("max"), r.get("last"), "نیازمند بررسی" if r.get("quality") == "review" else "معتبر"] for r in history["rows"]]
    content_types = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/worksheets/sheet3.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>'
    rels = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>'
    workbook = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="راهنما" sheetId="1" r:id="rId1"/><sheet name="روزهای معتبر" sheetId="2" r:id="rId2"/><sheet name="امتیاز روزانه" sheetId="3" r:id="rId3"/></sheets></workbook>'
    workbook_rels = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/><Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet3.xml"/></Relationships>'
    with ZipFile(temp, "w", ZIP_DEFLATED) as z:
        for name, content in (
            ("[Content_Types].xml", content_types),
            ("_rels/.rels", rels),
            ("xl/workbook.xml", workbook),
            ("xl/_rels/workbook.xml.rels", workbook_rels),
            ("xl/worksheets/sheet1.xml", _sheet_xml(readme)),
            ("xl/worksheets/sheet2.xml", _sheet_xml(summary)),
            ("xl/worksheets/sheet3.xml", _sheet_xml(scores)),
        ):
            # Explicit metadata avoids ZIP wall-clock timestamps changing bytes.
            info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            z.writestr(info, content)
    os.replace(temp, target)


def build_xlsx(history: dict) -> None:
    write_xlsx(XLSX_OUT, history)


class UnsafeWorktreeError(RuntimeError):
    """Raised when publication could overwrite unrelated local work."""


def assert_safe_worktree(status_lines: list[str]) -> None:
    """Allow only generated outputs, never conflicts, deletes, or renames."""
    unrelated = []
    for line in status_lines:
        if len(line) < 3:
            unrelated.append(line)
            continue
        index_status, worktree_status = line[0], line[1]
        path = line[3:].strip().replace("\\", "/")
        # The option history DB is a private runtime cache. It is deliberately
        # not published, but an older/manual run may leave it untracked under
        # the site tree. Ignore only this exact cache; all other unexpected
        # files remain fail-closed.
        safe_path = path in PUBLISHED_FILES
        runtime_cache = path == "market/data/options_history.sqlite"
        unsafe_status = "U" in (index_status, worktree_status) or "D" in (index_status, worktree_status) or index_status == "R" or worktree_status == "R" or " -> " in path
        if (not safe_path and not runtime_cache) or unsafe_status:
            unrelated.append(line)
    if unrelated:
        raise UnsafeWorktreeError(
            "refusing publication with unrelated or unsafe dirty files: " + ", ".join(unrelated)
        )


def _git(site: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(site), *args],
        check=check,
        text=True,
        capture_output=True,
    )


def git_publish(site: Path, paths: list[str]) -> bool:
    """Commit and push only the generated public files.

    ``git diff --cached --quiet`` follows Git's convention: 0 means no staged
    change, 1 means staged changes, and 2+ is an error that must propagate.
    """
    status = _git(site, "status", "--porcelain").stdout.splitlines()
    assert_safe_worktree(status)
    _git(site, "add", "--", *paths)
    staged = _git(site, "diff", "--cached", "--quiet", check=False)
    if staged.returncode == 2:
        raise subprocess.CalledProcessError(staged.returncode, staged.args)
    if staged.returncode == 0:
        _git(site, "pull", "--rebase", "origin", "main")
        _git(site, "push", "origin", "main")
        return False
    _git(site, "commit", "-m", "chore: publish market and signal data")
    _git(site, "pull", "--rebase", "origin", "main")
    _git(site, "push", "origin", "main")
    return True


def main() -> None:
    if not is_publish_window():
        print("SKIP_OUTSIDE_MARKET_WINDOW")
        return
    global DB, SITE, MARKET_OUT, HISTORY_OUT, XLSX_OUT
    DB = Path(os.environ.get("BOURSE_DB", str(DB)))
    event_db = Path(os.environ.get("EVENT_DB", "/root/bourse-alert/event_live.db"))
    SITE = Path(os.environ.get("SITE_REPO", str(SITE)))
    MARKET_OUT = SITE / "market/data/market.json"
    SIGNALS_OUT = SITE / "market/data/signals.json"
    HISTORY_OUT = SITE / "market/history/data/history.json"
    XLSX_OUT = SITE / "market/history/data/market-score-history.xlsx"
    OPTIONS_OUT = SITE / "market/data/options.json"
    INVESTMENTS_OUT = SITE / "market/data/investment-companies.json"
    INVESTMENT_REPORTS_OUT = SITE / "market/data/investment-portfolio-reports.json"
    INVESTMENT_TURNOVER_OUT = SITE / "market/data/investment-turnover-15.json"
    with connect() as conn:
        market = build_market(conn)
        history = build_history(conn)
        candles = build_candles(conn)
    with sqlite3.connect(DB, timeout=30) as writable_conn:
        persist_money_behind(writable_conn, market.get("money_behind", {}), str(market.get("generated_at", ""))[:10])
    turnover_rows = {
        item.get("symbol"): {"avg_trade_value_toman": item.get("avg15_trade_value_toman"), "day_count": 15}
        for item in market.get("stocks", [])
        if item.get("symbol") and item.get("avg15_trade_value_toman") is not None
    }
    turnover_payload = {
        "schema_version": 1,
        "source": "scores_history.db stock_snapshots final row per complete trading day",
        "unit": "toman",
        "window_days": 15,
        "rows": turnover_rows,
    }
    atomic_json(INVESTMENT_TURNOVER_OUT, turnover_payload)
    signal_payload = export_signals(event_db, SIGNALS_OUT)
    options_payload = export_from_scores_db(DB, OPTIONS_OUT)
    investment_payload = build_investment_payload(market)
    atomic_json(MARKET_OUT, market)
    atomic_json(HISTORY_OUT, history)
    atomic_json(SITE / "market/history/data/score-candles.json", candles)
    atomic_json(INVESTMENTS_OUT, investment_payload)
    atomic_json(INVESTMENT_REPORTS_OUT, investment_payload["collection"])
    build_xlsx(history)
    changed = git_publish(SITE, list(PUBLISHED_FILES))
    print("PUBLISHED" if changed else "NO_CHANGE", market["generated_at"], history["valid_day_count"], history["row_count"], signal_payload["status"], options_payload["status"], options_payload["counts"])


if __name__ == "__main__":
    main()
