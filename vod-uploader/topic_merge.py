"""Topic-Merge-Engine fuer vod_uploader (Issue #18).

Fuehrt 2+ Forum-Topics in ein neu erstelltes gemeinsames Ziel-Topic zusammen:
1. Dry-Run-Vorschau (VODs, Nachrichten, Aliase, blockierende aktive Uploads).
2. Neues Ziel-Topic in Telegram anlegen und alle VODs chronologisch weiterleiten
   (pro VOD persistent in SQLite fuer Wiederaufnehmbarkeit nach Neustart/FloodWait).
3. Atomarer Cutover in SQLite (vod_index, topics, topic_meta, topic_redirects,
   jobs, archive_duplicate_pairs, topic_index_messages) + topics_cache.json.
4. Optionales Schliessen oder Loeschen der alten Quell-Topics als bewusster Schritt.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

logger = logging.getLogger("vod_uploader.topic_merge")

ACTIVE_UPLOAD_STATUSES = ("queued", "running", "downloading", "uploading", "processing")


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_msg_ids(raw_json: str, fallback_mid: int) -> list[int]:
    try:
        parsed = json.loads(raw_json or "[]")
    except (TypeError, json.JSONDecodeError):
        parsed = []
    out = [int(m) for m in parsed if isinstance(m, int) and not isinstance(m, bool) and m > 0]
    if not out and int(fallback_mid or 0) > 0:
        out = [int(fallback_mid)]
    return out


def _pick_display_name(aliases: list[str]) -> str:
    if not aliases:
        return ""

    def score(alias: str) -> int:
        points = 0
        if not alias.startswith("@"):
            points += 2
        if not alias.startswith("_"):
            points += 1
        if not alias.isdigit():
            points += 2
        if " " in alias:
            points += 1
        if any(ch.isupper() for ch in alias):
            points += 1
        if "." in alias:
            points -= 1
        return points

    return sorted(aliases, key=lambda a: (-score(a), len(a), a.lower()))[0]


def _normalize_source_ids(raw_ids: Any) -> list[int]:
    if not isinstance(raw_ids, (list, tuple, set)):
        raise ValueError("source_topic_ids muss eine Liste mit mindestens 2 Topic-IDs sein.")
    cleaned: list[int] = []
    for item in raw_ids:
        if isinstance(item, bool):
            raise ValueError("Ungültige Topic-ID in source_topic_ids.")
        try:
            tid = int(str(item).strip())
        except (TypeError, ValueError):
            raise ValueError("Alle Topic-IDs müssen positive Ganzzahlen sein.")
        if tid <= 0:
            raise ValueError("Alle Topic-IDs müssen positive Ganzzahlen sein.")
        if tid not in cleaned:
            cleaned.append(tid)
    if len(cleaned) < 2:
        raise ValueError("Bitte mindestens 2 verschiedene Quell-Topics auswählen.")
    return cleaned


def _dedup_aliases(candidates: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in candidates:
        alias = str(raw or "").strip()
        if not alias:
            continue
        key = alias.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(alias)
    return out


def _serialize_merge_job(row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    try:
        sources = json.loads(row["source_topic_ids_json"] or "[]")
    except (TypeError, json.JSONDecodeError):
        sources = []
    return {
        "id": int(row["id"]),
        "chat_id": str(row["chat_id"]),
        "source_topic_ids": [int(x) for x in sources if isinstance(x, int)],
        "target_topic_id": int(row["target_topic_id"] or 0),
        "target_title": str(row["target_title"] or ""),
        "status": str(row["status"] or "pending"),
        "total_vods": int(row["total_vods"] or 0),
        "forwarded_vods": int(row["forwarded_vods"] or 0),
        "total_messages": int(row["total_messages"] or 0),
        "forwarded_messages": int(row["forwarded_messages"] or 0),
        "cleanup_status": str(row["cleanup_status"] or "pending"),
        "error": row["error"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
    }


def preview_topic_merge(
    db,
    topic_manager,
    chat_id: str,
    source_topic_ids: list[int],
    target_title: str = "",
) -> dict[str, Any]:
    """Erstellt eine Dry-Run-Vorschau fuer einen Topic-Merge."""
    cid = str(chat_id or "").strip()
    if not cid:
        raise ValueError("Kein Forum-Chat angegeben.")
    sources = _normalize_source_ids(source_topic_ids)
    title_clean = str(target_title or "").strip()
    if len(title_clean) > 128:
        raise ValueError("Titel für das neue Ziel-Topic ist zu lang (max. 128 Zeichen).")

    alias_map = topic_manager.list_topics(cid)
    titles_map = db.load_topic_titles(cid).get(cid, {}) if db is not None else {}

    aliases_by_tid: dict[int, list[str]] = {}
    for alias, tid in alias_map.items():
        aliases_by_tid.setdefault(int(tid), []).append(alias)

    placeholders = ",".join("?" for _ in sources)
    with db._lock:
        vod_rows = db._conn.execute(
            f"""
            SELECT id, topic_id, message_id, message_ids_json, recorded_at, finished_at, title
            FROM vod_index
            WHERE topic_id IN ({placeholders})
              AND (forum_chat_id IS NULL OR forum_chat_id = '' OR forum_chat_id = ?)
            """,
            [*sources, cid],
        ).fetchall()

        status_ph = ",".join("?" for _ in ACTIVE_UPLOAD_STATUSES)
        active_job_rows = db._conn.execute(
            f"""
            SELECT key, job_id, status, stage, topic_id
            FROM jobs
            WHERE topic_id IN ({placeholders}) AND status IN ({status_ph})
            """,
            [*sources, *ACTIVE_UPLOAD_STATUSES],
        ).fetchall()

        running_merge = db._conn.execute(
            "SELECT id, target_title FROM topic_merge_jobs WHERE chat_id = ? AND status = 'running' LIMIT 1",
            (cid,),
        ).fetchone()

    vods_by_tid: dict[int, list[dict[str, Any]]] = {tid: [] for tid in sources}
    total_messages = 0
    for row in vod_rows:
        tid = int(row["topic_id"])
        mids = _parse_msg_ids(row["message_ids_json"], int(row["message_id"]))
        vods_by_tid.setdefault(tid, []).append({
            "id": int(row["id"]),
            "topic_id": tid,
            "message_id": int(row["message_id"]),
            "message_ids": mids,
            "recorded_at": str(row["recorded_at"] or ""),
            "finished_at": str(row["finished_at"] or ""),
        })
        total_messages += len(mids)

    missing = [
        tid for tid in sources
        if tid not in aliases_by_tid and tid not in titles_map and not vods_by_tid.get(tid)
    ]
    if missing:
        raise ValueError(f"Unbekannte Topic-ID(s): {', '.join(str(x) for x in missing)}.")

    source_details: list[dict[str, Any]] = []
    all_alias_candidates: list[str] = []
    for tid in sources:
        aliases = sorted(aliases_by_tid.get(tid, []), key=lambda a: a.lower())
        name = titles_map.get(tid) or _pick_display_name(aliases) or f"Topic #{tid}"
        vod_list = vods_by_tid.get(tid, [])
        msg_cnt = sum(len(v["message_ids"]) for v in vod_list)
        source_details.append({
            "topic_id": tid,
            "name": name,
            "aliases": aliases,
            "vod_count": len(vod_list),
            "message_count": msg_cnt,
        })
        all_alias_candidates.extend(aliases)
        if titles_map.get(tid):
            all_alias_candidates.append(titles_map[tid])

    suggested_title = title_clean or (source_details[0]["name"] if source_details else "")
    if suggested_title:
        all_alias_candidates.insert(0, suggested_title)

    warnings: list[str] = []
    # Pruefen, ob target_title case-insensitiv bereits einem anderen, unbeteiligten Topic gehoert
    if suggested_title:
        target_cf = suggested_title.casefold()
        for alias, tid in alias_map.items():
            if alias.strip().casefold() == target_cf and int(tid) not in sources:
                warnings.append(
                    f"Der Name '{suggested_title}' ist bereits als Alias dem anderen Topic #{tid} zugeordnet."
                )
                break

    active_jobs = [
        {
            "key": row["key"],
            "job_id": row["job_id"],
            "status": row["status"],
            "stage": row["stage"],
            "topic_id": int(row["topic_id"]),
        }
        for row in active_job_rows
    ]
    if active_jobs:
        warnings.append(
            f"{len(active_jobs)} aktiver Upload-Job auf einem Quell-Topic – bitte warten, bis dieser abgeschlossen ist."
        )
    if running_merge is not None:
        warnings.append(
            f"Es läuft bereits ein Merge (#{running_merge['id']} · '{running_merge['target_title']}')."
        )

    can_merge = not active_jobs and running_merge is None and not any(
        "anderen Topic #" in w for w in warnings
    )

    return {
        "chat_id": cid,
        "source_topics": source_details,
        "source_topic_ids": sources,
        "suggested_title": suggested_title,
        "merged_aliases": _dedup_aliases(all_alias_candidates),
        "total_vods": len(vod_rows),
        "total_messages": total_messages,
        "active_jobs": active_jobs,
        "running_merge_id": int(running_merge["id"]) if running_merge is not None else None,
        "warnings": warnings,
        "can_merge": can_merge,
    }


class TopicMergeCoordinator:
    """Verwaltet asynchrone Topic-Merges, Manual-Indexer-Guard, Abort und Cleanup."""

    def __init__(self, throttle_seconds: float = 0.35) -> None:
        self.throttle_seconds = max(0.0, float(throttle_seconds))
        self._active_targets: set[tuple[str, int]] = set()
        self._tasks: dict[int, asyncio.Task] = {}

    def is_active_merge_target(self, db, chat_id: str, topic_id: int) -> bool:
        """True, wenn gerade ein Merge in dieses Ziel-Topic weiterleitet."""
        tid = int(topic_id or 0)
        if tid <= 0:
            return False
        cid = str(chat_id or "").strip()
        if (cid, tid) in self._active_targets:
            return True
        if db is None:
            return False
        try:
            with db._lock:
                row = db._conn.execute(
                    """
                    SELECT 1 FROM topic_merge_jobs
                    WHERE target_topic_id = ? AND status = 'running'
                      AND (? = '' OR chat_id = ?)
                    LIMIT 1
                    """,
                    (tid, cid, cid),
                ).fetchone()
                return row is not None
        except Exception:
            return False

    def get_status(self, db, chat_id: Optional[str] = None, limit: int = 10) -> dict[str, Any]:
        if db is None:
            return {"active": None, "recent": []}
        cid = str(chat_id or "").strip()
        with db._lock:
            if cid:
                rows = db._conn.execute(
                    "SELECT * FROM topic_merge_jobs WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
                    (cid, max(1, int(limit))),
                ).fetchall()
            else:
                rows = db._conn.execute(
                    "SELECT * FROM topic_merge_jobs ORDER BY id DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
        jobs = [_serialize_merge_job(r) for r in rows]
        active = next((j for j in jobs if j["status"] == "running"), None)
        return {"active": active, "recent": jobs}

    async def start_merge(
        self,
        db,
        topic_manager,
        client,
        chat_id: str,
        source_topic_ids: list[int],
        target_title: str,
        *,
        topic_index_manager=None,
        wait: bool = False,
    ) -> dict[str, Any]:
        """Erstellt ein neues Ziel-Topic und startet die chronologische Weiterleitung."""
        if db is None:
            raise RuntimeError("SQLite-Backend nicht aktiv.")
        if client is None:
            raise RuntimeError("Telegram-Client ist noch nicht verbunden.")

        title = str(target_title or "").strip()
        if not title:
            raise ValueError("Bitte einen Titel für das neue Ziel-Topic angeben.")

        preview = preview_topic_merge(db, topic_manager, chat_id, source_topic_ids, title)
        if not preview["can_merge"]:
            raise RuntimeError(preview["warnings"][0] if preview["warnings"] else "Merge derzeit blockiert.")

        cid = preview["chat_id"]
        sources = preview["source_topic_ids"]

        # 1. Neues Forum-Topic in Telegram anlegen (Aliase bleiben bis zum Cutover unveraendert)
        target_topic_id = await topic_manager._create_forum_topic(client, cid, title)
        self._active_targets.add((cid, int(target_topic_id)))

        # 2. Merge-Job + chronologisch sortierte VOD-Items in SQLite persistieren
        placeholders = ",".join("?" for _ in sources)
        now = _utcnow()
        try:
            with db._lock:
                vod_rows = db._conn.execute(
                    f"""
                    SELECT id, topic_id, message_id, message_ids_json, recorded_at, finished_at
                    FROM vod_index
                    WHERE topic_id IN ({placeholders})
                      AND (forum_chat_id IS NULL OR forum_chat_id = '' OR forum_chat_id = ?)
                    """,
                    [*sources, cid],
                ).fetchall()

                ordered_items = []
                total_messages = 0
                for row in vod_rows:
                    mids = _parse_msg_ids(row["message_ids_json"], int(row["message_id"]))
                    rec = str(row["recorded_at"] or "")
                    fin = str(row["finished_at"] or "")
                    sort_key = f"{rec or fin}|{fin}|{int(row['message_id']):012d}"
                    ordered_items.append((
                        int(row["id"]),
                        int(row["topic_id"]),
                        int(row["message_id"]),
                        json.dumps(mids),
                        sort_key,
                    ))
                    total_messages += len(mids)
                ordered_items.sort(key=lambda x: x[4])

                db._conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = db._conn.execute(
                        """
                        INSERT INTO topic_merge_jobs (
                            chat_id, source_topic_ids_json, target_topic_id, target_title,
                            status, total_vods, forwarded_vods, total_messages, forwarded_messages,
                            cleanup_status, error, created_at, updated_at, completed_at
                        ) VALUES (?, ?, ?, ?, 'running', ?, 0, ?, 0, 'pending', NULL, ?, ?, NULL)
                        """,
                        (
                            cid,
                            json.dumps(sources),
                            int(target_topic_id),
                            title,
                            len(ordered_items),
                            total_messages,
                            now,
                            now,
                        ),
                    )
                    merge_id = int(cur.lastrowid)
                    if ordered_items:
                        db._conn.executemany(
                            """
                            INSERT INTO topic_merge_items (
                                merge_id, vod_id, source_topic_id, source_message_id,
                                source_message_ids_json, sort_key, status, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                            """,
                            [(merge_id, vid, stid, smid, smids, skey, now) for vid, stid, smid, smids, skey in ordered_items],
                        )
                    db._conn.commit()
                except Exception:
                    db._conn.rollback()
                    raise
        except Exception:
            self._active_targets.discard((cid, int(target_topic_id)))
            raise

        task = asyncio.create_task(
            self._run_merge_job(
                db,
                topic_manager,
                client,
                merge_id,
                topic_index_manager=topic_index_manager,
            )
        )
        self._tasks[merge_id] = task
        if wait:
            await task

        with db._lock:
            row = db._conn.execute("SELECT * FROM topic_merge_jobs WHERE id = ?", (merge_id,)).fetchone()
        return _serialize_merge_job(row)

    async def resume_merge(
        self,
        db,
        topic_manager,
        client,
        merge_id: int,
        *,
        topic_index_manager=None,
        wait: bool = False,
    ) -> dict[str, Any]:
        """Setzt einen unterbrochenen oder fehlgeschlagenen Merge nahtlos fort."""
        if db is None:
            raise RuntimeError("SQLite-Backend nicht aktiv.")
        if client is None:
            raise RuntimeError("Telegram-Client ist noch nicht verbunden.")

        mid = int(merge_id)
        if mid in self._tasks and not self._tasks[mid].done():
            raise RuntimeError("Dieser Merge läuft bereits.")

        with db._lock:
            row = db._conn.execute("SELECT * FROM topic_merge_jobs WHERE id = ?", (mid,)).fetchone()
            if row is None:
                raise LookupError("Merge-Job nicht gefunden.")
            if row["status"] in ("completed", "aborted"):
                raise ValueError(f"Merge #{mid} ist bereits '{row['status']}' und kann nicht fortgesetzt werden.")
            cid = str(row["chat_id"])
            target_tid = int(row["target_topic_id"])
            db._conn.execute(
                "UPDATE topic_merge_jobs SET status = 'running', error = NULL, updated_at = ? WHERE id = ?",
                (_utcnow(), mid),
            )
            db._conn.commit()

        self._active_targets.add((cid, target_tid))
        task = asyncio.create_task(
            self._run_merge_job(
                db,
                topic_manager,
                client,
                mid,
                topic_index_manager=topic_index_manager,
            )
        )
        self._tasks[mid] = task
        if wait:
            await task

        with db._lock:
            updated = db._conn.execute("SELECT * FROM topic_merge_jobs WHERE id = ?", (mid,)).fetchone()
        return _serialize_merge_job(updated)

    async def _run_merge_job(
        self,
        db,
        topic_manager,
        client,
        merge_id: int,
        *,
        topic_index_manager=None,
    ) -> None:
        with db._lock:
            job_row = db._conn.execute("SELECT * FROM topic_merge_jobs WHERE id = ?", (merge_id,)).fetchone()
        if job_row is None:
            return
        cid = str(job_row["chat_id"])
        target_tid = int(job_row["target_topic_id"])
        target_title = str(job_row["target_title"])
        sources = [int(x) for x in json.loads(job_row["source_topic_ids_json"] or "[]")]
        self._active_targets.add((cid, target_tid))

        try:
            with db._lock:
                pending = db._conn.execute(
                    """
                    SELECT vod_id, source_topic_id, source_message_id, source_message_ids_json
                    FROM topic_merge_items
                    WHERE merge_id = ? AND status != 'forwarded'
                    ORDER BY sort_key ASC, vod_id ASC
                    """,
                    (merge_id,),
                ).fetchall()

            for item in pending:
                vod_id = int(item["vod_id"])
                mids = _parse_msg_ids(item["source_message_ids_json"], int(item["source_message_id"]))
                forwarded_ids = await topic_manager.forward_messages_to_topic(
                    client,
                    cid,
                    cid,
                    mids,
                    target_tid,
                    drop_author=True,
                )
                if len(forwarded_ids) != len(mids):
                    raise RuntimeError(
                        f"Weiterleitung für VOD #{vod_id} lieferte {len(forwarded_ids)} statt {len(mids)} Message-IDs."
                    )
                now = _utcnow()
                with db._lock:
                    db._conn.execute("BEGIN IMMEDIATE")
                    try:
                        db._conn.execute(
                            """
                            UPDATE topic_merge_items
                            SET target_message_id = ?, target_message_ids_json = ?,
                                status = 'forwarded', error = NULL, updated_at = ?
                            WHERE merge_id = ? AND vod_id = ?
                            """,
                            (int(forwarded_ids[0]), json.dumps(forwarded_ids), now, merge_id, vod_id),
                        )
                        db._conn.execute(
                            """
                            UPDATE topic_merge_jobs
                            SET forwarded_vods = forwarded_vods + 1,
                                forwarded_messages = forwarded_messages + ?,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (len(forwarded_ids), now, merge_id),
                        )
                        db._conn.commit()
                    except Exception:
                        db._conn.rollback()
                        raise
                if self.throttle_seconds > 0:
                    await asyncio.sleep(self.throttle_seconds)

            # Alle VODs weitergeleitet -> atomarer Cutover in SQLite
            await asyncio.to_thread(
                self._finalize_cutover,
                db,
                topic_manager,
                merge_id,
                cid,
                sources,
                target_tid,
                target_title,
            )
            logger.info(
                "Topic-Merge #%d abgeschlossen: %s -> Topic #%d ('%s').",
                merge_id,
                sources,
                target_tid,
                target_title,
            )
            if topic_index_manager is not None and getattr(topic_index_manager, "enabled", False):
                try:
                    await topic_index_manager.refresh_topic(
                        client,
                        cid,
                        target_tid,
                        topic_name=target_title,
                    )
                except Exception as exc:
                    logger.warning("Konnte gepinnten Topic-Index nach Merge #%d nicht aktualisieren: %s", merge_id, exc)
        except asyncio.CancelledError:
            with db._lock:
                cur_row = db._conn.execute("SELECT status FROM topic_merge_jobs WHERE id = ?", (merge_id,)).fetchone()
                if cur_row and cur_row["status"] == "running":
                    db._conn.execute(
                        "UPDATE topic_merge_jobs SET status = 'failed', error = 'Abgebrochen.', updated_at = ? WHERE id = ?",
                        (_utcnow(), merge_id),
                    )
                    db._conn.commit()
            raise
        except Exception as exc:
            logger.exception("Topic-Merge #%d fehlgeschlagen: %s", merge_id, exc)
            with db._lock:
                db._conn.execute(
                    "UPDATE topic_merge_jobs SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                    (str(exc), _utcnow(), merge_id),
                )
                db._conn.commit()
        finally:
            self._active_targets.discard((cid, target_tid))
            self._tasks.pop(merge_id, None)

    @staticmethod
    def _finalize_cutover(
        db,
        topic_manager,
        merge_id: int,
        chat_id: str,
        source_topic_ids: list[int],
        target_topic_id: int,
        target_title: str,
    ) -> None:
        """Atomarer Cutover aller DB-Tabellen nach vollstaendiger Weiterleitung."""
        cid = str(chat_id)
        dst = int(target_topic_id)
        sources = sorted({int(s) for s in source_topic_ids if int(s) > 0 and int(s) != dst})
        now = _utcnow()
        placeholders = ",".join("?" for _ in sources)

        with db._lock:
            db._conn.execute("BEGIN IMMEDIATE")
            try:
                # 1. vod_index auf neue topic_id + weitergeleitete message_ids umschreiben
                items = db._conn.execute(
                    """
                    SELECT vod_id, source_topic_id, source_message_id, target_message_id, target_message_ids_json
                    FROM topic_merge_items
                    WHERE merge_id = ? AND status = 'forwarded'
                    """,
                    (merge_id,),
                ).fetchall()

                msg_remap: dict[tuple[int, int], int] = {}
                for it in items:
                    new_mid = int(it["target_message_id"])
                    new_mids_json = str(it["target_message_ids_json"] or json.dumps([new_mid]))
                    msg_remap[(int(it["source_topic_id"]), int(it["source_message_id"]))] = new_mid
                    db._conn.execute(
                        """
                        UPDATE vod_index
                        SET forum_chat_id = ?, topic_id = ?, message_id = ?,
                            message_ids_json = ?, topic_name = ?, direct_url = ''
                        WHERE id = ?
                        """,
                        (cid, dst, new_mid, new_mids_json, target_title, int(it["vod_id"])),
                    )

                # 2. Bestehende Aliase + alte topic_meta-Titel + neuen Titel auf dst zusammenfuehren
                alias_rows = db._conn.execute(
                    f"SELECT alias FROM topics WHERE chat_id = ? AND topic_id IN ({placeholders})",
                    [cid, *sources],
                ).fetchall()
                title_rows = db._conn.execute(
                    f"SELECT title FROM topic_meta WHERE chat_id = ? AND topic_id IN ({placeholders})",
                    [cid, *sources],
                ).fetchall()
                existing_other = db._conn.execute(
                    f"SELECT alias FROM topics WHERE chat_id = ? AND topic_id NOT IN ({placeholders})",
                    [cid, *sources],
                ).fetchall()
                occupied_cf = {str(r["alias"]).strip().casefold() for r in existing_other}

                candidates = [target_title]
                candidates.extend(str(r["title"]) for r in title_rows)
                candidates.extend(str(r["alias"]) for r in alias_rows)
                merged_aliases = _dedup_aliases(candidates)

                db._conn.execute(
                    f"DELETE FROM topics WHERE chat_id = ? AND topic_id IN ({placeholders})",
                    [cid, *sources],
                )
                for alias in merged_aliases:
                    if alias.casefold() in occupied_cf:
                        continue
                    db._conn.execute(
                        "INSERT OR REPLACE INTO topics (chat_id, alias, topic_id) VALUES (?, ?, ?)",
                        (cid, alias, dst),
                    )

                # 3. topic_meta aktualisieren
                db._conn.execute(
                    f"DELETE FROM topic_meta WHERE chat_id = ? AND topic_id IN ({placeholders})",
                    [cid, *sources],
                )
                db._conn.execute(
                    """
                    INSERT INTO topic_meta (chat_id, topic_id, title, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(chat_id, topic_id) DO UPDATE SET
                        title = excluded.title,
                        updated_at = excluded.updated_at
                    """,
                    (cid, dst, target_title[:128], now),
                )

                # 4. topic_redirects speichern (inkl. Ketten-Kompression)
                db._conn.execute(
                    f"""
                    UPDATE topic_redirects
                    SET target_topic_id = ?, merged_at = ?
                    WHERE chat_id = ? AND target_topic_id IN ({placeholders})
                    """,
                    [dst, now, cid, *sources],
                )
                db._conn.execute(
                    "DELETE FROM topic_redirects WHERE chat_id = ? AND source_topic_id = ?",
                    (cid, dst),
                )
                for src in sources:
                    db._conn.execute(
                        """
                        INSERT INTO topic_redirects (chat_id, source_topic_id, target_topic_id, mode, merged_at)
                        VALUES (?, ?, ?, 'forward_new', ?)
                        ON CONFLICT(chat_id, source_topic_id) DO UPDATE SET
                            target_topic_id = excluded.target_topic_id,
                            mode = excluded.mode,
                            merged_at = excluded.merged_at
                        """,
                        (cid, src, dst, now),
                    )

                # 5. Jobs & Duplicate-Pairs & alte Topic-Index-Pins nachziehen
                db._conn.execute(
                    f"UPDATE jobs SET topic_id = ?, updated_at = ? WHERE topic_id IN ({placeholders})",
                    [dst, now, *sources],
                )

                dup_rows = db._conn.execute(
                    f"""
                    SELECT id, a_topic_id, a_message_id, b_topic_id, b_message_id
                    FROM archive_duplicate_pairs
                    WHERE a_topic_id IN ({placeholders}) OR b_topic_id IN ({placeholders})
                    """,
                    [*sources, *sources],
                ).fetchall()
                for dr in dup_rows:
                    a_tid, a_mid = int(dr["a_topic_id"]), int(dr["a_message_id"])
                    b_tid, b_mid = int(dr["b_topic_id"]), int(dr["b_message_id"])
                    if a_tid in sources:
                        a_mid = msg_remap.get((a_tid, a_mid), a_mid)
                        a_tid = dst
                    if b_tid in sources:
                        b_mid = msg_remap.get((b_tid, b_mid), b_mid)
                        b_tid = dst
                    db._conn.execute(
                        """
                        UPDATE archive_duplicate_pairs
                        SET a_topic_id = ?, a_message_id = ?, b_topic_id = ?, b_message_id = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (a_tid, a_mid, b_tid, b_mid, now, int(dr["id"])),
                    )

                db._conn.execute(
                    f"DELETE FROM topic_index_messages WHERE forum_chat_id = ? AND topic_id IN ({placeholders})",
                    [cid, *sources],
                )

                # 6. Merge-Job abschliessen
                db._conn.execute(
                    """
                    UPDATE topic_merge_jobs
                    SET status = 'completed', error = NULL, updated_at = ?, completed_at = ?
                    WHERE id = ?
                    """,
                    (now, now, merge_id),
                )
                db._conn.commit()
            except Exception:
                db._conn.rollback()
                raise

        # TopicManager-Cache & topics_cache.json synchronisieren
        topic_manager.cache = db.load_topics()
        topic_manager._save_cache()

    async def abort_merge(
        self,
        db,
        topic_manager,
        client,
        merge_id: int,
        *,
        delete_target_topic: bool = True,
    ) -> dict[str, Any]:
        """Bricht einen laufenden/fehlgeschlagenen Merge ab und verwirft optional das neue Ziel-Topic."""
        if db is None:
            raise RuntimeError("SQLite-Backend nicht aktiv.")
        mid = int(merge_id)
        with db._lock:
            row = db._conn.execute("SELECT * FROM topic_merge_jobs WHERE id = ?", (mid,)).fetchone()
        if row is None:
            raise LookupError("Merge-Job nicht gefunden.")
        if row["status"] == "completed":
            raise ValueError("Abgeschlossener Merge kann nicht mehr abgebrochen werden.")

        task = self._tasks.pop(mid, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        cid = str(row["chat_id"])
        target_tid = int(row["target_topic_id"] or 0)
        self._active_targets.discard((cid, target_tid))

        tg_deleted = False
        tg_error = None
        if delete_target_topic and target_tid > 0 and client is not None:
            try:
                await topic_manager.delete_forum_topic(client, cid, target_tid)
                tg_deleted = True
            except Exception as exc:
                tg_error = str(exc)
                logger.warning("Konnte abgebrochenes Ziel-Topic #%d nicht in Telegram löschen: %s", target_tid, exc)

        if target_tid > 0:
            db.delete_topic_title(cid, target_tid)
        with db._lock:
            db._conn.execute(
                "UPDATE topic_merge_jobs SET status = 'aborted', updated_at = ? WHERE id = ?",
                (_utcnow(), mid),
            )
            db._conn.commit()
            updated = db._conn.execute("SELECT * FROM topic_merge_jobs WHERE id = ?", (mid,)).fetchone()

        return {
            "job": _serialize_merge_job(updated),
            "target_deleted": tg_deleted,
            "telegram_error": tg_error,
        }

    async def cleanup_source_topics(
        self,
        db,
        topic_manager,
        client,
        merge_id: int,
        *,
        action: str = "close",
    ) -> dict[str, Any]:
        """Schliesst oder loescht die alten Quell-Topics in Telegram nach abgeschlossenem Merge."""
        if db is None:
            raise RuntimeError("SQLite-Backend nicht aktiv.")
        if client is None:
            raise RuntimeError("Telegram-Client ist noch nicht verbunden.")
        act = str(action or "close").strip().lower()
        if act not in ("close", "delete"):
            raise ValueError("action muss 'close' oder 'delete' sein.")

        mid = int(merge_id)
        with db._lock:
            row = db._conn.execute("SELECT * FROM topic_merge_jobs WHERE id = ?", (mid,)).fetchone()
        if row is None:
            raise LookupError("Merge-Job nicht gefunden.")
        if row["status"] != "completed":
            raise ValueError("Aufräumen ist erst nach abgeschlossenem Merge erlaubt.")

        cid = str(row["chat_id"])
        sources = [int(x) for x in json.loads(row["source_topic_ids_json"] or "[]")]
        results: list[dict[str, Any]] = []
        ok_count = 0
        for tid in sources:
            try:
                if act == "delete":
                    await topic_manager.delete_forum_topic(client, cid, tid)
                else:
                    await topic_manager.close_forum_topic(client, cid, tid)
                results.append({"topic_id": tid, "ok": True, "action": act})
                ok_count += 1
            except Exception as exc:
                logger.warning("Cleanup (%s) für Quell-Topic #%d fehlgeschlagen: %s", act, tid, exc)
                results.append({"topic_id": tid, "ok": False, "action": act, "error": str(exc)})

        if ok_count == len(sources):
            cleanup_status = "deleted" if act == "delete" else "closed"
        elif ok_count > 0:
            cleanup_status = "partial"
        else:
            cleanup_status = str(row["cleanup_status"] or "pending")

        with db._lock:
            db._conn.execute(
                "UPDATE topic_merge_jobs SET cleanup_status = ?, updated_at = ? WHERE id = ?",
                (cleanup_status, _utcnow(), mid),
            )
            db._conn.commit()
            updated = db._conn.execute("SELECT * FROM topic_merge_jobs WHERE id = ?", (mid,)).fetchone()

        return {
            "job": _serialize_merge_job(updated),
            "action": act,
            "results": results,
        }


merge_coordinator = TopicMergeCoordinator()
