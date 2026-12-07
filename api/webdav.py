import json
import tempfile
import traceback
import logging
import hashlib
import threading
from pathlib import Path
from typing import Literal
from fastapi import APIRouter, HTTPException, Request, BackgroundTasks, Query
from fastapi.responses import StreamingResponse, Response
from pydantic import BaseModel
from core import webdav as wdav
from core.settings import load_settings
from core.transcriber import transcribe
from api.files import _transcribe_lock
from core.audio import sentence_clip
from core.video import sentence_video
from core.nas_cache import legacy_cache

router = APIRouter(prefix="/api/webdav", tags=["webdav"])
logger = logging.getLogger(__name__)

NAS_CACHE_DIR = Path("data/cache/nas")

# In-memory status for NAS transcription jobs: key = (nas_idx, remote_path)
_nas_jobs: dict = {}
_nas_audio_lock = threading.Lock()


def _nas_audio_path(nas: dict, remote_path: str) -> Path:
    identity = json.dumps([nas["url"], nas["username"], remote_path], ensure_ascii=False)
    key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return NAS_CACHE_DIR / "audio" / (key + Path(remote_path).suffix)


def _nas_cache_path(nas_idx: int, remote_path: str) -> Path:
    stem = Path(remote_path).stem
    return NAS_CACHE_DIR / str(nas_idx) / f"{stem}.json"


def _read_cache_path(nas_idx: int, remote_path: str) -> Path:
    cache = _nas_cache_path(nas_idx, remote_path)
    if cache.is_file():
        return cache
    from api.library import LIBRARY_PATH, _load
    misplaced = legacy_cache(NAS_CACHE_DIR, LIBRARY_PATH, nas_idx, remote_path)
    if misplaced:
        return misplaced
    # Archived NAS playback uses its archived cache without moving it back.
    for entry in _load():
        if entry["type"] == "nas" and entry["nas_idx"] == nas_idx and entry["path"] == remote_path and entry.get("archived"):
            from api.archive import _safe_folder
            name = entry.get("archive_cache_name", "")
            candidate = _safe_folder(entry.get("archive_folder", "")) / name
            if name and candidate.is_file():
                return candidate
    return cache


class ConnectRequest(BaseModel):
    url: str
    username: str
    password: str
    path: str = "/"


@router.post("/list")
def list_webdav(req: ConnectRequest):
    try:
        items = wdav.list_files(req.url, req.username, req.password, req.path)
        return {"items": items}
    except Exception as e:
        raise HTTPException(400, f"连接失败: {str(e)}")


# kept for backward-compat (NAS tab no longer uses it, but old bookmarks may)
@router.post("/download")
def download_from_webdav(req: ConnectRequest):
    from pathlib import Path as _P
    UPLOAD_DIR = _P("data/uploads")
    filename = req.path.rstrip("/").split("/")[-1]
    local_path = UPLOAD_DIR / filename
    try:
        wdav.download_file(req.url, req.username, req.password, req.path, str(local_path))
        return {"name": filename, "path": str(local_path)}
    except Exception as e:
        raise HTTPException(400, f"下载失败: {str(e)}")


class TestRequest(BaseModel):
    url: str
    username: str
    password: str
    root: str = "/"


@router.post("/test")
def test_connection(req: TestRequest):
    if not req.url:
        raise HTTPException(400, "未填写 WebDAV 地址")
    try:
        items = wdav.list_files(req.url, req.username, req.password, req.root)
        return {"status": "ok", "items_count": len(items)}
    except Exception as e:
        raise HTTPException(400, f"连接失败: {str(e)}")


# ── NAS 直接播放 ─────────────────────────────────────────────────────────────

class NasFileRequest(BaseModel):
    nas_idx: int
    path: str
    split_by_punctuation: bool | None = None
    execution_mode: Literal['local','remote','auto'] | None = None


@router.get("/nas/segment")
def stream_nas_segment(nas_idx: int, path: str, segment_id: int,
                       speed: float = Query(1.0, ge=0.5, le=2.0), high_quality: bool = False, video: bool = False):
    nas = _get_nas(nas_idx)
    cache = _read_cache_path(nas_idx, path)
    if not cache.exists():
        raise HTTPException(404, "请先对文件分句")
    segments = json.loads(cache.read_text(encoding="utf-8"))
    source = _nas_audio_path(nas, path)
    # Only the first clip downloads the original; repeats and following sentences
    # reuse it. New transcription clears this source so changed NAS files refresh.
    with _nas_audio_lock:
        if not source.exists():
            try:
                audio = wdav.download_bytes(nas["url"], nas["username"], nas["password"], path)
            except Exception as exc:
                raise HTTPException(502, f"NAS 读取失败: {exc}")
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(audio)
    try:
        offset = load_settings().get("seek_start_offset", 0.1)
        clip = sentence_video(source, segments, segment_id, offset, speed) if video else sentence_clip(source, segments, segment_id, offset, speed, high_quality)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return Response(clip, media_type="video/mp4" if video else "audio/wav", headers={"Cache-Control": "no-store"})


def _get_nas(nas_idx: int) -> dict:
    settings = load_settings()
    nas_list = settings.get("nas_list", [])
    if nas_idx < 0 or nas_idx >= len(nas_list):
        raise HTTPException(404, "NAS 不存在")
    return nas_list[nas_idx]


@router.get("/pdf")
def stream_nas_pdf(nas_idx: int, path: str):
    """Proxy a PDF from NAS so the browser can open it directly."""
    nas = _get_nas(nas_idx)
    url, user, pw = nas["url"], nas["username"], nas["password"]
    try:
        data = wdav.download_bytes(url, user, pw, path)
    except Exception as e:
        raise HTTPException(502, f"NAS 读取失败: {str(e)}")
    return StreamingResponse(
        iter([data]),
        media_type="application/pdf",
        headers={"Content-Disposition": f"inline; filename=\"{path.split('/')[-1]}\""},
    )


@router.get("/stream")
def stream_nas_audio(nas_idx: int, path: str, request: Request):
    """Proxy-stream a NAS audio file to the browser without loading it all into memory."""
    nas = _get_nas(nas_idx)
    url, user, pw = nas["url"], nas["username"], nas["password"]

    AUDIO_MIME = {
        ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
        ".mp4": "video/mp4", ".flac": "audio/flac", ".ogg": "audio/ogg",
        ".aac": "audio/aac", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
        ".mov": "video/quicktime", ".webm": "video/webm",
    }
    ext = "." + path.rsplit(".", 1)[-1].lower() if "." in path.split("/")[-1] else ""
    mime = AUDIO_MIME.get(ext, "audio/mpeg")

    try:
        total = wdav.get_file_size(url, user, pw, path)
    except Exception as e:
        raise HTTPException(502, f"NAS 读取失败: {str(e)}")

    range_header = request.headers.get("range")

    if range_header:
        try:
            range_val = range_header.strip().replace("bytes=", "")
            parts = range_val.split("-", 1)
            start = int(parts[0]) if parts[0] else 0
            end = int(parts[1]) if len(parts) > 1 and parts[1] else total - 1
        except (ValueError, IndexError):
            raise HTTPException(416, "无效的 Range 头")
        end = min(end, total - 1)
        length = end - start + 1
        return StreamingResponse(
            wdav.iter_file_range(url, user, pw, path, start, length),
            status_code=206,
            media_type=mime,
            headers={
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(length),
            },
        )

    def iter_full():
        yield from wdav.iter_file_range(url, user, pw, path, 0, total)

    return StreamingResponse(
        iter_full(),
        media_type=mime,
        headers={
            "Accept-Ranges": "bytes",
            "Content-Length": str(total),
        },
    )


@router.post("/nas/transcribe/clear")
def nas_transcribe_clear(req: NasFileRequest):
    from api.jobs import ensure_idle
    ensure_idle({'type': 'nas', 'nas_idx': req.nas_idx, 'path': req.path})
    job_key = (req.nas_idx, req.path)
    cache = _read_cache_path(req.nas_idx, req.path)
    if cache.exists():
        cache.unlink()
    with _nas_audio_lock:
        _nas_audio_path(_get_nas(req.nas_idx), req.path).unlink(missing_ok=True)
    _nas_jobs.pop(job_key, None)
    return {"status": "cleared"}


@router.post("/nas/transcribe")
def nas_transcribe(req: NasFileRequest, background_tasks: BackgroundTasks):
    """Start transcription for a NAS audio file (result cached locally)."""
    nas = _get_nas(req.nas_idx)
    job_key = (req.nas_idx, req.path)
    cache = _nas_cache_path(req.nas_idx, req.path)

    # Local cache hit
    existing = _read_cache_path(req.nas_idx, req.path)
    if existing.exists():
        try:
            with open(existing, "r", encoding="utf-8") as f:
                return {"status": "cached", "segments": json.load(f)}
        except (json.JSONDecodeError, OSError):
            existing.unlink(missing_ok=True)

    from api.jobs import enqueue_one
    result = enqueue_one({'type': 'nas', 'nas_idx': req.nas_idx, 'path': req.path,
                          'name': Path(req.path).name, 'nas_name': nas.get('name', '')}, req.split_by_punctuation, req.execution_mode)
    return {"status": "processing", **result}


@router.post("/nas/transcribe/status")
def nas_transcribe_status(req: NasFileRequest):
    job_key = (req.nas_idx, req.path)
    cache = _read_cache_path(req.nas_idx, req.path)

    if cache.exists():
        try:
            with open(cache, "r", encoding="utf-8") as f:
                return {"status": "done", "segments": json.load(f)}
        except (json.JSONDecodeError, OSError):
            cache.unlink(missing_ok=True)
    from api.jobs import queue
    active = queue.get_active({'type': 'nas', 'nas_idx': req.nas_idx, 'path': req.path})
    if active:
        return {"status": "processing", "job_status": active['status'], "stage": active['stage'], "job_id": active['id']}
    latest = queue.latest({'type': 'nas', 'nas_idx': req.nas_idx, 'path': req.path})
    if latest and latest['status'] == 'error':
        return {"status": "error", "message": latest['message']}
    if job_key not in _nas_jobs:
        return {"status": "not_started"}
    job = _nas_jobs[job_key]
    if job["status"] == "done":
        return {"status": "done", "segments": job["segments"]}
    if job["status"] == "error":
        return {"status": "error", "message": job["message"]}
    return {"status": "processing"}


def _do_nas_transcribe(nas: dict, remote_path: str, cache: Path, job_key: tuple, split_by_punctuation: bool | None = None,
                       settings_override=None, progress=lambda stage: None, raise_errors=False,lock_held=False):
    url, user, pw = nas["url"], nas["username"], nas["password"]
    tmp_path = None
    tmp_srt = None
    logger.info(f"NAS 转录开始: {remote_path}")
    if not lock_held:_transcribe_lock.acquire()
    try:
        progress('下载 NAS 音频')
        audio_bytes = wdav.download_bytes(url, user, pw, remote_path)
        ext = Path(remote_path).suffix
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
            tmp.write(audio_bytes)
            tmp_path = tmp.name

        # Try to fetch a matching SRT from NAS (case-insensitive: .srt / .SRT)
        # Use string split instead of Path.with_suffix to preserve forward slashes on Windows
        srt_path_local = None
        remote_base = remote_path.rsplit(".", 1)[0] if "." in remote_path.split("/")[-1] else remote_path
        for srt_ext in [".srt", ".SRT"]:
            srt_remote = remote_base + srt_ext
            try:
                if wdav.check_exists(url, user, pw, srt_remote):
                    srt_bytes = wdav.download_bytes(url, user, pw, srt_remote)
                    with tempfile.NamedTemporaryFile(suffix=".srt", delete=False, mode="wb") as sf:
                        sf.write(srt_bytes)
                        tmp_srt = sf.name
                    srt_path_local = tmp_srt
                    logger.info(f"SRT found on NAS: {srt_remote}")
                    break
            except Exception:
                pass

        settings = settings_override or load_settings()
        progress('语音识别与完整句分割')
        segments = transcribe(
            tmp_path,
            model_name=settings["whisper_model"],
            min_duration=settings["min_segment_duration"],
            max_duration=settings["max_segment_duration"],
            merge_threshold=settings["merge_threshold"],
            srt_path=srt_path_local,
            split_by_punctuation=settings.get("split_by_punctuation", False) if split_by_punctuation is None else split_by_punctuation,
            use_srt=settings.get("use_srt", False),
            end_padding=settings.get("end_padding", 0.15),
            vad_min_silence_ms=settings.get("vad_min_silence_ms", 300),
        )

        if not segments:
            raise ValueError('没有识别到可分句的语音，请检查音频或更换模型')
        progress('保存分句与音频缓存')
        from core.storage import write_json
        write_json(cache, segments)
        with _nas_audio_lock:
            source = _nas_audio_path(nas, remote_path)
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(audio_bytes)

        _nas_jobs[job_key] = {"status": "done", "segments": segments, "message": ""}
        return len(segments)
    except Exception:
        err = traceback.format_exc()
        logger.error(f"NAS 转录失败 {remote_path}:\n{err}")
        _nas_jobs[job_key] = {"status": "error", "segments": [], "message": err}
        if raise_errors:
            raise
    finally:
        if not lock_held:_transcribe_lock.release()
        for p in [tmp_path, tmp_srt]:
            if p:
                try:
                    import os; os.unlink(p)
                except Exception:
                    pass
