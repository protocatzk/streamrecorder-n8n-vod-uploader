import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests.test_helpers import VOD_DIR  # Adds the uploader to sys.path.
from cleanup_mini_parts import duplicates, update_index


def series():
    return [SimpleNamespace(
        raw_text=f"🎥 Neues Stream-Recording (Teil {i}/30)\n👤 Streamer: @test\n🆔 ID: 281275185",
        id=i, file=SimpleNamespace(duration=3600 if i <= 3 else 1, size=4), video=True,
    ) for i in range(1, 31)]


async def test_only_duplicate_tail_removed():
    messages = series()
    client = SimpleNamespace(download_media=AsyncMock(return_value=b"clip"))
    assert await duplicates(client, messages[::-1]) == list(range(5, 31))
    assert await duplicates(client, messages[1:]) == []
    client.download_media.side_effect = lambda msg, file: msg.id.to_bytes(4, "big")
    assert await duplicates(client, messages) == []
    messages[4].raw_text = messages[3].raw_text
    assert await duplicates(client, messages) == []


def test_index_is_chat_scoped():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE vod_index(id INTEGER, forum_chat_id TEXT, message_ids_json TEXT)")
    db.executemany("INSERT INTO vod_index VALUES (?, ?, ?)", [(1, "-1", "[1,5]"), (2, "-2", "[1,5]")])
    update_index(db, -1, {5})
    assert db.execute("SELECT message_ids_json FROM vod_index ORDER BY id").fetchall() == [
        ("[1]",), ("[1,5]",)]
    db.close()


async def test_bulk_scan_all_chats_and_recordings():
    from cleanup_mini_parts import collect_plans, parse_args

    async def history(entity, limit):
        assert limit is None
        for offset in (100, 0):
            for msg in reversed(series()):
                msg.id += offset
                msg.raw_text = msg.raw_text.replace("281275185", str(123 + offset))
                yield msg

    client = SimpleNamespace(iter_messages=history, download_media=AsyncMock(return_value=b"clip"))
    args = parse_args(["--all", "--apply"])
    plans = await collect_plans(client, {-1: "channel", -2: "forum"}, args)
    assert plans == [(cid, list(range(offset + 5, offset + 31)))
                     for cid in (-1, -2) for offset in (100, 0)]


def test_bulk_cli_scope():
    import pytest
    from cleanup_mini_parts import parse_args

    assert not parse_args(["--all"]).apply
    assert parse_args(["--all", "--limit", "100"]).limit == 100
    assert parse_args(["--recording", "123", "--apply"]).recording == "123"
    for argv in (["--apply"], ["--all", "--recording", "123"], ["--limit", "-1"]):
        with pytest.raises(SystemExit):
            parse_args(argv)


def test_login_is_separate_from_cleanup():
    import pytest
    from cleanup_mini_parts import parse_args

    assert parse_args(["--login"]).login
    for flag in ("--all", "--apply"):
        with pytest.raises(SystemExit):
            parse_args(["--login", flag])


def test_progress_reports_stalled_stage(monkeypatch, capsys):
    import cleanup_mini_parts as cleanup

    progress = cleanup.Progress()
    progress.update("100 Nachrichten gelesen", announce=False)
    monkeypatch.setattr(cleanup.time, "monotonic", lambda: progress.changed + 12)
    progress.report()
    assert "100 Nachrichten gelesen – seit 12 s kein neuer Fortschritt" in capsys.readouterr().out
