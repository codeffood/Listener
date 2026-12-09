"""Persistent text-sidecar translations, never rewriting segmentation caches."""
from datetime import datetime,timezone
import json
from pathlib import Path
import uuid

from fastapi import APIRouter,BackgroundTasks,HTTPException

from api.ai_review import Identity, read_segments, source_context, digest, _request_lock
from core import ai_config,translation
from core.ai_review import ReviewError
from core.storage import LIBRARY_LOCK,write_json

router=APIRouter(prefix='/api/ai/translations',tags=['translation'])
ROOT=Path('data/translations')
REQUESTS=Path('data/translation-requests')


class TranslationRequest(Identity):
    force: bool=False


def location(identity, context):
    return ROOT/(digest([identity.model_dump(),context])+'.json')


def read_saved(identity,context):
    path=location(identity,context)
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def request_path(identifier):
    try:
        if str(uuid.UUID(identifier))!=identifier:raise ValueError()
    except (ValueError,AttributeError):raise HTTPException(400,'翻译记录编号无效') from None
    return REQUESTS/(identifier+'.json')


def public(record):
    return {k:record[k] for k in ['id','status','created_at','finished_at','error','diagnostics','translated_count'] if k in record}


def recover(record):
    if record['status']=='processing' and not _request_lock.locked():
        record.update(status='error',error='服务重启中断翻译，已有译文保留；重新发送需确认费用')
        write_json(request_path(record['id']),record)
    return record


@router.post('/status')
def status(req:Identity):
    with LIBRARY_LOCK:
        _,segments=read_segments(req);source=translation.texts(segments);context=source_context(req)
        result={'source_texts':source,'translations':translation.aligned(source,read_saved(req,context))}
        records=[]
        for p in REQUESTS.glob('*.json'):
            r=json.loads(p.read_text(encoding='utf-8'))
            if r['identity']==req.model_dump() and r['context']==context:records.append(r)
        if records:result['request']=public(recover(max(records,key=lambda r:r['created_at'])))
        return result


@router.get('/{identifier}')
def request_status(identifier:str):
    with LIBRARY_LOCK:
        path=request_path(identifier)
        if not path.exists():raise HTTPException(404,'翻译记录不存在')
        return public(recover(json.loads(path.read_text(encoding='utf-8'))))


def process(identifier,payload,config,key):
    diagnostics={}
    try:
        record=json.loads(request_path(identifier).read_text(encoding='utf-8'))
        lines,diagnostics=translation.translate(payload,config,key)
        identity=Identity(**record['identity'])
        with LIBRARY_LOCK:
            _,current=read_segments(identity)
            if translation.texts(current)!=record['source_texts'] or source_context(identity)!=record['context']:
                raise ReviewError('翻译期间英文/分段或NAS配置发生变化，未保存，请核对后重新翻译')
            saved=read_saved(identity,record['context']);entries=saved.get('entries',{})
            row_keys=translation.row_keys(record['source_texts'])
            for line in lines:
                text=record['source_texts'][line['id']]
                entries[row_keys[line['id']]]={'source_text':text,'zh':line['zh'].strip()}
            # Drop obsolete texts for bounded per-file storage. Identical text
            # may safely reuse translation after reindexing, never by row ID alone.
            keys=set(row_keys)
            saved={'entries':{k:v for k,v in entries.items() if k in keys},'model':config['model'],
                   'updated_at':datetime.now(timezone.utc).isoformat()}
            write_json(location(identity,record['context']),saved)
            record.update(status='done',translated_count=len(lines),diagnostics=diagnostics,error='')
    except Exception as exc:
        record=json.loads(request_path(identifier).read_text(encoding='utf-8'))
        record.update(status='error',error=str(exc) if isinstance(exc,ReviewError) else '翻译失败，已有数据保留',
                      diagnostics=getattr(exc,'diagnostics',None) or diagnostics)
    finally:
        try:
            record['finished_at']=datetime.now(timezone.utc).isoformat()
            with LIBRARY_LOCK:write_json(request_path(identifier),record)
        finally:_request_lock.release()


@router.post('')
def start(req:TranslationRequest,background:BackgroundTasks):
    if not _request_lock.acquire(blocking=False):raise HTTPException(409,'已有AI分句/翻译请求，请等待完成')
    try:
        identity=Identity(**req.model_dump(exclude={'force'}))
        with LIBRARY_LOCK:
            _,segments=read_segments(identity);source=translation.texts(segments);context=source_context(identity)
            cached=translation.aligned(source,read_saved(identity,context))
            requested=[i for i,t in enumerate(cached) if req.force or not t]
            if not requested:
                _request_lock.release()
                return {'status':'cached','source_texts':source,'translations':cached}
            key=ai_config.load_key()
            if not key:raise HTTPException(400,'请先在设置页保存DeepSeek API Key')
            config=ai_config.load_config();payload=translation.prepare(source,requested)
            identifier=str(uuid.uuid4());record={'id':identifier,'identity':identity.model_dump(),'context':context,
                'source_texts':source,'status':'processing','created_at':datetime.now(timezone.utc).isoformat(),'error':''}
            REQUESTS.mkdir(parents=True,exist_ok=True)
            for p in REQUESTS.glob('*.json'):
                old=json.loads(p.read_text(encoding='utf-8'))
                if old['identity']==record['identity']:p.unlink()
            write_json(request_path(identifier),record)
        background.add_task(process,identifier,payload,config,key)
        return public(record)
    except Exception as exc:
        _request_lock.release()
        if isinstance(exc,ReviewError):raise HTTPException(400,str(exc)) from None
        raise