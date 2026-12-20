"""Persistenter Job-Spool fuer den VOD-Uploader.

Haelt angenommene Jobs inklusive Fortschritt (Download, Split, bereits
hochgeladene Telegram-Teile) auf einem Volume fest, damit ein Neustart oder
Deploy laufende Uploads nicht mehr verwirft.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", value)[:120] or "job"


def make_key(data: Dict[str, Any]) -> str:
    """Stabile Idempotenz-Kennung fuer einen Job."""
    recording_id = str(data.get("recording_id") or "").strip()
    source = str(data.get("source") or "streamrecorder").strip().lower()
    if recording_id:
        basis = f"{source}:{recording_id}"
    else:
        basis = str(
            data.get("download_url")
            or data.get("source_url")
            or json.dumps(data, sort_keys=True, default=str)
        )
        basis = f"{source}:{basis}"
    if len(basis) > 200:
        basis = "hash:" + hashlib.sha256(basis.encode("utf-8")).hexdigest()
    return _safe_name(basis)


class JobStore:
    """Atomarer JSON-Store fuer Job-Metadaten plus Job-Verzeichnisse."""

    def __init__(
        self,
        base_dir: str,
        done_ttl_days: int = 14,
        stale_days: int = 3,
        failed_ttl_days: int = 30,
        db: Any = None,
    ):
        self.base_dir = os.path.abspath(base_dir)
        self.jobs_dir = os.path.join(self.base_dir, "jobs")
        self.jobs_file = os.path.join(self.base_dir, "jobs.json")
        self.done_file = os.path.join(self.base_dir, "done.json")
        self.vod_index_file = os.path.join(self.base_dir, "vod_index.jsonl")
        self.done_ttl = max(1, done_ttl_days) * 86400
        self.stale_seconds = max(1, stale_days) * 86400
        self.failed_ttl = max(1, failed_ttl_days) * 86400
        self._io_lock = threading.Lock()
        self.db = db

        os.makedirs(self.jobs_dir, exist_ok=True)
        if self.db is not None:
            self._jobs: Dict[str, Dict[str, Any]] = self.db.list_jobs()
            self._done: Dict[str, float] = self.db.list_done()
            self._prune_done()
            self._prune_failed()
            self._prune_dirs()
        else:
            self._jobs = self._read(self.jobs_file, {})
            self._done = self._read(self.done_file, {})
            self._prune_done()
            self._save_done()
            self._prune_failed()
            self._prune_dirs()

    # ------------------------------------------------------------------ io
    def _read(self, path: str, default: Any) -> Any:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return default

    def _write_payload(self, path: str, payload: str) -> None:
        tmp_path = f"{path}.tmp"
        with self._io_lock:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)

    def _append_line(self, path: str, line: str) -> None:
        with self._io_lock:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()

    def _write(self, path: str, data: Any) -> None:
        payload = json.dumps(data, ensure_ascii=False, indent=1)
        self._write_payload(path, payload)

    def _save_jobs(self) -> None:
        if self.db is not None:
            return
        self._write(self.jobs_file, self._jobs)

    async def _save_jobs_async(self) -> None:
        if self.db is not None:
            return
        payload = json.dumps(self._jobs, ensure_ascii=False, indent=1)
        await asyncio.to_thread(self._write_payload, self.jobs_file, payload)

    def _save_done(self) -> None:
        if self.db is not None:
            return
        self._write(self.done_file, self._done)

    async def _save_done_async(self) -> None:
        if self.db is not None:
            return
        payload = json.dumps(self._done, ensure_ascii=False, indent=1)
        await asyncio.to_thread(self._write_payload, self.done_file, payload)

    # -------------------------------------------------------------- lookup
    @staticmethod
    def key_for(data: Dict[str, Any]) -> str:
        return make_key(data)

    def job_dir_for(self, key: str) -> str:
        return os.path.join(self.jobs_dir, key)

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        record = self._jobs.get(key)
        return json.loads(json.dumps(record)) if record else None

    def is_done(self, key: str) -> bool:
        return key in self._done

    def pending(self) -> List[Dict[str, Any]]:
        records = [
            dict(record)
            for record in self._jobs.values()
            if record.get("status") in ("queued", "running")
        ]
        records.sort(key=lambda item: item.get("created_at", ""))
        return records

    def list_public_jobs(self) -> List[Dict[str, Any]]:
        """Gibt alle offenen und fehlgeschlagenen Jobs ohne Geheimnisse (z. B. Cookies) zurueck."""
        status_rank = {"running": 0, "queued": 1, "paused": 2, "failed": 3}
        items: List[Dict[str, Any]] = []
        for record in self._jobs.values():
            payload = record.get("payload") or {}
            uploaded_ids = record.get("uploaded_message_ids") or []
            parts = record.get("parts") or []
            items.append({
                "key": record.get("key") or "",
                "job_id": record.get("job_id") or "",
                "status": record.get("status") or "unknown",
                "stage": record.get("stage") or "",
                "attempts": int(record.get("attempts") or 0),
                "error": record.get("error") or "",
                "source": str(payload.get("source") or "streamrecorder").strip().lower(),
                "account": str(payload.get("account") or "").strip(),
                "streamer": str(payload.get("streamer") or "").strip(),
                "title": str(payload.get("title") or "Kein Titel").strip(),
                "filesize_mb": payload.get("filesize_mb"),
                "downloaded": bool(record.get("downloaded")),
                "uploaded_parts": len(uploaded_ids) if isinstance(uploaded_ids, list) else 0,
                "total_parts": len(parts) if isinstance(parts, list) else 0,
                "created_at": record.get("created_at") or "",
                "updated_at": record.get("updated_at") or "",
            })
        items.sort(
            key=lambda item: (
                status_rank.get(item["status"], 9),
                -(self._record_timestamp(item)),
            )
        )
        return items

    # -------------------------------------------------------------- mutate
    def _new_record(self, key: str, payload: Dict[str, Any], job_id: str) -> Dict[str, Any]:
        return {
            "key": key,
            "job_id": job_id,
            "payload": payload,
            "status": "queued",
            "stage": "queued",
            "attempts": 0,
            "error": None,
            "job_dir": self.job_dir_for(key),
            "downloaded": False,
            "downloaded_size": 0,
            "parts": [],
            "uploaded_message_ids": [],
            "forum_message_ids": [],
            "topic_id": None,
            "created_at": utcnow(),
            "updated_at": utcnow(),
        }

    def create(self, key: str, payload: Dict[str, Any], job_id: str) -> Dict[str, Any]:
        existing = self.get(key)
        if existing:
            return existing

        record = self._new_record(key, payload, job_id)
        os.makedirs(record["job_dir"], exist_ok=True)
        self._jobs[key] = record
        if self.db is not None:
            self.db.upsert_job(record)
        else:
            self._save_jobs()
        return json.loads(json.dumps(record))

    async def acreate(self, key: str, payload: Dict[str, Any], job_id: str) -> Dict[str, Any]:
        existing = self.get(key)
        if existing:
            return existing

        record = self._new_record(key, payload, job_id)
        await asyncio.to_thread(os.makedirs, record["job_dir"], exist_ok=True)
        self._jobs[key] = record
        if self.db is not None:
            await asyncio.to_thread(self.db.upsert_job, json.loads(json.dumps(record)))
        else:
            await self._save_jobs_async()
        return json.loads(json.dumps(record))

    def update(self, key: str, **fields: Any) -> Dict[str, Any]:
        record = self._jobs.get(key)
        if record is None:
            raise KeyError(key)
        record.update(fields)
        record["updated_at"] = utcnow()
        if self.db is not None:
            self.db.upsert_job(record)
        else:
            self._save_jobs()
        return json.loads(json.dumps(record))

    async def aupdate(self, key: str, **fields: Any) -> Dict[str, Any]:
        record = self._jobs.get(key)
        if record is None:
            raise KeyError(key)
        record.update(fields)
        record["updated_at"] = utcnow()
        snapshot = json.loads(json.dumps(record))
        if self.db is not None:
            await asyncio.to_thread(self.db.upsert_job, snapshot)
        else:
            await self._save_jobs_async()
        return snapshot

    def mark_running(self, key: str, stage: str | None = None) -> Dict[str, Any]:
        record = self._jobs.get(key)
        attempts = int((record or {}).get("attempts") or 0) + 1
        fields: Dict[str, Any] = {
            "status": "running",
            "attempts": attempts,
            "error": None,
        }
        if stage:
            fields["stage"] = stage
        return self.update(key, **fields)

    async def amark_running(self, key: str, stage: str | None = None) -> Dict[str, Any]:
        record = self._jobs.get(key)
        attempts = int((record or {}).get("attempts") or 0) + 1
        fields: Dict[str, Any] = {
            "status": "running",
            "attempts": attempts,
            "error": None,
        }
        if stage:
            fields["stage"] = stage
        return await self.aupdate(key, **fields)

    def complete(self, key: str, status: str = "done", remember: bool = True) -> None:
        record = self._jobs.pop(key, None)
        now = time.time()
        if remember:
            self._done[key] = now
        if self.db is not None:
            self.db.complete_job_atomic(key, remember=remember, finished_at=now)
        else:
            if record is not None:
                self._save_jobs()
            if remember:
                self._save_done()
        self.remove_job_dir(key)

    async def acomplete(self, key: str, status: str = "done", remember: bool = True) -> None:
        record = self._jobs.pop(key, None)
        now = time.time()
        if remember:
            self._done[key] = now
        if self.db is not None:
            await asyncio.to_thread(self.db.complete_job_atomic, key, remember, now)
        else:
            if record is not None:
                await self._save_jobs_async()
            if remember:
                await self._save_done_async()
        await asyncio.to_thread(self.remove_job_dir, key)

    def append_vod_index(self, entry: Dict[str, Any]) -> None:
        """Schreibt einen abgeschlossenen Forum-Upload in den persistenten VOD-Suchindex."""
        try:
            payload = dict(entry)
            payload.setdefault("finished_at", utcnow())
            if self.db is not None:
                self.db.append_vod_index(payload)
            else:
                line = json.dumps(payload, ensure_ascii=False)
                self._append_line(self.vod_index_file, line)
        except Exception:
            pass

    async def aappend_vod_index(self, entry: Dict[str, Any]) -> None:
        """Schreibt einen abgeschlossenen Forum-Upload nicht-blockierend in den VOD-Suchindex."""
        try:
            payload = dict(entry)
            payload.setdefault("finished_at", utcnow())
            if self.db is not None:
                await asyncio.to_thread(self.db.append_vod_index, payload)
            else:
                line = json.dumps(payload, ensure_ascii=False)
                await asyncio.to_thread(self._append_line, self.vod_index_file, line)
        except Exception:
            pass

    def fail(self, key: str, error: str) -> None:
        self.update(key, status="failed", error=str(error)[:1000])

    async def afail(self, key: str, error: str) -> None:
        await self.aupdate(key, status="failed", error=str(error)[:1000])

    def touch(self, key: str) -> None:
        self.update(key)

    async def atouch(self, key: str) -> None:
        await self.aupdate(key)

    # ------------------------------------------------------------- cleanup
    def remove_job_dir(self, key: str) -> None:
        shutil.rmtree(self.job_dir_for(key), ignore_errors=True)

    def _prune_done(self) -> None:
        cutoff = time.time() - self.done_ttl
        self._done = {key: ts for key, ts in self._done.items() if float(ts) >= cutoff}
        if self.db is not None:
            self.db.prune_done(cutoff)

    @staticmethod
    def _record_timestamp(record: Dict[str, Any]) -> float:
        for field in ("updated_at", "created_at"):
            raw = record.get(field)
            if not raw:
                continue
            try:
                return datetime.fromisoformat(str(raw)).timestamp()
            except (TypeError, ValueError):
                continue
        return 0.0

    def _prune_failed(self) -> None:
        """Entfernt fehlgeschlagene Jobs (inkl. partialer Downloads) nach TTL."""
        cutoff = time.time() - self.failed_ttl
        removed: List[str] = []
        for key, record in list(self._jobs.items()):
            if record.get("status") != "failed":
                continue
            updated = self._record_timestamp(record)
            if updated and updated < cutoff:
                self._jobs.pop(key, None)
                removed.append(key)
        if removed:
            if self.db is not None:
                for key in removed:
                    self.db.delete_job(key)
            else:
                self._save_jobs()
            for key in removed:
                self.remove_job_dir(key)

    def _prune_dirs(self) -> None:
        referenced = {
            record.get("key") or key
            for key, record in self._jobs.items()
        }
        cutoff = time.time() - self.stale_seconds
        try:
            entries = os.listdir(self.jobs_dir)
        except OSError:
            return
        for entry in entries:
            path = os.path.join(self.jobs_dir, entry)
            if not os.path.isdir(path):
                continue
            if entry in referenced:
                continue
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)

    def job_counts(self) -> Dict[str, int]:
        queued = 0
        failed = 0
        paused = 0
        retried = 0
        for record in self._jobs.values():
            st = record.get("status")
            if st in ("queued", "running"):
                queued += 1
            elif st == "paused":
                paused += 1
            elif st == "failed":
                failed += 1
            if int(record.get("attempts") or 0) > 1:
                retried += 1
        return {"queued": queued, "paused": paused, "failed": failed, "retried": retried}

    def summary(self) -> Dict[str, Any]:
        return {
            "dir": self.base_dir,
            "pending": len(self.pending()),
            "done_entries": len(self._done),
            "jobs": [
                {
                    "key": record.get("key"),
                    "job_id": record.get("job_id"),
                    "stage": record.get("stage"),
                    "status": record.get("status"),
                    "attempts": record.get("attempts"),
                }
                for record in self.pending()
            ],
        }
