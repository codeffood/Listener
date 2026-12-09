"""Optional unauthenticated LAN compute API; NAS is read locally, never proxied."""
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
from typing import Literal

from fastapi import APIRouter, HTTPException, UploadFile, File, Form
from pydantic import BaseModel, ConfigDict, Field

from core.execution import load_config, protocol_info, node_id, nas_fingerprint, MODELS, effective_workers
from core.storage import write_json

router = APIRouter(prefix='/api/compute', tags=['compute'])
ROOT = Path('data/compute-tasks')
LOCK = threading.RLock()


class Options(BaseModel):
    model_config = ConfigDict(extra='forbid')
    whisper_model: Literal['tiny.en','base.en','small.en','medium.en']
    min_segment_duration: float = Field(ge=0, le=60, allow_inf_nan=False)
    max_segment_duration: float = Field(gt=0, le=60, allow_inf_nan=False)
    merge_threshold: float = Field(ge=0, le=10, allow_inf_nan=False)
    split_by_punctuation: bool
    use_srt: bool
    end_padding: float = Field(ge=0, le=1, allow_inf_nan=False)
    vad_min_silence_ms: int = Field(ge=100, le=2000)


class Source(BaseModel):
    model_config = ConfigDict(extra='forbid')
    type: Literal['nas', 'upload']
    nas_idx: int = Field(-1, ge=-1)
    path: str = Field('', max_length=2048)
    nas_fingerprint: str = ''
    version: dict[str,str] = Field(default_factory=dict)
    name: str = ''
    sha256: str = ''
    size: int = Field(0, ge=0)
    srt_sha256: str = ''

    def descriptor(self):
        if self.type == 'nas':
            return {'type':'nas','nas_idx':self.nas_idx,'path':self.path,
                    'nas_fingerprint':self.nas_fingerprint,'version':self.version}
        result={'type':'upload','name':self.name,'sha256':self.sha256,'size':self.size}
        if self.srt_sha256:result['srt_sha256']=self.srt_sha256
        return result


class Task(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_id: str = Field(pattern=r'^[0-9a-f]{32}$')
    caller_node: str = Field(pattern=r'^[0-9a-f]{32}$')
    source: Source
    options: Options
    protocol: int
    algorithm: str
    segmentation_version: int


def path_for(identifier):
    import re
    if not re.fullmatch('[0-9a-f]{32}', identifier):
        raise HTTPException(400, '任务编号无效')
    return ROOT/(identifier+'.json')


def enabled():
    if not load_config()['receive_enabled']:
        raise HTTPException(403, '本节点未开启接收计算任务')


@router.get('/info')
def info():
    from core.settings import load_settings
    config = load_config()
    from api.jobs import queue
    return {**protocol_info(), 'node_id': node_id(), 'node_name': config['node_name'],
            'receive_enabled': config['receive_enabled'], 'workers': effective_workers(config),
            'parallel_enabled': config['parallel_enabled'],
            'models': MODELS, 'queued':queue.report()['counts'].get('queued',0), 'nas_sources': {str(i):nas_fingerprint(nas)
                for i,nas in enumerate(load_settings().get('nas_list', []))}}


def validate_source(source):
    from api.files import AUDIO_MIME
    if source['type'] == 'upload':
        import re
        if (Path(source['name']).name != source['name'] or '\\' in source['name']
                or Path(source['name']).suffix.lower() not in AUDIO_MIME
                or not re.fullmatch('[0-9a-f]{64}',source['sha256'])):
            raise HTTPException(400, '上传媒体文件名无效')
        if source.get('srt_sha256') and not re.fullmatch('[0-9a-f]{64}',source['srt_sha256']):
            raise HTTPException(400, '字幕校验值无效')
        return
    from api.webdav import _get_nas
    path = source['path']
    if '\\' in path or not path.startswith('/') or any(p in ('.', '..') for p in path.split('/')) or Path(path).suffix.lower() not in AUDIO_MIME:
        raise HTTPException(400, 'NAS路径无效')
    nas = _get_nas(source['nas_idx'])
    root = nas.get('root', '/').rstrip('/')
    if root and not (path == root or path.startswith(root+'/')):
        raise HTTPException(400, 'NAS路径超出配置根目录')
    if source['nas_fingerprint'] != nas_fingerprint(nas):
        raise HTTPException(409, 'NAS配置不一致')


def submit(task, upload=None, subtitle=None):
    from api.jobs import queue
    enabled()
    payload = task.model_dump(exclude_defaults=False)
    # Canonical source encoding also used by callers for result identity checks.
    source = task.source.descriptor()
    payload['source'] = source
    if any(payload[k] != v for k,v in protocol_info().items()) or task.caller_node == node_id():
        raise HTTPException(409, '代码版本不同或调用端为本节点')
    validate_source(source)
    digest = hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()
    path = path_for(task.request_id)
    with LOCK:
        if path.exists():
            record = json.loads(path.read_text())
            if record['digest'] != digest:
                raise HTTPException(409, '同一编号对应不同参数')
            if upload: Path(upload).unlink(missing_ok=True)
            if not record.get('expired') and not record.get('queue_id'):
                item={'type':'compute','request_id':task.request_id,'name':Path(source.get('path') or source.get('name','')).name}
                submitted=queue.submit([item],payload['options'],start=False)
                record['queue_id']=submitted['job_ids'][0];write_json(path,record)
                queue.start()
            return task_status(task.request_id)
        if len(queue.report()['active']) >= load_config()['max_pending']:
            raise HTTPException(429, '计算队列已满')
        record = {'request':payload, 'digest':digest, 'created':time.time(), 'queue_id':'', 'expired':False}
        ROOT.mkdir(parents=True,exist_ok=True)
        if upload:
            destination = ROOT/(task.request_id+Path(source['name']).suffix.lower())
            Path(upload).replace(destination)
            record['upload'] = str(destination)
            if subtitle:
                destination.with_suffix('.srt').write_bytes(subtitle)
        try:
            write_json(path,record)
        except Exception:
            # Uncommitted uploads are never allowed to remain as disk litter.
            for artifact in ROOT.glob(task.request_id+'.*'):
                artifact.unlink(missing_ok=True)
            raise
        item={'type':'compute','request_id':task.request_id,'name':Path(source.get('path') or source.get('name','')).name}
        result=queue.submit([item],payload['options'],start=False)
        record['queue_id']=result['job_ids'][0];write_json(path,record)
        queue.start();queue.wakeup.set()
        return task_status(task.request_id)


@router.post('/tasks')
def create(task: Task):
    if task.source.type != 'nas':
        raise HTTPException(400,'本入口只接收NAS路径任务')
    return submit(task)


@router.post('/upload')
async def upload(metadata: str = Form(...), file: UploadFile = File(...), subtitle: UploadFile | None = File(None)):
    enabled()
    try:
        task=Task.model_validate_json(metadata)
    except ValueError:
        raise HTTPException(400,'上传任务参数无效') from None
    if task.source.type!='upload':raise HTTPException(400,'上传来源类型无效')
    temporary=None
    try:
        digest=hashlib.sha256();size=0
        ROOT.mkdir(parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=ROOT,delete=False) as output:
            temporary=output.name
            while data:=await file.read(1024*1024):
                size+=len(data)
                if size>load_config()['max_media_mb']*1024**2:raise HTTPException(413,'上传文件过大')
                digest.update(data);output.write(data)
        if size!=task.source.size or digest.hexdigest()!=task.source.sha256:
            raise HTTPException(400,'上传文件校验失败')
        content=await subtitle.read(4*1024**2+1) if subtitle else None
        if content is not None and (len(content)>4*1024**2 or hashlib.sha256(content).hexdigest()!=task.source.srt_sha256):
            raise HTTPException(400,'SRT字幕校验失败')
        if task.source.srt_sha256 and content is None:raise HTTPException(400,'缺少SRT字幕')
        return submit(task,temporary,content)
    finally:
        if temporary:Path(temporary).unlink(missing_ok=True)
        await file.close()
        if subtitle:await subtitle.close()


@router.get('/tasks/{identifier}')
def task_status(identifier):
    from api.jobs import queue
    path=path_for(identifier)
    if not path.exists():raise HTTPException(404,'任务不存在')
    record=json.loads(path.read_text())
    if record['expired']:return {'request_id':identifier,'status':'expired','stage':'结果已过期或释放'}
    if not record['queue_id']:return {'request_id':identifier,'status':'queued','stage':'准备入队'}
    try:job=queue.get(record['queue_id'])
    except LookupError: return {'request_id':identifier,'status':'expired','stage':'任务记录已删除'}
    position=next((j.get('position',0) for j in queue.report()['active'] if j['id']==record['queue_id']),0)
    return {'request_id':identifier,'status':job['status'],'stage':job['stage'],'message':job['message'],'position':position}


@router.get('/tasks/{identifier}/result')
def result(identifier):
    with LOCK:
        status=task_status(identifier)
        if status['status']!='done':raise HTTPException(409,'任务未完成或已释放')
        record=read_record(identifier);data=ROOT/(identifier+'.result.json')
        if not data.exists():raise HTTPException(409,'结果不存在，请核对计算任务')
        return {'request_id':identifier,'source':record['request']['source'],'options':record['request']['options'],
                'segments':json.loads(data.read_text())}


def read_record(identifier):
    path=path_for(identifier)
    if not path.exists():raise HTTPException(404,'任务不存在')
    return json.loads(path.read_text())


@router.post('/tasks/{identifier}/cancel')
def cancel(identifier):
    from api.jobs import queue
    with LOCK:
        record=read_record(identifier)
        if record.get('cancelled'):return {'request_id':identifier,'status':'cancelled'}
        if not record['queue_id']:
            record.update(cancelled=True,expired=True);write_json(path_for(identifier),record)
            return {'request_id':identifier,'status':'cancelled'}
        try:
            job=queue.get(record['queue_id'])
            if job['status']!='cancelled':queue.cancel(record['queue_id'])
        except (ValueError,LookupError):raise HTTPException(409,'远端任务已开始或不存在，不能确认取消') from None
        record['cancelled']=True;write_json(path_for(identifier),record)
        release(identifier)
        return {'request_id':identifier,'status':'cancelled'}


@router.post('/tasks/{identifier}/release')
def release(identifier):
    from api.jobs import queue
    with LOCK:
        record=read_record(identifier)
        try:active=record['queue_id'] and queue.get(record['queue_id'])['status'] in ('queued','processing','remote_wait')
        except LookupError:active=False
        if active:raise HTTPException(409,'任务未结束，不能释放')
        for file in ROOT.glob(identifier+'.*'):
            if file!=path_for(identifier):file.unlink(missing_ok=True)
        record['expired']=True;record.pop('upload',None)
        record['request'].pop('source',None);record['request'].pop('options',None)
        write_json(path_for(identifier),record)
        return {'request_id':identifier,'status':'released'}


def run_compute(item, options, progress):
    from core.transcriber import transcribe
    from core.webdav import get_client,download_file
    identifier=item['request_id'];record=json.loads(path_for(identifier).read_text())
    if record['expired']:raise ValueError('计算任务已过期')
    result_path=ROOT/(identifier+'.result.json')
    source=record['request']['source'];validate_source(source)
    if result_path.exists():
        # Crash after result write but before queue status/save cleanup.
        if source['type']=='upload':
            uploaded=Path(record['upload']);uploaded.unlink(missing_ok=True)
            uploaded.with_suffix('.srt').unlink(missing_ok=True)
        return len(json.loads(result_path.read_text()))
    with tempfile.TemporaryDirectory(prefix='listener-compute-') as temporary:
        if source['type']=='nas':
            from api.webdav import _get_nas
            nas=_get_nas(source['nas_idx']);client=get_client(nas['url'],nas['username'],nas['password'])
            client.webdav.disable_check=False
            info=client.info(source['path']);version={k:str(info.get(k,'')) for k in ('size','modified','etag')}
            if version!=source['version']:raise ValueError('NAS文件版本变化，请重新提交')
            if int(info.get('size') or 0)>load_config()['max_media_mb']*1024**2:raise ValueError('NAS媒体超过大小限制')
            path=Path(temporary)/('source'+Path(source['path']).suffix);progress('下载NAS原文件')
            download_file(nas['url'],nas['username'],nas['password'],source['path'],str(path))
            if path.stat().st_size>load_config()['max_media_mb']*1024**2:
                raise ValueError('下载媒体超过容量限制')
            srt=None
            if options['use_srt']:
                for ext in ('.srt','.SRT'):
                    remote=str(Path(source['path']).with_suffix(ext))
                    if client.check(remote):
                        if int(client.info(remote).get('size') or 0)>4*1024**2:
                            raise ValueError('NAS字幕超过4MB限制')
                        srt=Path(temporary)/'source.srt'
                        try:download_file(nas['url'],nas['username'],nas['password'],remote,str(srt))
                        except Exception:
                            srt=None
                            continue
                        break
        else:
            path=Path(record['upload']);srt=path.with_suffix('.srt') if source.get('srt_sha256') else None
        progress('本机语音识别与分句（不再转发）')
        segments=transcribe(str(path),model_name=options['whisper_model'],min_duration=options['min_segment_duration'],
            max_duration=options['max_segment_duration'],merge_threshold=options['merge_threshold'],
            srt_path=str(srt) if srt else None,split_by_punctuation=options['split_by_punctuation'],
            use_srt=options['use_srt'],end_padding=options['end_padding'],vad_min_silence_ms=options['vad_min_silence_ms'])
        from core.remote import validated_result
        validated_result(segments)
        if source['type']=='nas':
            after=client.info(source['path'])
            if {k:str(after.get(k,'')) for k in ('size','modified','etag')}!=source['version']:
                raise ValueError('NAS原文件在识别过程中发生变化')
        write_json(result_path,segments)
        # Original media is only required until recognition finishes, not until
        # the caller retrieves JSON. Upload retry deduplicates from the record.
        if source['type']=='upload':
            path.unlink(missing_ok=True)
            if srt:srt.unlink(missing_ok=True)
        return len(segments)


def cleanup_expired():
    if not ROOT.exists():return
    cutoff=time.time()-load_config()['retention_hours']*3600
    for p in ROOT.glob('*.json'):
        if p.name.endswith('.result.json'):continue
        try:
            record=json.loads(p.read_text())
            if record['created']<cutoff and not record['expired']:
                release(p.stem)
        except (HTTPException,LookupError,ValueError):pass