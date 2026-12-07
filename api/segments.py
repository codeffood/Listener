"""Manual sentence text corrections; never re-transcribe or alter timing/media."""
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from core.storage import LIBRARY_LOCK, write_json

router = APIRouter(prefix='/api/segments', tags=['sentence-text'])


class TextCorrection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    type: Literal['local', 'nas']
    name: str = ''
    nas_idx: int = Field(-1, ge=-1)
    path: str = ''
    segment_id: int = Field(ge=0)
    expected_text: str = Field(max_length=20000, strict=True)
    expected_start: float = Field(allow_inf_nan=False)
    expected_end: float = Field(allow_inf_nan=False)
    expected_revision: int = Field(0, ge=0)
    text: str | None = Field(None, max_length=20000, strict=True)
    restore_original: bool = False


def _cache_for(req):
    from api import files, webdav, archive, library
    from api.archive import _safe_name, _safe_folder
    entries = library._load()
    if req.type == 'local':
        _safe_name(req.name)
        if Path(req.name).suffix.lower() not in files.AUDIO_MIME:
            raise HTTPException(400, '仅允许编辑音频或视频的分句文本')
        item = {'type': 'local', 'name': req.name}
        owner = next((e for e in entries if e['type'] == 'local' and e['name'] == req.name), None)
        if owner and owner.get('archived'):
            source = _safe_folder(owner.get('archive_folder', '')) / req.name
            root = archive.ARCHIVE_DIR
        else:
            source = files.UPLOAD_DIR / req.name
            root = files.UPLOAD_DIR
        if not source.resolve().is_relative_to(root.resolve()) or not source.is_file():
            raise HTTPException(404, '文件不存在，请刷新文件列表')
        siblings = [p for p in source.parent.iterdir() if p.is_file()
                    and p.stem == source.stem and p.suffix.lower() in files.AUDIO_MIME]
        if len(siblings) > 1:
            raise HTTPException(409, '存在共用缓存的同名媒体，无法安全确定归属，未修改任何文件')
        return item, source.with_suffix('.json'), root
    if req.nas_idx < 0 or not req.path or '\\' in req.path or any(
            part in ('.', '..') for part in req.path.split('/')):
        raise HTTPException(400, 'NAS 文件路径不合法')
    webdav._get_nas(req.nas_idx)
    item = {'type': 'nas', 'nas_idx': req.nas_idx, 'path': req.path}
    owner = next((e for e in entries if e['type'] == 'nas' and e['nas_idx'] == req.nas_idx
                  and e['path'] == req.path), None)
    if owner is None:
        raise HTTPException(404, '文件不在库中，请刷新文件列表')
    if owner.get('archived'):
        name = owner.get('archive_cache_name')
        if not name:
            raise HTTPException(404, '归档分句不存在')
        _safe_name(name)
        return item, _safe_folder(owner.get('archive_folder', '')) / name, archive.ARCHIVE_DIR
    # The old NAS cache schema keys by basename. Do not write an ambiguous cache
    # for two different paths or mp3/mp4 versions of the same episode.
    collisions = [e for e in entries if e['type'] == 'nas' and not e.get('archived')
                  and e['nas_idx'] == req.nas_idx and Path(e['path']).stem == Path(req.path).stem]
    if len({e['path'] for e in collisions}) > 1:
        raise HTTPException(409, '存在同名 NAS 分句缓存，无法安全确定归属，未修改任何文件')
    return item, webdav._read_cache_path(req.nas_idx, req.path), webdav.NAS_CACHE_DIR


@router.patch('/text')
def correct_text(req: TextCorrection):
    if not req.restore_original and (req.text is None or not req.text.strip()):
        raise HTTPException(400, '句子文本不能为空')
    with LIBRARY_LOCK:
        item, cache, root = _cache_for(req)
        from api.jobs import ensure_idle
        ensure_idle(item)
        if not cache.resolve().is_relative_to(root.resolve()) or cache.suffix != '.json':
            raise HTTPException(400, '分句缓存路径不合法')
        if not cache.is_file():
            raise HTTPException(404, '请先对文件分句')
        try:
            segments = json.loads(cache.read_text(encoding='utf-8'))
        except (ValueError, OSError):
            raise HTTPException(409, '分句缓存无法读取，原文件未修改')
        if not isinstance(segments, list) or req.segment_id >= len(segments):
            raise HTTPException(404, '该句已不存在，请重新打开文件')
        segment = segments[req.segment_id]
        if not isinstance(segment, dict):
            raise HTTPException(409, '分句缓存格式不正确，原文件未修改')
        # Compare-and-save protects against another browser editing/restoring,
        # and against most regenerated caches while an editor is still open.
        if (segment.get('text') != req.expected_text or segment.get('start') != req.expected_start
                or segment.get('end') != req.expected_end
                or segment.get('text_revision', 0) != req.expected_revision):
            raise HTTPException(409, '本句已被其他页面修改或重新分句，请重新打开文件后编辑；未覆盖新结果')
        original = segment.get('original_text', segment['text'])
        text = original if req.restore_original else ' '.join(req.text.split())
        if text != segment['text']:
            segment['original_text'] = original
            segment['text'] = text
            segment['text_edited'] = text != original
            segment['text_revision'] = segment.get('text_revision', 0) + 1
            segment['text_modified_at'] = datetime.now(timezone.utc).isoformat()
            # Keep words/time boundaries as the unmodified recognition evidence;
            # corrected text need not have a one-to-one word timestamp mapping.
            write_json(cache, segments)
        return {'segment_id': req.segment_id, 'segment': segment}