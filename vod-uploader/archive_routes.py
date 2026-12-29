"""HTTP-Handler fuer die Archiv-Pflege (/voduploader/archive, Issue #17)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from aiohttp import web

import archive_maintenance as archive_maint


def make_archive_handlers(ctx) -> dict:
    """Erzeugt die aiohttp-Handler und den Scan-Status fuer die Archiv-Pflege."""

    scan_state: dict = {
        "task": None,
        "running": False,
        "started_at": None,
        "finished_at": None,
        "last_error": None,
        "last_result": None,
    }

    def _require_state_db():
        if ctx.STATE_DB is None:
            return None, ctx._json_error("SQLite-Backend nicht aktiv.", 400)
        return ctx.STATE_DB, None

    async def handle_archive_page(request):
        if not ctx.get_authed_session(request):
            raise web.HTTPFound("/voduploader")
        return web.Response(text=ctx.ARCHIVE_HTML, content_type="text/html")

    async def handle_archive_duplicates_status(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        db, err = _require_state_db()
        if err:
            return err
        last_meta = archive_maint.get_last_scan_meta(db)
        return web.json_response({
            "running": bool(scan_state["running"]),
            "started_at": scan_state["started_at"],
            "finished_at": scan_state["finished_at"] or (last_meta.get("finished_at") if last_meta else None),
            "last_error": scan_state["last_error"],
            "last_result": scan_state["last_result"] or last_meta,
        })

    async def _run_archive_dup_scan(
        db,
        *,
        cross_source_only: bool,
        window_hours: float,
        duration_tolerance_sec: float,
        size_tolerance_pct: float,
    ):
        scan_state["running"] = True
        scan_state["started_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        scan_state["last_error"] = None
        try:
            res = await asyncio.to_thread(
                archive_maint.scan_duplicates,
                db,
                cross_source_only=cross_source_only,
                window_hours=window_hours,
                duration_tolerance_sec=duration_tolerance_sec,
                size_tolerance_pct=size_tolerance_pct,
                channel_username=ctx.TELEGRAM_CHANNEL_USERNAME,
            )
            scan_state["last_result"] = res
            scan_state["finished_at"] = res.get("finished_at")
            ctx.logger.info(
                "Archiv-Duplikat-Scan abgeschlossen: %d VODs, %d Paare (%d Cross-Source).",
                res["scanned_vods"],
                res["total_pairs"],
                res["cross_source_pairs"],
            )
        except Exception as exc:
            scan_state["last_error"] = str(exc)
            ctx.logger.exception("Archiv-Duplikat-Scan fehlgeschlagen: %s", exc)
        finally:
            scan_state["running"] = False

    async def handle_archive_duplicates_scan(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        db, err = _require_state_db()
        if err:
            return err
        if scan_state["running"]:
            return ctx._json_error("Scan läuft bereits.", 409)
        try:
            body = await request.json() if request.can_read_body else {}
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        cross_only = bool(body.get("cross_source_only", True))
        try:
            window_hours = max(1.0, min(168.0, float(body.get("window_hours", 24))))
            dur_tol = max(15.0, min(1800.0, float(body.get("duration_tolerance_sec", 120))))
            sz_tol = max(1.0, min(50.0, float(body.get("size_tolerance_pct", 10))))
        except (TypeError, ValueError):
            return ctx._json_error("Ungültige Scan-Parameter.", 400)

        scan_state["task"] = asyncio.create_task(
            _run_archive_dup_scan(
                db,
                cross_source_only=cross_only,
                window_hours=window_hours,
                duration_tolerance_sec=dur_tol,
                size_tolerance_pct=sz_tol,
            )
        )
        return web.json_response({"started": True, "cross_source_only": cross_only}, status=202)

    async def handle_archive_duplicates_list(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        db, err = _require_state_db()
        if err:
            return err
        scope = (request.query.get("scope") or "cross").strip().lower()
        if scope not in ("cross", "all"):
            scope = "cross"
        status = (request.query.get("status") or "open").strip().lower()
        if status not in ("open", "ignored", "resolved", "all"):
            status = "open"
        try:
            offset = max(0, int(request.query.get("offset", "0")))
            limit = max(1, min(200, int(request.query.get("limit", "50"))))
        except ValueError:
            return ctx._json_error("Ungültige Pagination-Parameter.", 400)
        data = await asyncio.to_thread(
            archive_maint.list_duplicates,
            db,
            scope=scope,
            status=status,
            offset=offset,
            limit=limit,
        )
        return web.json_response(data)

    async def handle_archive_duplicate_ignore(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        db, err = _require_state_db()
        if err:
            return err
        try:
            pair_id = int(request.match_info.get("id", "0"))
        except ValueError:
            return ctx._json_error("Ungültige Paar-ID.", 400)
        ok = await asyncio.to_thread(archive_maint.set_duplicate_status, db, pair_id, "ignored")
        if not ok:
            return ctx._json_error("Paar nicht gefunden.", 404)
        return web.json_response({"ok": True, "id": pair_id, "status": "ignored"})

    async def handle_archive_duplicate_remove(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        db, err = _require_state_db()
        if err:
            return err
        try:
            pair_id = int(request.match_info.get("id", "0"))
        except ValueError:
            return ctx._json_error("Ungültige Paar-ID.", 400)
        try:
            body = await request.json()
        except Exception:
            return ctx._json_error("Ungültige Anfrage.", 400)
        side = str((body or {}).get("side") or "").strip().lower()
        delete_tg = bool((body or {}).get("delete_telegram", False))
        if side not in ("a", "b"):
            return ctx._json_error("side muss 'a' oder 'b' sein.", 400)
        pair = await asyncio.to_thread(archive_maint.get_duplicate_pair, db, pair_id)
        if not pair:
            return ctx._json_error("Paar nicht gefunden.", 404)
        target = pair[side]
        tid = int(target.get("topic_id") or 0)
        mid = int(target.get("message_id") or 0)
        msg_ids = target.get("message_ids") or ([mid] if mid > 0 else [])

        tg_deleted = 0
        tg_error = None
        if delete_tg:
            client = ctx.state.telegram_client
            chat_ref = str(target.get("forum_chat_id") or ctx.DEFAULT_FORUM_CHAT_ID or "").strip()
            if not client or not chat_ref or not msg_ids:
                tg_error = "Telegram-Client oder Ziel-Chat nicht verfügbar."
            else:
                try:
                    peer = int(chat_ref) if chat_ref.lstrip("-").isdigit() else chat_ref
                    await client.delete_messages(peer, [int(m) for m in msg_ids])
                    tg_deleted = len(msg_ids)
                except Exception as exc:
                    tg_error = str(exc)
                    ctx.logger.warning(
                        "Konnte Telegram-Nachrichten %s in %s nicht löschen: %s",
                        msg_ids,
                        chat_ref,
                        exc,
                    )

        res = await asyncio.to_thread(archive_maint.remove_vod_from_index, db, tid, mid)
        return web.json_response({
            "ok": True,
            "id": pair_id,
            "side": side,
            "deleted_vods": res["deleted_vods"],
            "resolved_pairs": res["resolved_pairs"],
            "telegram_deleted": tg_deleted,
            "telegram_error": tg_error,
        })

    async def handle_archive_unmapped_list(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        db, err = _require_state_db()
        if err:
            return err
        try:
            chat_id = ctx.resolve_topic_chat(request.query.get("chat_id"))
            limit = max(1, min(300, int(request.query.get("limit", "100"))))
        except ValueError as exc:
            return ctx._json_error(str(exc), 400)
        data = await asyncio.to_thread(
            archive_maint.list_unmapped_streamers,
            db,
            chat_id,
            limit=limit,
            channel_username=ctx.TELEGRAM_CHANNEL_USERNAME,
        )
        topics = await asyncio.to_thread(archive_maint.list_topics_for_dropdown, db, chat_id)
        data["chat_id"] = chat_id
        data["topics"] = topics
        return web.json_response(data)

    async def handle_archive_unmapped_map(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        db, err = _require_state_db()
        if err:
            return err
        try:
            body = await request.json()
        except Exception:
            return ctx._json_error("Ungültige Anfrage.", 400)
        alias = str((body or {}).get("alias") or "").strip()
        try:
            topic_id = int((body or {}).get("topic_id") or 0)
            chat_id = ctx.resolve_topic_chat((body or {}).get("chat_id"))
        except (TypeError, ValueError) as exc:
            return ctx._json_error(str(exc), 400)
        if not alias or topic_id <= 0:
            return ctx._json_error("alias und positive topic_id erforderlich.", 400)
        res = await asyncio.to_thread(
            archive_maint.map_unmapped_alias,
            db,
            chat_id,
            alias,
            topic_id,
            topic_manager=ctx.topic_manager,
        )
        return web.json_response({"ok": True, **res})

    return {
        "scan_state": scan_state,
        "_run_archive_dup_scan": _run_archive_dup_scan,
        "handle_archive_page": handle_archive_page,
        "handle_archive_duplicates_status": handle_archive_duplicates_status,
        "handle_archive_duplicates_scan": handle_archive_duplicates_scan,
        "handle_archive_duplicates_list": handle_archive_duplicates_list,
        "handle_archive_duplicate_ignore": handle_archive_duplicate_ignore,
        "handle_archive_duplicate_remove": handle_archive_duplicate_remove,
        "handle_archive_unmapped_list": handle_archive_unmapped_list,
        "handle_archive_unmapped_map": handle_archive_unmapped_map,
    }


def register_archive_routes(app: web.Application, handlers: dict) -> None:
    app.router.add_get("/voduploader/archive", handlers["handle_archive_page"])
    app.router.add_get("/voduploader/archive/", handlers["handle_archive_page"])
    app.router.add_get("/voduploader/api/archive/duplicates/status", handlers["handle_archive_duplicates_status"])
    app.router.add_post("/voduploader/api/archive/duplicates/scan", handlers["handle_archive_duplicates_scan"])
    app.router.add_get("/voduploader/api/archive/duplicates", handlers["handle_archive_duplicates_list"])
    app.router.add_post("/voduploader/api/archive/duplicates/{id}/ignore", handlers["handle_archive_duplicate_ignore"])
    app.router.add_post("/voduploader/api/archive/duplicates/{id}/remove", handlers["handle_archive_duplicate_remove"])
    app.router.add_get("/voduploader/api/archive/unmapped", handlers["handle_archive_unmapped_list"])
    app.router.add_post("/voduploader/api/archive/unmapped/map", handlers["handle_archive_unmapped_map"])
