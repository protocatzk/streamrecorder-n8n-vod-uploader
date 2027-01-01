"""Tests fuer scripts/wrapped_stats.py (Read-Only Wrapped-Statistik & Grafik-Generator)."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import wrapped_stats as ws  # noqa: E402


def test_unescape_csv_cell_and_duration_parsing():
    assert ws.unescape_csv_cell("'@jazzlegrande_") == "@jazzlegrande_"
    assert ws.unescape_csv_cell("'+test") == "+test"
    assert ws.unescape_csv_cell("'=SUM(1)") == "=SUM(1)"
    assert ws.unescape_csv_cell("normal_name") == "normal_name"
    assert ws.unescape_csv_cell("'normal") == "'normal"

    assert ws.parse_duration_sec("01:30:00") == 5400.0
    assert ws.parse_duration_sec("45:10") == 2710.0
    assert ws.parse_duration_sec("120") == 120.0
    assert ws.parse_duration_sec("N/A") == 0.0
    assert ws.parse_duration_sec("") == 0.0


def test_aggregate_stats_and_render_html():
    records = [
        {
            "date_recorded": "2026-10-25",
            "date_uploaded": "2026-10-25",
            "streamer": "@alice",
            "topic_name": "Alice",
            "topic_id": 101,
            "title": "Stream A",
            "platform": "tiktok",
            "source": "streamrecorder",
            "duration": "2:00:00",
            "size_mb": 2048.0,
            "parts": 2,
            "message_id": 1,
        },
        {
            "date_recorded": "2026-11-10",
            "date_uploaded": "2026-11-10",
            "streamer": "@bob",
            "topic_name": "Bob <Live>",
            "topic_id": 102,
            "title": "Stream B",
            "platform": "twitter",
            "source": "rss",
            "duration": "1:00:00",
            "size_mb": 1024.0,
            "parts": 1,
            "message_id": 2,
        },
    ]

    stats = ws.aggregate_stats(
        records,
        year="2026",
        date_mode="uploaded",
        source_meta={"source_type": "api", "source_label": "test.local"},
    )

    t = stats["totals"]
    assert t["vods"] == 2
    assert t["parts"] == 3
    assert t["multi_vods"] == 1
    assert t["streamers"] == 2
    assert t["topics"] == 2
    assert t["dl_gb"] == 3.0
    assert t["ul_gb"] == 3.0
    assert t["traffic_gb"] == 6.0
    assert t["total_hours"] == 3.0
    assert t["avg_traffic_mbps"] > 0

    # twitter wird zu x normalisiert
    plat_ids = [p["id"] for p in stats["platforms"]]
    assert "x" in plat_ids
    assert "twitter" not in plat_ids

    assert stats["records"]["largest_vod"]["streamer"] == "Alice"
    assert stats["records"]["largest_vod"]["size_gb"] == 2.0

    html_doc = ws.render_wrapped_html(stats)
    assert "RippersArchiv" in html_doc
    assert "2026" in html_doc
    assert "Bob &lt;Live&gt;" in html_doc
    assert "<svg " in html_doc


def test_load_records_from_sqlite_readonly(tmp_path: Path):
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE topics (chat_id TEXT, alias TEXT, topic_id INTEGER);
        CREATE TABLE topic_meta (chat_id TEXT, topic_id INTEGER, title TEXT, updated_at TEXT);
        CREATE TABLE vod_index (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT, job_id TEXT, forum_chat_id TEXT,
            topic_id INTEGER, message_id INTEGER, message_ids_json TEXT,
            streamer TEXT, topic_name TEXT, title TEXT,
            platform TEXT, duration TEXT, size_mb REAL,
            recorded_at TEXT, finished_at TEXT, source TEXT, direct_url TEXT
        );
        """
    )
    conn.execute("INSERT INTO topics VALUES ('-1001', '@alice', 42)")
    conn.execute("INSERT INTO topic_meta VALUES ('-1001', 42, 'Alice Official', '2026-11-01T00:00:00Z')")
    conn.execute(
        """
        INSERT INTO vod_index (
            topic_id, message_id, message_ids_json, streamer, topic_name, title,
            platform, duration, size_mb, recorded_at, finished_at, source, direct_url
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            42, 1001, json.dumps([1001, 1002]), "@alice", "", "Night Stream",
            "tiktok", "1:30:00", 1536.0, "2026-11-05T20:00:00Z", "2026-11-05T22:00:00Z",
            "streamrecorder", "",
        ),
    )
    conn.execute(
        """
        INSERT INTO vod_index (
            topic_id, message_id, message_ids_json, streamer, topic_name, title,
            platform, duration, size_mb, recorded_at, finished_at, source, direct_url
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            42, 1003, json.dumps([1003]), "@alice", "", "New Year Stream",
            "tiktok", "0:30:00", 512.0, "2027-01-01T01:00:00Z", "2027-01-01T02:00:00Z",
            "streamrecorder", "",
        ),
    )
    conn.commit()
    conn.close()

    before_mtime = db_path.stat().st_mtime_ns
    records, meta = ws.load_records_from_sqlite(db_path, year="2026", date_mode="uploaded", verbose=False)
    after_mtime = db_path.stat().st_mtime_ns

    assert before_mtime == after_mtime
    assert meta["source_type"] == "sqlite"
    assert meta["archive_all_time_vods"] == 2
    assert len(records) == 1
    assert records[0]["topic_name"] == "Alice Official"
    assert records[0]["parts"] == 2
    assert records[0]["size_mb"] == 1536.0


def test_render_empty_stats_does_not_crash():
    stats = ws.aggregate_stats([], year="2026")
    html_doc = ws.render_wrapped_html(stats)
    assert "Keine Monatsdaten" in html_doc
