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
