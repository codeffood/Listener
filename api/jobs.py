"""Unified queue API and adapter to existing local/NAS transcription engines."""
from pathlib import Path
import json
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from core.jobs import JobQueue, ComputeBusy
from core.settings import load_settings
from core.storage import LIBRARY_LOCK

router = APIRouter(prefix='/api/jobs', tags=['transcription-jobs'])


def transcription_options(split_by_punctuation=None, execution_mode=None):
    settings = load_settings()
    # Do not persist NAS URLs, usernames, passwords or unrelated configuration.
    options = {key: settings[key] for key in (
        'whisper_model', 'min_segment_duration', 'max_segment_duration', 'merge_threshold',
        'split_by_punctuation', 'use_srt', 'end_padding', 'vad_min_silence_ms')}
    if split_by_punctuation is not None:
        options['split_by_punctuation'] = split_by_punctuation
    from core.remote import execution_snapshot
    options['execution'] = execution_snapshot(execution_mode)
    return options


def run_transcription(item, options, progress):
    if item['type'] == 'compute':
        from api.compute import run_compute
        from core.execution import compute_pool
        reserved=getattr(progress,'resource_reserved',False)
        if not reserved and not compute_pool.try_acquire():
            raise ComputeBusy()
        try:
            return run_compute(item, options, progress)
        finally:
            if not reserved:compute_pool.release()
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
            if hasattr(progress,'state'):
                from core.remote import finish_remote
                finish_remote(progress)
            return len(cached)
        from core.remote import remote_transcribe, finish_remote
        if hasattr(progress, 'state'):
            remote = remote_transcribe(item, options, progress, path)
            if remote is not None:
                from core.storage import write_json
                from core.remote import source_descriptor
                if source_descriptor(item,path,options.get('use_srt',False)) != progress.state['source']:
                    raise ValueError('本地文件已变化，远端结果未保存')
                write_json(files._cache_path(path), remote)
                finish_remote(progress)
                return len(remote)
        reserved=getattr(progress,'resource_reserved',False)
        if not reserved and not files._transcribe_lock.try_acquire():raise ComputeBusy()
        try:
            return files._do_transcribe(path, settings_override=options, progress=progress, raise_errors=True, lock_held=True)
        finally:
            if not reserved:files._transcribe_lock.release()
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
            if hasattr(progress,'state'):
                from core.remote import finish_remote
                finish_remote(progress)
            return len(cached)
        except (ValueError, OSError):
            pass
    from core.remote import remote_transcribe, finish_remote
    if hasattr(progress, 'state'):
        remote = remote_transcribe(item, options, progress)
        if remote is not None:
            from core.storage import write_json
            from core.remote import source_descriptor
            if source_descriptor(item) != progress.state['source']:
                raise ValueError('NAS配置或原文件已变化，远端结果未保存')
            write_json(webdav._nas_cache_path(item['nas_idx'], item['path']), remote)
            finish_remote(progress)
            return len(remote)
    reserved=getattr(progress,'resource_reserved',False)
    if not reserved and not files._transcribe_lock.try_acquire():raise ComputeBusy()
    try:
        return webdav._do_nas_transcribe(nas, item['path'], webdav._nas_cache_path(item['nas_idx'], item['path']),
            (item['nas_idx'], item['path']), settings_override=options, progress=progress, raise_errors=True,lock_held=True)
    finally:
        if not reserved:files._transcribe_lock.release()


from core.execution import load_config as execution_config
from core.execution import compute_pool, effective_workers


def admit_job(row):
    item=json.loads(row['item']);options=json.loads(row['options']);state=json.loads(row['state'] or '{}')
    local=item['type']=='compute' or options.get('execution',{}).get('mode','local')=='local' or state.get('actual')=='local'
    if not local:return False  # Remote dispatch/polling needs no CPU reservation.
    return True if compute_pool.try_acquire() else None


queue = JobQueue(Path('data/transcription-jobs.sqlite3'), run_transcription,
                 workers=lambda: max(effective_workers(), 4), admission=admit_job, release=compute_pool.release)


def ensure_idle(item):
    if queue.get_active(item):
        raise HTTPException(409, '该文件正在排队或分句，请等待完成，或先取消等待任务')


def enqueue_one(item, split_by_punctuation=None, execution_mode=None):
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
        try:
            return queue.submit([item], transcription_options(split_by_punctuation, execution_mode))
        except ValueError as exc:
            raise HTTPException(400,str(exc)) from None


class FolderBatch(BaseModel):
    folder: str = ''
    include_children: bool = False
    execution_mode: Literal['local','remote','auto'] | None = None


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
        try:
            result = queue.submit(pending, transcription_options(execution_mode=req.execution_mode)) if pending else {'job_ids': [], 'submitted': 0, 'duplicates': 0}
        except ValueError as exc:
            raise HTTPException(400,str(exc)) from None
    return {**result, 'skipped': skipped, 'selected': len(selected)}


@router.get('')
def report(status: Literal['all', 'queued', 'processing', 'remote_wait', 'done', 'error', 'cancelled'] = 'all',
           offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100)):
    return queue.report(status, offset, limit)


@router.get('/selection')
def selection(status: Literal['all','queued','processing','remote_wait','done','error','cancelled']='all'):
    try:return {'ids':queue.selection(status)}
    except ValueError as exc:raise HTTPException(400,str(exc)) from None


def safe_action(identifier, action, execution_mode=None):
    import json
    from core.remote import request, Unavailable, execution_snapshot
    row=queue.get(identifier);state=json.loads(row.get('state') or '{}')
    item=json.loads(row['item'])
    if item['type']=='compute':
        from api.compute import LOCK, release
        with LOCK:
            if action=='retry':raise ValueError('接收计算任务请由原调用端重试')
            status=queue.get(identifier)['status']
            if action=='delete' and status=='processing':raise ValueError('正在计算，不能删除')
            if action=='cancel' or status=='queued':queue.cancel(identifier)
            release(item['request_id'])
            return queue.delete(identifier) if action=='delete' else None
    if action in ('cancel','delete') and row['status'] in ('queued','remote_wait','error') and state.get('request_id'):
        with queue.lock:
            latest=queue.get(identifier)
            if latest['status'] not in ('queued','remote_wait','error'):raise ValueError('任务已开始，不能取消或删除')
            try:
                remote=request(state['remote_base'],'/api/compute/tasks/'+state['request_id'],timeout=5)
                if remote.get('status') in ('done','error','cancelled','expired'):
                    result={'status':'cancelled'}
                else:result=request(state['remote_base'],'/api/compute/tasks/'+state['request_id']+'/cancel',{},timeout=5)
            except (Unavailable,ValueError):raise ValueError('远端取消未确认，保留任务并等待恢复') from None
            if result.get('status')!='cancelled':raise ValueError('远端取消未确认')
            if action=='cancel' and latest['status']=='error':raise ValueError('任务已失败，请删除记录或重试')
            return queue.cancel(identifier) if action=='cancel' else queue.delete(identifier)
    if action=='retry':
        if row['status'] not in ('error','cancelled'):raise ValueError('仅可重试明确失败或取消的任务')
        if state.get('request_id') and row['status']=='error':
            try:remote=request(state['remote_base'],'/api/compute/tasks/'+state['request_id'],timeout=5)
            except (Unavailable,ValueError):raise ValueError('远端执行状态未知，不能重复识别') from None
            if remote.get('status') not in ('error','cancelled','expired'):
                raise ValueError('远端仍在执行、已有结果或状态未知，不能重复识别')
        item=json.loads(row['item']);options=json.loads(row['options'])
        if item['type']=='compute':raise ValueError('接收计算任务请由原调用端重试')
        # A retry is a new submission: retain recognition options, but resolve
        # its execution node from the CURRENT saved server configuration.
        options['execution']=execution_snapshot(execution_mode)
        return queue.submit([item],options)
    return queue.cancel(identifier) if action=='cancel' else queue.delete(identifier)


class BulkRequest(BaseModel):
    model_config = {'extra':'forbid'}
    action: Literal['cancel','delete','retry']
    ids: list[str] = Field(min_length=1,max_length=5000)
    execution_mode: Literal['local','remote','auto'] | None = None


class RetryRequest(BaseModel):
    model_config = {'extra':'forbid'}
    execution_mode: Literal['local','remote','auto'] | None = None


@router.post('/bulk')
def bulk(req: BulkRequest):
    result=[]
    for identifier in dict.fromkeys(req.ids):
        try:name=json.loads(queue.get(identifier)['item']).get('name',identifier)
        except LookupError:name=identifier
        try:
            extra=safe_action(identifier,req.action,req.execution_mode)
            result.append({'id':identifier,'name':name,'success':True,'result':extra})
        except (LookupError,ValueError,HTTPException) as exc:
            result.append({'id':identifier,'name':name,'success':False,'reason':exc.detail if isinstance(exc,HTTPException) else str(exc)})
    return {'results':result,'succeeded':sum(r['success'] for r in result),'skipped':sum(not r['success'] for r in result)}


@router.post('/{identifier}/cancel')
def cancel(identifier: str):
    try:
        safe_action(identifier,'cancel')
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {'status': 'cancelled'}


@router.post('/{identifier}/retry')
def retry(identifier: str, req: RetryRequest | None = None):
    try:
        return safe_action(identifier,'retry',req.execution_mode if req else None)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@router.delete('/history')
def clear_history():
    identifiers=[j for j in queue.selection() if queue.get(j)['status'] not in ('queued','processing','remote_wait')]
    deleted=0
    for identifier in identifiers:
        try:safe_action(identifier,'delete');deleted+=1
        except (ValueError,LookupError,HTTPException):pass
    return {'deleted':deleted}


@router.delete('/{identifier}')
def delete_job(identifier: str):
    try:
        safe_action(identifier,'delete')
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {'status': 'deleted'}