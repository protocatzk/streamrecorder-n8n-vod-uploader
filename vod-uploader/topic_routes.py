"""HTTP-Handler und Hilfsfunktionen fuer die Topic-Verwaltung (/voduploader/topics)."""

from __future__ import annotations

from aiohttp import web

from auth_utils import build_topic_link
import topic_merge


def count_mapped_topics(topic_manager) -> int:
    """Anzahl eindeutiger Topic-IDs ueber alle Chats im Cache."""
    topic_ids = set()
    for chat_topics in topic_manager.cache.values():
        if isinstance(chat_topics, dict):
            topic_ids.update(
                tid for tid in chat_topics.values()
                if isinstance(tid, int) and not isinstance(tid, bool)
            )
    return len(topic_ids)


def topic_chat_ids(topic_manager, default_forum_chat_id) -> list[str]:
    chats = [
        str(key) for key, value in topic_manager.cache.items()
        if isinstance(value, dict)
    ]
    configured = str(default_forum_chat_id).strip() if default_forum_chat_id else ""
    if configured and configured not in chats:
        chats.insert(0, configured)
    return chats


def resolve_topic_chat(topic_manager, default_forum_chat_id, raw=None) -> str:
    configured = str(default_forum_chat_id).strip() if default_forum_chat_id else ""
    candidate = str(raw).strip() if raw not in (None, "") else ""
    chats = topic_chat_ids(topic_manager, default_forum_chat_id)
    if candidate:
        if candidate in chats or candidate == configured:
            return candidate
        raise ValueError("Unbekannter Chat.")
    if configured:
        return configured
    if chats:
        return chats[0]
    raise ValueError("Kein Forum-Chat konfiguriert.")


def validate_topic_name(value) -> str:
    name = str(value or "").strip()
    if not name:
        raise ValueError("Name darf nicht leer sein.")
    if len(name) > 128:
        raise ValueError("Name ist zu lang (max. 128 Zeichen).")
    return name


def find_alias(topic_manager, chat_id: str, name: str) -> str | None:
    """Sucht einen Alias case-insensitiv (wie das Smart-Matching des Bots)."""
    target = str(name or "").strip().casefold()
    for alias in topic_manager.list_topics(chat_id):
        if alias.strip().casefold() == target:
            return alias
    return None


def parse_topic_id(value) -> int:
    if isinstance(value, bool):
        raise ValueError("Topic-ID muss eine positive Ganzzahl sein.")
    if isinstance(value, int):
        topic_id = value
    else:
        text = str(value or "").strip()
        if not text.isdigit():
            raise ValueError("Topic-ID muss eine positive Ganzzahl sein.")
        topic_id = int(text)
    if topic_id <= 0:
        raise ValueError("Topic-ID muss eine positive Ganzzahl sein.")
    return topic_id


def choose_topic_display_name(aliases: list[str]) -> str:
    """Waehlt einen moeglichst lesbaren Alias als Anzeigenamen der Gruppe."""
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


def build_topics_payload(
    topic_manager,
    default_forum_chat_id,
    channel_username: str,
    chat_id: str,
) -> dict:
    groups: dict[int, list[str]] = {}
    for alias, topic_id in topic_manager.list_topics(chat_id).items():
        groups.setdefault(topic_id, []).append(alias)

    topics = []
    for topic_id, aliases in groups.items():
        aliases = sorted(aliases, key=lambda a: a.lower())
        topic_link = build_topic_link(channel_username, chat_id, topic_id)
        topics.append({
            "topic_id": topic_id,
            "name": choose_topic_display_name(aliases),
            "aliases": aliases,
            "link": topic_link,
        })
    topics.sort(key=lambda row: row["name"].lower())

    return {
        "chat_id": chat_id,
        "chats": topic_chat_ids(topic_manager, default_forum_chat_id),
        "forum_chat_id": str(default_forum_chat_id).strip() if default_forum_chat_id else "",
        "topics": topics,
        "alias_count": sum(len(row["aliases"]) for row in topics),
    }


def make_topic_handlers(ctx) -> dict:
    """Erzeugt die aiohttp-Handler fuer die Topic-Verwaltung mit dynamischem Kontextzugriff."""

    async def handle_topics_page(request):
        if not ctx.get_authed_session(request):
            raise web.HTTPFound("/voduploader")
        return web.Response(text=ctx.TOPICS_HTML, content_type="text/html")

    async def handle_topics_list(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        try:
            chat_id = ctx.resolve_topic_chat(request.query.get("chat_id"))
        except ValueError as exc:
            return ctx._json_error(str(exc))
        return web.json_response(ctx.build_topics_payload(chat_id))

    async def handle_topic_create(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        try:
            data = await request.json()
        except Exception:
            return ctx._json_error("Ungültige Anfrage.")
        if not isinstance(data, dict):
            return ctx._json_error("JSON-Objekt erwartet.")

        try:
            chat_id = ctx.resolve_topic_chat(data.get("chat_id"))
            name = validate_topic_name(data.get("name"))
            create_raw = data.get("create")
            create_in_telegram = (
                create_raw is True or str(create_raw).strip().lower() in ("true", "1", "yes")
            )

            existing_alias = ctx.find_alias(chat_id, name)
            existing_topic_id = (
                ctx.topic_manager.list_topics(chat_id).get(existing_alias)
                if existing_alias is not None else None
            )

            if create_in_telegram:
                if existing_alias is not None:
                    return ctx._json_error(
                        f"Der Name '{existing_alias}' existiert bereits "
                        f"(Topic {existing_topic_id}). Bitte einen anderen Namen wählen.",
                        409,
                    )
                if not ctx.state.telegram_client:
                    return ctx._json_error("Telegram-Client ist noch nicht verbunden.", 503)
                topic_id = await ctx.topic_manager.create_topic(
                    ctx.state.telegram_client, chat_id, name
                )
            else:
                topic_id = parse_topic_id(data.get("topic_id"))
                if existing_alias is not None and existing_topic_id != topic_id:
                    return ctx._json_error(
                        f"Der Name '{existing_alias}' ist bereits dem Topic "
                        f"{existing_topic_id} zugeordnet.",
                        409,
                    )
                ctx.topic_manager.add_alias(chat_id, name, topic_id)
        except ValueError as exc:
            return ctx._json_error(str(exc))
        except Exception as exc:
            ctx.logger.error(f"Topic konnte nicht erstellt werden: {exc}", exc_info=True)
            return ctx._json_error(f"Topic konnte nicht erstellt werden: {exc}", 502)

        ctx.logger.info(f"Topic-Verwaltung: '{name}' -> Topic {topic_id} hinzugefügt.")
        return web.json_response({"status": "ok", "topic_id": topic_id})

    async def handle_topic_update(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        try:
            data = await request.json()
        except Exception:
            return ctx._json_error("Ungültige Anfrage.")
        if not isinstance(data, dict):
            return ctx._json_error("JSON-Objekt erwartet.")

        try:
            chat_id = ctx.resolve_topic_chat(data.get("chat_id"))
            old_topic_id = parse_topic_id(data.get("topic_id"))
            new_topic_id = parse_topic_id(data.get("new_topic_id"))
        except ValueError as exc:
            return ctx._json_error(str(exc))

        existing_ids = set(ctx.topic_manager.list_topics(chat_id).values())
        if old_topic_id not in existing_ids:
            return ctx._json_error("Topic nicht gefunden.", 404)
        if new_topic_id != old_topic_id and new_topic_id in existing_ids:
            return ctx._json_error(
                f"Topic-ID {new_topic_id} existiert bereits. Bitte zuerst die andere Gruppe löschen.",
                409,
            )

        changed = ctx.topic_manager.remap_topic(chat_id, old_topic_id, new_topic_id)
        ctx.logger.info(
            f"Topic-Verwaltung: Topic {old_topic_id} -> {new_topic_id} "
            f"({changed} Alias(e) aktualisiert)."
        )
        return web.json_response({"status": "ok", "changed": changed})

    async def handle_topic_delete(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        try:
            chat_id = ctx.resolve_topic_chat(request.query.get("chat_id"))
            topic_id = parse_topic_id(request.query.get("topic_id"))
        except ValueError as exc:
            return ctx._json_error(str(exc))

        removed = ctx.topic_manager.delete_topic(chat_id, topic_id)
        if not removed:
            return ctx._json_error("Topic nicht gefunden.", 404)
        ctx.logger.info(f"Topic-Verwaltung: Topic {topic_id} mit {removed} Alias(en) gelöscht.")
        return web.json_response({"status": "ok", "removed": removed})

    async def handle_topic_alias_create(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        try:
            data = await request.json()
        except Exception:
            return ctx._json_error("Ungültige Anfrage.")
        if not isinstance(data, dict):
            return ctx._json_error("JSON-Objekt erwartet.")

        try:
            chat_id = ctx.resolve_topic_chat(data.get("chat_id"))
            name = validate_topic_name(data.get("name"))
            topic_id = parse_topic_id(data.get("topic_id"))
        except ValueError as exc:
            return ctx._json_error(str(exc))

        existing_alias = ctx.find_alias(chat_id, name)
        existing = (
            ctx.topic_manager.list_topics(chat_id).get(existing_alias)
            if existing_alias is not None else None
        )
        if existing is not None and existing != topic_id:
            return ctx._json_error(
                f"Der Name '{existing_alias}' ist bereits dem Topic {existing} zugeordnet.",
                409,
            )
        ctx.topic_manager.add_alias(chat_id, name, topic_id)
        ctx.logger.info(f"Topic-Verwaltung: Alias '{name}' -> Topic {topic_id} hinzugefügt.")
        return web.json_response({"status": "ok"})

    async def handle_topic_alias_delete(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        try:
            chat_id = ctx.resolve_topic_chat(request.query.get("chat_id"))
            name = validate_topic_name(request.query.get("name"))
        except ValueError as exc:
            return ctx._json_error(str(exc))

        if not ctx.topic_manager.remove_alias(chat_id, name):
            return ctx._json_error("Alias nicht gefunden.", 404)
        ctx.logger.info(f"Topic-Verwaltung: Alias '{name}' entfernt.")
        return web.json_response({"status": "ok"})

    async def handle_topic_merge_preview(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        if getattr(ctx, "STATE_DB", None) is None:
            return ctx._json_error("SQLite-Backend nicht aktiv.", 400)
        try:
            data = await request.json()
        except Exception:
            return ctx._json_error("Ungültige Anfrage.")
        if not isinstance(data, dict):
            return ctx._json_error("JSON-Objekt erwartet.")
        try:
            chat_id = ctx.resolve_topic_chat(data.get("chat_id"))
            preview = topic_merge.preview_topic_merge(
                ctx.STATE_DB,
                ctx.topic_manager,
                chat_id,
                data.get("source_topic_ids"),
                data.get("target_title", ""),
            )
        except ValueError as exc:
            return ctx._json_error(str(exc), 400)
        return web.json_response(preview)

    async def handle_topic_merge_start(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        if getattr(ctx, "STATE_DB", None) is None:
            return ctx._json_error("SQLite-Backend nicht aktiv.", 400)
        try:
            data = await request.json()
        except Exception:
            return ctx._json_error("Ungültige Anfrage.")
        if not isinstance(data, dict):
            return ctx._json_error("JSON-Objekt erwartet.")
        try:
            chat_id = ctx.resolve_topic_chat(data.get("chat_id"))
            target_title = validate_topic_name(data.get("target_title"))
            coordinator = getattr(ctx, "topic_merge", topic_merge).merge_coordinator
            job = await coordinator.start_merge(
                ctx.STATE_DB,
                ctx.topic_manager,
                ctx.state.telegram_client,
                chat_id,
                data.get("source_topic_ids"),
                target_title,
                topic_index_manager=getattr(ctx, "topic_index_manager", None),
            )
        except ValueError as exc:
            return ctx._json_error(str(exc), 400)
        except RuntimeError as exc:
            status = 503 if "Telegram-Client" in str(exc) else 409
            return ctx._json_error(str(exc), status)
        except Exception as exc:
            ctx.logger.error(f"Topic-Merge konnte nicht gestartet werden: {exc}", exc_info=True)
            return ctx._json_error(f"Topic-Merge fehlgeschlagen: {exc}", 502)
        return web.json_response({"status": "ok", "job": job}, status=202)

    async def handle_topic_merge_status(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        if getattr(ctx, "STATE_DB", None) is None:
            return ctx._json_error("SQLite-Backend nicht aktiv.", 400)
        chat_id = None
        if request.query.get("chat_id"):
            try:
                chat_id = ctx.resolve_topic_chat(request.query.get("chat_id"))
            except ValueError as exc:
                return ctx._json_error(str(exc), 400)
        coordinator = getattr(ctx, "topic_merge", topic_merge).merge_coordinator
        return web.json_response(coordinator.get_status(ctx.STATE_DB, chat_id=chat_id))

    async def handle_topic_merge_resume(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        if getattr(ctx, "STATE_DB", None) is None:
            return ctx._json_error("SQLite-Backend nicht aktiv.", 400)
        try:
            merge_id = int(request.match_info.get("id", "0"))
        except ValueError:
            return ctx._json_error("Ungültige Merge-ID.", 400)
        try:
            coordinator = getattr(ctx, "topic_merge", topic_merge).merge_coordinator
            job = await coordinator.resume_merge(
                ctx.STATE_DB,
                ctx.topic_manager,
                ctx.state.telegram_client,
                merge_id,
                topic_index_manager=getattr(ctx, "topic_index_manager", None),
            )
        except LookupError as exc:
            return ctx._json_error(str(exc), 404)
        except ValueError as exc:
            return ctx._json_error(str(exc), 400)
        except RuntimeError as exc:
            status = 503 if "Telegram-Client" in str(exc) else 409
            return ctx._json_error(str(exc), status)
        return web.json_response({"status": "ok", "job": job}, status=202)

    async def handle_topic_merge_abort(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        if getattr(ctx, "STATE_DB", None) is None:
            return ctx._json_error("SQLite-Backend nicht aktiv.", 400)
        try:
            merge_id = int(request.match_info.get("id", "0"))
        except ValueError:
            return ctx._json_error("Ungültige Merge-ID.", 400)
        try:
            body = await request.json() if getattr(request, "can_read_body", False) else {}
        except Exception:
            body = {}
        delete_target = bool((body or {}).get("delete_target_topic", True))
        try:
            coordinator = getattr(ctx, "topic_merge", topic_merge).merge_coordinator
            res = await coordinator.abort_merge(
                ctx.STATE_DB,
                ctx.topic_manager,
                ctx.state.telegram_client,
                merge_id,
                delete_target_topic=delete_target,
            )
        except LookupError as exc:
            return ctx._json_error(str(exc), 404)
        except ValueError as exc:
            return ctx._json_error(str(exc), 400)
        return web.json_response({"status": "ok", **res})

    async def handle_topic_merge_cleanup(request):
        if not ctx.get_authed_session(request):
            return ctx._json_error("Unauthorized", 401)
        if getattr(ctx, "STATE_DB", None) is None:
            return ctx._json_error("SQLite-Backend nicht aktiv.", 400)
        try:
            merge_id = int(request.match_info.get("id", "0"))
        except ValueError:
            return ctx._json_error("Ungültige Merge-ID.", 400)
        try:
            body = await request.json() if getattr(request, "can_read_body", False) else {}
        except Exception:
            body = {}
        action = str((body or {}).get("action") or "close").strip().lower()
        try:
            coordinator = getattr(ctx, "topic_merge", topic_merge).merge_coordinator
            res = await coordinator.cleanup_source_topics(
                ctx.STATE_DB,
                ctx.topic_manager,
                ctx.state.telegram_client,
                merge_id,
                action=action,
            )
        except LookupError as exc:
            return ctx._json_error(str(exc), 404)
        except ValueError as exc:
            return ctx._json_error(str(exc), 400)
        except RuntimeError as exc:
            return ctx._json_error(str(exc), 503)
        return web.json_response({"status": "ok", **res})

    return {
        "handle_topics_page": handle_topics_page,
        "handle_topics_list": handle_topics_list,
        "handle_topic_create": handle_topic_create,
        "handle_topic_update": handle_topic_update,
        "handle_topic_delete": handle_topic_delete,
        "handle_topic_alias_create": handle_topic_alias_create,
        "handle_topic_alias_delete": handle_topic_alias_delete,
        "handle_topic_merge_preview": handle_topic_merge_preview,
        "handle_topic_merge_start": handle_topic_merge_start,
        "handle_topic_merge_status": handle_topic_merge_status,
        "handle_topic_merge_resume": handle_topic_merge_resume,
        "handle_topic_merge_abort": handle_topic_merge_abort,
        "handle_topic_merge_cleanup": handle_topic_merge_cleanup,
    }


def register_topic_routes(app: web.Application, handlers: dict) -> None:
    app.router.add_get("/voduploader/topics", handlers["handle_topics_page"])
    app.router.add_get("/voduploader/topics/", handlers["handle_topics_page"])
    app.router.add_get("/voduploader/api/topics", handlers["handle_topics_list"])
    app.router.add_post("/voduploader/api/topics", handlers["handle_topic_create"])
    app.router.add_patch("/voduploader/api/topics", handlers["handle_topic_update"])
    app.router.add_delete("/voduploader/api/topics", handlers["handle_topic_delete"])
    app.router.add_post("/voduploader/api/topics/alias", handlers["handle_topic_alias_create"])
    app.router.add_delete("/voduploader/api/topics/alias", handlers["handle_topic_alias_delete"])
    app.router.add_post("/voduploader/api/topics/merge/preview", handlers["handle_topic_merge_preview"])
    app.router.add_post("/voduploader/api/topics/merge", handlers["handle_topic_merge_start"])
    app.router.add_get("/voduploader/api/topics/merge/status", handlers["handle_topic_merge_status"])
    app.router.add_post("/voduploader/api/topics/merge/{id}/resume", handlers["handle_topic_merge_resume"])
    app.router.add_post("/voduploader/api/topics/merge/{id}/abort", handlers["handle_topic_merge_abort"])
    app.router.add_post("/voduploader/api/topics/merge/{id}/cleanup", handlers["handle_topic_merge_cleanup"])
