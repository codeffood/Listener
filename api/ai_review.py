"""Persistent preview/apply/restore. No paid calls until explicit user action."""
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import threading
from typing import Literal
import uuid

from fastapi import APIRouter, BackgroundTasks, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from core import ai_config
from core.ai_presentation import presentation, mapped_ranges
from core.ai_review import ReviewError, prepare, call_deepseek, validate_answer, build_candidate, PROMPT_VERSION
from core.settings import load_settings
from core.storage import LIBRARY_LOCK, write_json

router = APIRouter(prefix='/api/ai', tags=['ai-segmentation'])
REVIEW_DIR = Path('data/ai-reviews')
_request_lock = threading.Lock()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


class ConfigRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    base_url: str = Field('https://api.deepseek.com', max_length=200)
    model: str = Field('deepseek-flash', min_length=1, max_length=100, pattern=r'^[a-zA-Z0-9_.-]+$')
    timeout: int = Field(300, ge=30, le=600, strict=True)
    thinking: Literal['enabled', 'disabled'] = 'enabled'
    reasoning_effort: Literal['low', 'high', 'max'] = 'low'
    max_tokens: int = Field(32768, ge=1, le=393216, strict=True)
    api_key: str | None = Field(None, max_length=500)
    clear_api_key: bool = False


@router.get('/config')
def get_config():
    with LIBRARY_LOCK:
        return ai_config.public_config()


@router.put('/config')
def put_config(req: ConfigRequest):
    try:
        with LIBRARY_LOCK:
            return ai_config.save_config(req.model_dump(exclude={'api_key', 'clear_api_key'}), req.api_key, req.clear_api_key)
    except ValueError:
        raise HTTPException(400, '配置不合法：请检查官方 HTTPS 地址、模型、思考模式、输出预算及 Key；不能同时填写和删除 Key') from None


class Identity(BaseModel):
    model_config = ConfigDict(extra='forbid')
    type: Literal['local', 'nas']
    name: str = ''
    nas_idx: int = Field(-1, ge=-1)
    path: str = ''


class ApplyRequest(Identity):
    review_id: str
    expected_revision: int | None = Field(None, ge=0, strict=True)


class PreviewEditRequest(ApplyRequest):
    expected_revision: int = Field(ge=0, strict=True)
    action: Literal['merge', 'undo', 'reset']
    segment_id: int = Field(0, ge=0, strict=True)


class PreviewClipRequest(ApplyRequest):
    expected_revision: int = Field(ge=0, strict=True)
    segment_id: int = Field(ge=0, strict=True)


def identity_token(identity):
    token = identity.model_dump() if isinstance(identity, Identity) else identity
    return digest(token)


def review_file(identifier):
    try:
        if str(uuid.UUID(identifier)) != identifier:
            raise ValueError()
    except (ValueError, AttributeError):
        raise HTTPException(400, '校验记录编号无效') from None
    return REVIEW_DIR / (identifier + '.json')


def read_review(identifier):
    p = review_file(identifier)
    if not p.is_file():
        raise HTTPException(404, '校验记录不存在')
    return json.loads(p.read_text(encoding='utf-8'))


def read_segments(req):
    from api.segments import _cache_for
    from api.jobs import ensure_idle
    item, cache, root = _cache_for(req)
    ensure_idle(item)
    if not cache.resolve().is_relative_to(root.resolve()) or not cache.is_file():
        raise HTTPException(404, '请先生成分句')
    try:
        data = json.loads(cache.read_text(encoding='utf-8'))
    except (ValueError, OSError):
        raise HTTPException(409, '分句缓存无法读取，原文件未修改') from None
    return cache, data


def source_context(req):
    if req.type == 'nas':
        from api.webdav import _get_nas
        nas = _get_nas(req.nas_idx)
        return digest([nas['url'], nas['username']])
    return 'local'


def public_review(record, current=None):
    result = {k: record[k] for k in ('id', 'status', 'created_at', 'error', 'notes', 'before', 'candidate',
                                    'warnings', 'model', 'target_duration', 'changed_boundaries', 'diagnostics',
                                    'applied_at', 'restored_at') if k in record}
    result['revision'] = record.get('revision', 0)
    result['can_undo'] = bool(record.get('edit_history'))
    result['manual_adjusted'] = 'ai_candidate' in record and digest(record['candidate']) != digest(record['ai_candidate'])
    result['save_state'] = ('saved' if record['status'] == 'applied' else 'pending'
                            if record['status'] == 'ready' else record['status'])
    if current is not None and record['status'] in ('ready', 'applied'):
        matches = digest(current) == (digest(record['candidate']) if record['status'] == 'applied'
                                      else record['original_digest'])
        if not matches:
            result['save_state'] = 'stale'
    if record.get('status') in ('ready', 'applied'):
        try:
            result['presentation'] = presentation(record)
        except (ValueError, KeyError, IndexError, TypeError):
            # Never silently guess a mapping or modify an old preview.
            result['presentation_error'] = '无法可靠对应旧预览的位置，请查看原始全文对照；未重新请求 AI。'
    return result


def matching_preview(req, statuses=('ready',)):
    record = read_review(req.review_id)
    identity = Identity(**{k: getattr(req, k) for k in Identity.model_fields})
    if record['identity'] != identity.model_dump() or record['source_context'] != source_context(identity):
        raise HTTPException(409, '文件身份或 NAS 配置已变化，未修改')
    if record['status'] not in statuses:
        raise HTTPException(409, '没有可编辑的待应用预览；已保存的结果请先恢复或重新校验')
    if req.expected_revision is not None and req.expected_revision != record.get('revision', 0):
        raise HTTPException(409, '预览已被其他页面调整，请重新打开；未覆盖')
    cache, current = read_segments(identity)
    expected = digest(record['candidate']) if record['status'] == 'applied' else record['original_digest']
    if digest(current) != expected:
        raise HTTPException(409, '正式分句已发生编辑或重新生成，请重新打开核对；未覆盖')
    return record, identity, cache, current


@router.post('/preview/edit')
def edit_preview(req: PreviewEditRequest):
    with LIBRARY_LOCK:
        record, _, _, current = matching_preview(req)
        candidate = record['candidate']
        history = copy.deepcopy(record.get('edit_history', []))
        if req.action == 'undo':
            if not history:
                raise HTTPException(409, '没有可撤销的预览调整')
            candidate = history.pop()
        elif req.action == 'reset':
            candidate = record.get('ai_candidate', candidate)
            history = []
        else:
            if req.segment_id + 1 >= len(candidate):
                raise HTTPException(400, '最后一段没有下一段可合并')
            try:
                payload, ranges = mapped_ranges(record)
                merged = {'start_unit_id': ranges[req.segment_id]['start_unit_id'],
                          'end_unit_id': ranges[req.segment_id+1]['end_unit_id']}
                new_ranges = ranges[:req.segment_id] + [merged] + ranges[req.segment_id+2:]
                validate_answer({'segments': new_ranges, 'text_warnings': []}, payload)
                candidate = build_candidate(record['before'], payload, new_ranges, record['end_padding'])
            except (ValueError, KeyError, IndexError, TypeError):
                raise HTTPException(409, '无法安全合并：已手工修正段受保护，或原词级映射/时间无效；预览未改变') from None
            history.append(copy.deepcopy(record['candidate']))
            history = history[-20:]
        if 'ai_candidate' not in record:
            record['ai_candidate'] = copy.deepcopy(record['candidate'])
        record.update(candidate=copy.deepcopy(candidate), edit_history=history,
                      revision=record.get('revision', 0)+1)
        payload, ranges = mapped_ranges(record)
        old_cuts = {r['end_unit_id'] for r in payload['current_segments'][:-1]}
        new_cuts = {r['end_unit_id'] for r in ranges[:-1]}
        record['changed_boundaries'] = len(old_cuts ^ new_cuts)
        write_json(review_file(record['id']), record)
        return public_review(record, current)


@router.post('/preview/segment')
def preview_clip(req: PreviewClipRequest):
    # Playback renders the proposed interval without applying it to the real cache.
    with LIBRARY_LOCK:
        record, identity, cache, _ = matching_preview(req, ('ready', 'applied'))
        segments = copy.deepcopy(record['candidate'])
        if req.segment_id >= len(segments):
            raise HTTPException(400, '建议段不存在')
        offset = load_settings().get('seek_start_offset', .1)
        if identity.type == 'local':
            source = cache.with_suffix(Path(identity.name).suffix)
        else:
            from api import webdav
            nas = webdav._get_nas(identity.nas_idx)
            source = webdav._nas_audio_path(nas, identity.path)
    if identity.type == 'nas':
        from api import webdav
        with webdav._nas_audio_lock:
            if not source.exists():
                try:
                    data = webdav.wdav.download_bytes(nas['url'], nas['username'], nas['password'], identity.path)
                    source.parent.mkdir(parents=True, exist_ok=True)
                    source.write_bytes(data)
                except Exception:
                    raise HTTPException(502, 'NAS 媒体无法读取，请检查连接；分句未修改') from None
    try:
        from core.audio import sentence_clip
        audio = sentence_clip(source, segments, req.segment_id, offset, 1.0, True)
    except (ValueError, OSError, IndexError):
        raise HTTPException(400, '建议段音频无法生成，请检查原文件和时间边界；分句未修改') from None
    return Response(audio, media_type='audio/wav', headers={'Cache-Control': 'no-store'})


def recover_interrupted(record):
    if record['status'] == 'processing' and not _request_lock.locked():
        record.update(status='error', error='服务重启中断 AI 校验，原结果保留；请重新发起')
        write_json(review_file(record['id']), record)
    return record


def process_review(identifier, payload, config, key):
    diagnostics = {}
    try:
        with LIBRARY_LOCK:
            record = read_review(identifier)
        answer = call_deepseek(payload, config, key)
        diagnostics = getattr(answer, 'diagnostics', {})
        ranges, warnings = validate_answer(answer, payload)
        candidate = build_candidate(record['before'], payload, ranges, record['end_padding'])
        old_cuts = {r['end_unit_id'] for r in payload['current_segments'][:-1]}
        new_cuts = {r['end_unit_id'] for r in ranges[:-1]}
        record.update(status='ready', candidate=candidate, warnings=warnings, diagnostics=diagnostics,
                      changed_boundaries=len(old_cuts ^ new_cuts))
    except Exception as exc:
        with LIBRARY_LOCK:
            record = read_review(identifier)
        record.update(status='error', diagnostics=getattr(exc, 'diagnostics', None) or diagnostics,
                      error=str(exc) if isinstance(exc, ReviewError)
                      else 'AI 校验失败，原结果未修改；请稍后重试')
    finally:
        try:
            with LIBRARY_LOCK:
                write_json(review_file(identifier), record)
        finally:
            _request_lock.release()


@router.post('/reviews')
def start_review(req: Identity, background: BackgroundTasks):
    if not _request_lock.acquire(blocking=False):
        raise HTTPException(409, '已有 AI 校验请求，请等待完成')
    try:
        with LIBRARY_LOCK:
            if not ai_config.load_key():
                raise HTTPException(400, '请先在设置中保存 DeepSeek API Key')
            cache, original = read_segments(req)
            settings = load_settings()
            config, key = ai_config.load_config(), ai_config.load_key()
            payload, notes = prepare(original, settings['max_segment_duration'])
            # Budget check before queueing/requesting. No partial full-text review.
            if len(json.dumps(payload, ensure_ascii=False).encode()) > 170000:
                raise ReviewError('全文超过本版请求预算，未发送；不截断长文件')
            identifier = str(uuid.uuid4())
            record = {'id': identifier, 'status': 'processing', 'error': '', 'identity': req.model_dump(),
                'created_at': datetime.now(timezone.utc).isoformat(), 'before': original,
                'original_digest': digest(original), 'source_context': source_context(req),
                'notes': notes, 'candidate': [], 'warnings': [], 'changed_boundaries': 0,
                'model': config['model'], 'target_duration': settings['max_segment_duration'],
                'end_padding': settings.get('end_padding', 0.15), 'prompt_version': PROMPT_VERSION}
            # Keep only the latest unused preview per file. Applied rollback is separate.
            REVIEW_DIR.mkdir(parents=True, exist_ok=True)
            for p in REVIEW_DIR.glob('*.json'):
                if p.name.startswith('history-'):
                    continue
                old = json.loads(p.read_text(encoding='utf-8'))
                if old.get('identity') == req.model_dump():
                    # Only one request may run and the lock belongs to this new
                    # request. Any prior processing record is from a restart.
                    p.unlink()
            write_json(review_file(identifier), record)
        # Snapshot chosen model/key for this one request; key only lives in memory.
        background.add_task(process_review, identifier, payload, config, key)
        return public_review(record)
    except Exception as exc:
        _request_lock.release()
        if isinstance(exc, ReviewError):
            raise HTTPException(400, str(exc)) from None
        raise


@router.get('/reviews/{identifier}')
def review_status(identifier: str):
    with LIBRARY_LOCK:
        record = recover_interrupted(read_review(identifier))
        try:
            _, current = read_segments(Identity(**record['identity']))
        except HTTPException:
            current = None
        return public_review(record, current)


@router.post('/apply')
def apply_review(req: ApplyRequest):
    with LIBRARY_LOCK:
        record, identity, cache, current = matching_preview(req, ('ready', 'applied'))
        if record['status'] == 'applied':
            return {'segments': current, 'status': 'applied', 'review': public_review(record, current)}
        if digest(record['candidate']) == digest(current):
            record.update(status='applied', applied_at=datetime.now(timezone.utc).isoformat())
            write_json(review_file(req.review_id), record)
            return {'segments': current, 'status': 'unchanged', 'review': public_review(record, current)}
        history = {'identity': identity.model_dump(), 'source_context': record['source_context'],
                   'before': copy.deepcopy(current), 'applied_digest': digest(record['candidate']),
                   'model': record['model'], 'applied_at': datetime.now(timezone.utc).isoformat()}
        # Durable rollback is saved and validated before the atomic cache replacement.
        history_path = REVIEW_DIR / ('history-' + identity_token(identity) + '.json')
        previous_history = json.loads(history_path.read_text(encoding='utf-8')) if history_path.exists() else None
        write_json(history_path, history)
        try:
            write_json(cache, record['candidate'])
        except Exception:
            if previous_history is None:
                history_path.unlink(missing_ok=True)
            else:
                write_json(history_path, previous_history)
            raise
        record.update(status='applied', applied_at=history['applied_at'])
        write_json(review_file(req.review_id), record)
        return {'segments': record['candidate'], 'status': 'applied', 'review': public_review(record, record['candidate'])}


@router.post('/history')
def history_status(req: Identity):
    with LIBRARY_LOCK:
        _, current = read_segments(req)
        p = REVIEW_DIR / ('history-' + identity_token(req) + '.json')
        result = {'available': False}
        if p.is_file():
            history = json.loads(p.read_text(encoding='utf-8'))
            result.update(available=digest(current) == history['applied_digest'] and source_context(req) == history['source_context'],
                          applied_at=history['applied_at'])
        records = []
        if REVIEW_DIR.exists():
            for file in REVIEW_DIR.glob('*.json'):
                if file.name.startswith('history-'):
                    continue
                record = json.loads(file.read_text(encoding='utf-8'))
                if record.get('identity') == req.model_dump() and record['source_context'] == source_context(req):
                    records.append(record)
        if records:
            latest = max(records, key=lambda record: record['created_at'])
            result['preview'] = public_review(recover_interrupted(latest), current)
            if latest['status'] == 'applied' and result['preview']['save_state'] == 'saved':
                result['preview'].setdefault('applied_at', result.get('applied_at'))
        return result


@router.post('/restore')
def restore_review(req: Identity):
    with LIBRARY_LOCK:
        cache, current = read_segments(req)
        p = REVIEW_DIR / ('history-' + identity_token(req) + '.json')
        if not p.is_file():
            raise HTTPException(404, '没有可恢复的 AI 应用前版本')
        history = json.loads(p.read_text(encoding='utf-8'))
        if digest(current) != history['applied_digest'] or source_context(req) != history['source_context']:
            raise HTTPException(409, 'AI 应用后又发生编辑或重分句，拒绝覆盖；原结果保留')
        write_json(cache, history['before'])
        p.unlink()
        for file in REVIEW_DIR.glob('*.json'):
            if file.name.startswith('history-'):
                continue
            record = json.loads(file.read_text(encoding='utf-8'))
            if (record.get('identity') == req.model_dump() and record.get('status') == 'applied'
                    and digest(record['candidate']) == history['applied_digest']):
                record.update(status='ready', restored_at=datetime.now(timezone.utc).isoformat())
                write_json(file, record)
        return {'segments': history['before'], 'status': 'restored'}