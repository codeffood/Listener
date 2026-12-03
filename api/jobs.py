"""Unified queue API and adapter to existing local/NAS transcription engines."""
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from core.jobs import JobQueue
from core.settings import load_settings
from core.storage import LIBRARY_LOCK

router = APIRouter(prefix='/api/jobs', tags=['transcription-jobs'])


def transcription_options(split_by_punctuation=None):
    settings = load_settings()
    # Do not persist NAS URLs, usernames, passwords or unrelated configuration.
    options = {key: settings[key] for key in (
        'whisper_model', 'min_segment_duration', 'max_segment_duration', 'merge_threshold',
        'split_by_punctuation', 'use_srt', 'end_padding', 'vad_min_silence_ms')}
    if split_by_punctuation is not None:
        options['split_by_punctuation'] = split_by_punctuation
    return options


def run_transcription(item, options, progress):
    from api import files, webdav
    from api.library import _load
    # Archive/remove actions after submission must not produce orphaned caches.
    with LIBRARY_LOCK:
        owners = _load()
        entry = next((e for e in owners if e['type'] == item['type'] and (
            e['type'] == 'local' and e['name'] == item['name']
            or e['type'] == 'nas' and e['nas_idx'] == item['nas_idx'] and e['path'] == item['path'])), None)
        if entry and entry.get('archived'):
            raise ValueError('文件已归档；恢复后再提交分句')
        if item['type'] == 'nas' and entry is None:
            raise ValueError('文件已从库中移除，任务未执行')
    if item['type'] == 'local':
        path = files.UPLOAD_DIR / item['name']
        if not path.is_file():
            raise ValueError('本地文件不存在或已归档')
        cached = files._load_cache(path)
        if isinstance(cached, list):
            progress('已有分句，直接使用缓存')
            return len(cached)
        return files._do_transcribe(path, settings_override=options, progress=progress, raise_errors=True)
    nas = webdav._get_nas(item['nas_idx'])
    # Refuse a different backend if NAS indices were reordered after submission.
    import hashlib
    if item.get('nas_fingerprint') and hashlib.sha256((nas['url'] + '\n' + nas['username']).encode()).hexdigest() != item['nas_fingerprint']:
        raise ValueError('NAS 配置已更改，请重新提交任务')
    existing = webdav._read_cache_path(item['nas_idx'], item['path'])
    if existing.is_file():
        import json
        try:
            cached = json.loads(existing.read_text(encoding='utf-8'))
            if not isinstance(cached, list):
                raise ValueError('Invalid transcription cache')
            progress('已有分句，直接使用缓存')
            return len(cached)
        except (ValueError, OSError):
            pass
    return webdav._do_nas_transcribe(nas, item['path'], webdav._nas_cache_path(item['nas_idx'], item['path']),
        (item['nas_idx'], item['path']), settings_override=options, progress=progress, raise_errors=True)


queue = JobQueue(Path('data/transcription-jobs.sqlite3'), run_transcription)


def ensure_idle(item):
    if queue.get_active(item):
        raise HTTPException(409, '该文件正在排队或分句，请等待完成，或先取消等待任务')


def enqueue_one(item, split_by_punctuation=None):
    # Avoid putting connection information in the report/database.
    # Only technical identity + display name/source/folder are needed.
    item = dict(item)
    if item['type'] == 'nas':
        from api.webdav import _get_nas
        import hashlib
        nas = _get_nas(item['nas_idx'])
        item['nas_fingerprint'] = hashlib.sha256((nas['url'] + '\n' + nas['username']).encode()).hexdigest()
    from api.library import _load
    from core.jobs import job_key
    with LIBRARY_LOCK:
        entry = next((e for e in _load() if job_key(e) == job_key(item)), {})
        item['library_folder'] = entry.get('library_folder', '')
        return queue.submit([item], transcription_options(split_by_punctuation))


class FolderBatch(BaseModel):
    folder: str = ''
    include_children: bool = False


@router.post('/folder')
def submit_folder(req: FolderBatch):
    from api.library import _folder_path, _folder_list, sync_local_files
    from api import files, webdav
    import json
    folder = _folder_path(req.folder, allow_root=True)
    with LIBRARY_LOCK:
        if folder and folder not in _folder_list():
            raise HTTPException(404, '文件夹不存在')
        selected = [e for e in sync_local_files() if not e.get('archived') and (
            e.get('library_folder', '') == folder
            or req.include_children and bool(folder) and e.get('library_folder', '').startswith(folder + '/'))]
        pending = []
        skipped = 0
        for entry in selected:
            cache = (files.UPLOAD_DIR / entry['name']).with_suffix('.json') if entry['type'] == 'local' else webdav._read_cache_path(entry['nas_idx'], entry['path'])
            try:
                valid = cache.is_file() and isinstance(json.loads(cache.read_text(encoding='utf-8')), list)
            except (ValueError, OSError):
                valid = False
            if valid:
                skipped += 1
            else:
                item = {key: entry[key] for key in ('type', 'name', 'path', 'nas_idx', 'nas_name', 'library_folder') if key in entry}
                if item['type'] == 'nas':
                    import hashlib
                    nas = webdav._get_nas(item['nas_idx'])
                    item['nas_fingerprint'] = hashlib.sha256((nas['url'] + '\n' + nas['username']).encode()).hexdigest()
                pending.append(item)
        result = queue.submit(pending, transcription_options()) if pending else {'job_ids': [], 'submitted': 0, 'duplicates': 0}
    return {**result, 'skipped': skipped, 'selected': len(selected)}


@router.get('')
def report(status: Literal['all', 'queued', 'processing', 'done', 'error', 'cancelled'] = 'all',
           offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100)):
    return queue.report(status, offset, limit)


@router.post('/{identifier}/cancel')
def cancel(identifier: str):
    try:
        queue.cancel(identifier)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {'status': 'cancelled'}


@router.post('/{identifier}/retry')
def retry(identifier: str):
    try:
        return queue.retry(identifier)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@router.delete('/history')
def clear_history():
    return {'deleted': queue.clear_finished()}


@router.delete('/{identifier}')
def delete_job(identifier: str):
    try:
        queue.delete(identifier)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {'status': 'deleted'}