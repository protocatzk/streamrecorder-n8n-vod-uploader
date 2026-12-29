"""Download-, Cookie-, Datums- und Formatierungshelfer fuer vod_uploader."""

from __future__ import annotations

import asyncio
import collections
import glob
import html
import logging
import math
import os
import re
from datetime import datetime

from aiohttp import ClientError, ClientPayloadError, ClientSession, ClientTimeout

from fast_uploader import get_video_metadata

logger = logging.getLogger("vod_uploader.media")

PLATFORM_ICONS = {
    "tiktok": "📱 TikTok",
    "twitch": "🟣 Twitch",
    "kick": "🟢 Kick",
    "youtube": "🔴 YouTube",
    "x": "✖️ X (Twitter)",
    "twitter": "✖️ X (Twitter)",
    "instagram": "📸 Instagram",
    "facebook": "📘 Facebook",
    "vimeo": "🎬 Vimeo",
    "reddit": "👽 Reddit",
    "streamable": "🎞 Streamable",
    "odysee": "▶️ Odysee",
    "rumble": "🟩 Rumble",
    "bitchute": "📼 BitChute",
    "dailymotion": "📺 Dailymotion",
    "vk": "🇷🇺 VK",
    "bilibili": "📺 Bilibili",
}


def escape_html(value) -> str:
    return html.escape(str(value or ""), quote=False)


def format_duration_seconds(seconds) -> str:
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return "N/A"
    if total <= 0:
        return "N/A"
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def sanitize_cookie(raw_cookie: str | None) -> str | None:
    if not raw_cookie:
        return None
    cookie_str = str(raw_cookie).strip()
    if cookie_str.lower().startswith("cookie:"):
        cookie_str = cookie_str[7:].strip()
    cookie_str = re.sub(r"[\r\n]+", "; ", cookie_str)
    cookie_str = re.sub(r"[\x00-\x1f\x7f]", "", cookie_str).strip()
    cookie_str = re.sub(r";\s*;+", ";", cookie_str).strip("; ")
    return cookie_str if cookie_str else None


def format_recorded_at(date_str: str | None) -> str | None:
    if not date_str or str(date_str).strip() in ("", "N/A", "None"):
        return None
    try:
        cleaned = str(date_str).replace("Z", "").split("+")[0].strip()
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(cleaned, fmt)
                return dt.strftime("%d.%m.%Y, %H:%M Uhr")
            except ValueError:
                pass
        return str(date_str)
    except Exception:
        return str(date_str)


def parse_duration_str(d_str: str) -> float | None:
    if not d_str or d_str == "N/A":
        return None
    try:
        parts = [float(p) for p in d_str.strip().split(":")]
        if len(parts) == 3:
            return parts[0] * 3600 + parts[1] * 60 + parts[2]
        if len(parts) == 2:
            return parts[0] * 60 + parts[1]
    except Exception:
        pass
    return None


async def get_video_duration(file_path: str) -> float | None:
    meta = await get_video_metadata(file_path)
    dur = meta.get("duration", 0.0)
    return dur if dur > 0 else None


async def download_file(
    url: str,
    output_path: str,
    progress_callback=None,
    inactivity_timeout: int = 120,
    chunk_size: int = 1024 * 1024,
    cancel_check=None,
    resume: bool = True,
):
    chunk_size = max(64 * 1024, int(chunk_size))
    existing = 0
    if resume and os.path.exists(output_path):
        try:
            existing = os.path.getsize(output_path)
        except OSError:
            existing = 0
    logger.info(
        f"Starte Download von: {url[:80]}... nach {output_path} "
        f"(Inaktivitäts-Timeout: {inactivity_timeout}s, Chunk: {chunk_size // 1024} KB"
        f"{f', Resume ab {existing} Bytes' if existing else ''})"
    )
    timeout = ClientTimeout(total=None, sock_read=inactivity_timeout, sock_connect=30)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Connection": "keep-alive",
    }
    if existing > 0:
        headers["Range"] = f"bytes={existing}-"

    def _content_range_total(value: str) -> int:
        try:
            return int(str(value).rsplit("/", 1)[1])
        except (ValueError, IndexError, TypeError):
            return 0

    try:
        async with ClientSession(timeout=timeout, read_bufsize=chunk_size) as session:
            async with session.get(url, headers=headers) as response:
                if response.status == 416 and existing:
                    total = _content_range_total(response.headers.get("Content-Range", ""))
                    if total and existing >= total:
                        logger.info(
                            f"Download bereits vollständig ({existing} Bytes), kein erneuter Transfer nötig."
                        )
                        return
                    try:
                        os.remove(output_path)
                    except OSError:
                        pass
                    raise ClientPayloadError(
                        "Range-Request wurde abgelehnt (HTTP 416), Teildownload verworfen."
                    )

                if response.status == 206 and existing:
                    content_range = response.headers.get("Content-Range", "")
                    match = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", content_range)
                    if match and int(match.group(1)) != existing:
                        try:
                            os.remove(output_path)
                        except OSError:
                            pass
                        raise ClientPayloadError(
                            "Range-Antwort passt nicht zum vorhandenen Teildownload, starte neu."
                        )
                    total_size = _content_range_total(content_range)
                    if not total_size:
                        total_size = existing + int(response.headers.get("Content-Length", 0) or 0)
                    mode = "ab"
                    downloaded = existing
                elif response.status == 200:
                    if existing:
                        logger.info("Server unterstützt kein Resume, Download startet von vorne.")
                    total_size = int(response.headers.get("Content-Length", 0))
                    mode = "wb"
                    downloaded = 0
                else:
                    raise Exception(f"Download fehlgeschlagen mit HTTP {response.status}")

                last_logged_mb = downloaded // (100 * 1024 * 1024)
                with open(output_path, mode) as f:
                    while True:
                        if cancel_check:
                            cancel_check()
                        try:
                            chunk = await asyncio.wait_for(
                                response.content.read(chunk_size),
                                timeout=float(inactivity_timeout),
                            )
                        except (asyncio.TimeoutError, TimeoutError):
                            raise asyncio.TimeoutError(
                                f"Inaktivitäts-Timeout: Seit {inactivity_timeout} Sekunden wurden keine Daten empfangen."
                            )

                        if not chunk:
                            break

                        await asyncio.to_thread(f.write, chunk)
                        downloaded += len(chunk)
                        if progress_callback:
                            progress_callback(downloaded, total_size)
                        mb = downloaded // (100 * 1024 * 1024)
                        if mb > last_logged_mb:
                            last_logged_mb = mb
                            pct = f" ({round(downloaded / total_size * 100)}%)" if total_size else ""
                            logger.info(f"Download Fortschritt: {round(downloaded / (1024*1024))} MB{pct}")

                if total_size and downloaded < total_size:
                    raise ClientPayloadError(
                        f"Unvollständige Übertragung: {downloaded} von {total_size} Bytes empfangen."
                    )

                logger.info(f"Download fertig: {downloaded} Bytes heruntergeladen ({round(downloaded/1024/1024, 1)} MB).")

    except (ClientError, asyncio.TimeoutError, TimeoutError, OSError) as e:
        logger.error(f"Download fehlgeschlagen ({type(e).__name__}: {e})")
        raise


async def _drain_stream_tail(stream, max_lines: int = 200) -> str:
    """Liest einen Subprozess-Stream zeilenweise und behaelt nur die letzten Zeilen im RAM."""
    if stream is None:
        return ""
    tail: collections.deque[str] = collections.deque(maxlen=max_lines)
    while True:
        line = await stream.readline()
        if not line:
            break
        tail.append(line.decode("utf-8", errors="ignore").rstrip("\r\n"))
    return "\n".join(tail)


LOW_MEMORY_SPLIT_THRESHOLD_BYTES = 4 * 1024 * 1024 * 1024  # Ab 4 GiB speicherschonend stueckweise splitten


async def _run_ffmpeg_cmd(cmd: list[str], job_id: str, cancel_check=None) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr_task = asyncio.create_task(_drain_stream_tail(proc.stderr, max_lines=200))
    try:
        while proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                if cancel_check:
                    cancel_check()
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        await asyncio.gather(stderr_task, return_exceptions=True)
        await proc.wait()
        raise

    err_msg = await stderr_task
    return int(proc.returncode or 0), err_msg


def _collect_nonempty_parts(glob_pattern: str, job_id: str) -> list[str]:
    parts: list[str] = []
    for path in sorted(glob.glob(glob_pattern)):
        try:
            if os.path.getsize(path) > 0:
                parts.append(path)
            else:
                logger.warning(f"[{job_id}] Entferne leeres 0-Byte-Segment: {path}")
                os.remove(path)
        except OSError:
            pass
    return parts


async def get_video_start_time(file_path: str) -> float:
    """Liest format.start_time via ffprobe (0.0 falls nicht lesbar oder negativ)."""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=start_time",
        "-of", "default=noprint_wrappers=1:nokey=1",
        file_path,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30.0)
        if proc.returncode == 0:
            val = float(stdout.decode("utf-8", errors="ignore").strip() or "0")
            return max(0.0, val) if math.isfinite(val) else 0.0
    except Exception:
        pass
    return 0.0


async def run_ffmpeg_chunked_split(
    file_path: str,
    output_pattern: str,
    segment_time: float,
    total_duration: float,
    job_id: str,
    ffmpeg_threads: int = 2,
    cancel_check=None,
) -> list[str]:
    """Speicherschonender Split per einzelnem -ss/-t Aufruf pro Teil (vermeidet OOM/rc=-9 bei 8GB+ Dateien)."""
    total_duration = max(segment_time, float(total_duration or 0.0))
    start_offset = await get_video_start_time(file_path)
    estimated_parts = max(2, math.ceil(total_duration / segment_time))
    max_chunks = max(estimated_parts + 6, 30)
    logger.info(
        f"[{job_id}] Starte speicherschonenden Chunk-Split: "
        f"~{estimated_parts} Teile à ~{segment_time:.1f}s "
        f"(Dauer ~{total_duration:.1f}s{f', start_time={start_offset:.1f}s' if start_offset > 1 else ''})..."
    )
    parts: list[str] = []
    min_valid_bytes = 64 * 1024  # 64 KiB – filtert leere Header-only Dateien nach EOF
    for idx in range(max_chunks):
        if cancel_check:
            cancel_check()
        start_sec = start_offset + idx * segment_time
        out_path = output_pattern % idx if "%03d" in output_pattern else f"{output_pattern}_{idx:03d}.mp4"
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-nostats",
            "-loglevel", "warning",
            "-analyzeduration", "5M",
            "-probesize", "5M",
            "-fflags", "+genpts+discardcorrupt",
            "-err_detect", "ignore_err",
            "-threads", str(ffmpeg_threads),
            "-y",
            "-ss", f"{start_sec:.2f}",
            "-i", file_path,
            "-t", f"{segment_time:.2f}",
            "-map", "0:v:0",
            "-map", "0:a?",
            "-sn",
            "-dn",
            "-c", "copy",
            "-max_muxing_queue_size", "512",
            "-avoid_negative_ts", "make_zero",
            out_path,
        ]
        rc, err_msg = await _run_ffmpeg_cmd(cmd, job_id, cancel_check=cancel_check)
        if rc != 0:
            # Nach EOF kann ffmpeg bei manchen Containern mit Fehler aussteigen, wenn bereits Teile existieren
            if parts and idx >= estimated_parts:
                try:
                    if os.path.exists(out_path):
                        os.remove(out_path)
                except OSError:
                    pass
                break
            logger.error(f"[{job_id}] ffmpeg Chunk {idx + 1} Fehler (rc={rc}): {err_msg}")
            hint = " (wahrscheinlich OOM / Container-RAM-Limit erreicht)" if rc == -9 else ""
            tail_msg = err_msg[-500:].strip() if err_msg else f"Exit-Code {rc}{hint}"
            raise Exception(f"Video-Aufteilung fehlgeschlagen (Teil {idx + 1}): {tail_msg}")
        try:
            size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
            if size >= min_valid_bytes:
                parts.append(out_path)
            else:
                if os.path.exists(out_path):
                    os.remove(out_path)
                # Sobald nach der geschaetzten Dauer kein gueltiger Chunk mehr entsteht -> EOF erreicht
                if parts or idx >= estimated_parts:
                    break
        except OSError:
            break
    return parts


async def run_ffmpeg_segment(
    file_path: str,
    output_pattern: str,
    segment_time: float,
    job_id: str,
    ffmpeg_threads: int = 2,
    cancel_check=None,
) -> list[str]:
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-nostats",
        "-loglevel", "warning",
        "-analyzeduration", "5M",
        "-probesize", "5M",
        "-fflags", "+genpts+discardcorrupt",
        "-err_detect", "ignore_err",
        "-threads", str(ffmpeg_threads),
        "-y",
        "-i", file_path,
        "-map", "0:v:0",
        "-map", "0:a?",
        "-sn",
        "-dn",
        "-c", "copy",
        "-max_muxing_queue_size", "1024",
        "-f", "segment",
        "-segment_time", f"{segment_time:.2f}",
        "-reset_timestamps", "1",
        "-avoid_negative_ts", "make_zero",
        output_pattern,
    ]
    logger.info(f"[{job_id}] Starte ffmpeg-Segmentierung mit segment_time={segment_time:.1f}s...")
    rc, err_msg = await _run_ffmpeg_cmd(cmd, job_id, cancel_check=cancel_check)
    if rc != 0:
        logger.error(f"[{job_id}] ffmpeg-Fehler (rc={rc}): {err_msg}")
        hint = " (SIGKILL / OOM)" if rc == -9 else ""
        tail_msg = err_msg[-500:].strip() if err_msg else f"Exit-Code {rc}{hint}"
        raise Exception(f"Video-Aufteilung fehlgeschlagen: {tail_msg}")

    glob_pattern = output_pattern.replace("%03d", "*")
    return _collect_nonempty_parts(glob_pattern, job_id)


async def split_video_to_parts(
    input_file: str,
    job_dir: str,
    job_id: str,
    threshold_bytes: int,
    target_bytes: int,
    initial_duration: float | None = None,
    ffmpeg_threads: int = 2,
    cancel_check=None,
) -> list[str]:
    """Teilt ein Video iterativ so auf, dass jeder Teil unter threshold_bytes liegt."""
    total_size = os.path.getsize(input_file)
    if total_size <= threshold_bytes:
        return [input_file]

    queue = [input_file]
    verified_parts: list[str] = []
    split_step = 0
    max_total_steps = 40

    while queue and split_step < max_total_steps:
        if cancel_check:
            cancel_check()
        current_file = queue.pop(0)

        if not os.path.exists(current_file):
            logger.warning(f"[{job_id}] Teil nicht gefunden: {current_file}, überspringe...")
            continue

        current_size = os.path.getsize(current_file)
        if current_size <= threshold_bytes:
            verified_parts.append(current_file)
            continue

        split_step += 1
        current_mb = round(current_size / (1024 * 1024), 1)
        threshold_gb = round(threshold_bytes / (1024 * 1024 * 1024), 2)
        logger.info(
            f"[{job_id}] Datei/Teil {os.path.basename(current_file)} ({current_mb} MB) "
            f"überschreitet {threshold_gb} GiB Limit (Schritt {split_step})..."
        )

        part_dur = await get_video_duration(current_file)
        if not part_dur or part_dur <= 0:
            if current_file == input_file and initial_duration and initial_duration > 0:
                part_dur = initial_duration
            else:
                estimated_sec = (current_size * 8) / (3 * 1024 * 1024)
                part_dur = max(60.0, estimated_sec)
                logger.info(f"[{job_id}] Dauer nicht direkt lesbar, geschätzt: ~{part_dur:.1f}s")

        sub_count = max(2, math.ceil(current_size / target_bytes))
        segment_time = part_dur / sub_count

        step_dir = os.path.join(job_dir, f"split_step_{split_step}")
        os.makedirs(step_dir, exist_ok=True)
        output_pattern = os.path.join(step_dir, "part_%03d.mp4")

        new_parts = []
        attempt = 0
        current_seg_time = segment_time

        use_chunked_low_mem = current_size >= LOW_MEMORY_SPLIT_THRESHOLD_BYTES
        tried_segment_fallback = False

        def _has_real_progress(parts_list: list[str]) -> bool:
            if len(parts_list) <= 1:
                return False
            sizes = []
            for p in parts_list:
                try:
                    sizes.append(os.path.getsize(p))
                except OSError:
                    pass
            return bool(sizes) and max(sizes) < int(current_size * 0.95)

        while attempt < 4:
            attempt += 1
            if use_chunked_low_mem:
                new_parts = await run_ffmpeg_chunked_split(
                    current_file,
                    output_pattern,
                    current_seg_time,
                    part_dur,
                    job_id,
                    ffmpeg_threads=ffmpeg_threads,
                    cancel_check=cancel_check,
                )
            else:
                try:
                    new_parts = await run_ffmpeg_segment(
                        current_file,
                        output_pattern,
                        current_seg_time,
                        job_id,
                        ffmpeg_threads=ffmpeg_threads,
                        cancel_check=cancel_check,
                    )
                except Exception as seg_err:
                    if "Exit-Code -9" in str(seg_err) or "SIGKILL" in str(seg_err):
                        logger.warning(
                            f"[{job_id}] ffmpeg-Segmentierung wurde gekillt (OOM/-9), "
                            "wechsle automatisch auf speicherschonenden Chunk-Split..."
                        )
                        for stale in glob.glob(output_pattern.replace("%03d", "*")):
                            try:
                                os.remove(stale)
                            except OSError:
                                pass
                        use_chunked_low_mem = True
                        new_parts = await run_ffmpeg_chunked_split(
                            current_file,
                            output_pattern,
                            current_seg_time,
                            part_dur,
                            job_id,
                            ffmpeg_threads=ffmpeg_threads,
                            cancel_check=cancel_check,
                        )
                    else:
                        raise

            if _has_real_progress(new_parts):
                break

            # Kein echter Fortschritt (z. B. ein Teil ist genauso gross wie die Eingabe -> Loop verhindern!)
            if use_chunked_low_mem and not tried_segment_fallback:
                tried_segment_fallback = True
                logger.warning(
                    f"[{job_id}] Chunk-Split machte keinen Fortschritt bei {os.path.basename(current_file)} "
                    f"({current_mb} MB) – versuche einmaligen Fallback auf ffmpeg-Segmentierung..."
                )
                for p in new_parts:
                    try:
                        os.remove(p)
                    except OSError:
                        pass
                use_chunked_low_mem = False
                continue

            logger.warning(
                f"[{job_id}] ffmpeg erzeugte keinen ausreichenden Split ({len(new_parts)} Teil(e), "
                f"segment_time={current_seg_time:.1f}s). Halbiere segment_time für Versuch {attempt + 1}..."
            )
            for p in new_parts:
                try:
                    os.remove(p)
                except Exception:
                    pass
            current_seg_time = max(30.0, current_seg_time / 2)

        if not _has_real_progress(new_parts):
            logger.error(f"[{job_id}] Konnte Teil {current_file} trotz mehrerer Versuche nicht weiter verkleinern!")
            if new_parts:
                verified_parts.extend(new_parts)
            else:
                verified_parts.append(current_file)
            continue

        if current_file != input_file:
            try:
                os.remove(current_file)
            except Exception as e:
                logger.warning(f"[{job_id}] Konnte temporäre Zwischendatei {current_file} nicht löschen: {e}")

        queue = new_parts + queue

    if split_step >= max_total_steps and queue:
        logger.warning(
            f"[{job_id}] Maximale Split-Schritte ({max_total_steps}) erreicht! Verbleibende Queue wird übernommen."
        )
        verified_parts.extend(queue)

    return verified_parts
