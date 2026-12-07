"""Restart-safe remote dispatch. Persist IDs BEFORE network submission."""
import hashlib
import http.client
import json
from pathlib import Path
import urllib.error
import urllib.request
import uuid

from core.execution import load_config, remote_url, protocol_info, node_id, nas_fingerprint
from core.jobs import JobDeferred


class Unavailable(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(base, path, payload=None, timeout=10, raw=None, content_type=None):
    data = raw if raw is not None else json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(base+path, data=data,
        headers={'Content-Type': content_type or 'application/json'} if data is not None else {},
        method='POST' if data is not None else 'GET')
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(req, timeout=timeout) as response:
            body = response.read(16*1024*1024+1)
        if len(body) > 16*1024*1024:
            raise ValueError('远端响应超过容量限制')
        result=json.loads(body)
        if not isinstance(result,dict):raise ValueError('远端响应必须是对象')
        return result
    except urllib.error.HTTPError as exc:
        raise ValueError(f'远端接口返回 HTTP {exc.code}，请检查接收开关、文件和版本') from None
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError,http.client.HTTPException):
        raise Unavailable('远端无法连接或响应不完整') from None


def capabilities(base, require_receive=True):
    result = request(base, '/api/compute/info')
    expected = protocol_info()
    if any(result.get(k) != v for k, v in expected.items()):
        raise ValueError('远端接口或分句算法版本不同，请先同步两台代码')
    if require_receive and not result.get('receive_enabled'):
        raise ValueError('远端未开启接收计算任务')
    if result.get('node_id') == node_id():
        raise ValueError('远端配置指向本节点，拒绝循环调用')
    return result


def validated_result(result):
    import math
    from numbers import Real
    if not isinstance(result, list) or not result or len(result) > 10000:
        raise ValueError('远端分句结果无效')
    previous = -1
    for i, seg in enumerate(result):
        if not isinstance(seg, dict) or not isinstance(seg.get('text'), str) or not seg['text'].strip():
            raise ValueError('远端分句文本无效')
        start, end = seg.get('start'), seg.get('end')
        if any(isinstance(v,bool) or not isinstance(v,Real) or not math.isfinite(v) for v in (start, end)) or start < previous or start < 0 or end <= start:
            raise ValueError('远端分句时间无效')
        if seg.get('id') != i:
            raise ValueError('远端分句编号无效')
        previous = start
        words = seg.get('words', [])
        if not isinstance(words, list):raise ValueError('远端词级结果无效')
        for word in words:
            if not isinstance(word,dict) or not isinstance(word.get('word'),str):raise ValueError('远端词级文本无效')
            a,b=word.get('start'),word.get('end')
            if any(isinstance(v,bool) or not isinstance(v,Real) or not math.isfinite(v) for v in (a,b)) or a<0 or b<a:
                raise ValueError('远端词级时间无效')
    return result


def source_descriptor(item, local_path=None, use_srt=False):
    if item['type'] == 'nas':
        from api.webdav import _get_nas
        from core.webdav import get_client
        nas = _get_nas(item['nas_idx'])
        info = get_client(nas['url'], nas['username'], nas['password']).info(item['path'])
        return {'type': 'nas', 'nas_idx': item['nas_idx'], 'path': item['path'],
                'nas_fingerprint': nas_fingerprint(nas),
                'version': {k: str(info.get(k, '')) for k in ('size', 'modified', 'etag')}}
    digest = hashlib.sha256()
    with Path(local_path).open('rb') as file:
        for data in iter(lambda: file.read(1024*1024), b''):
            digest.update(data)
    result={'type': 'upload', 'name': Path(local_path).name, 'sha256': digest.hexdigest(),
            'size': Path(local_path).stat().st_size}
    srt=Path(local_path).with_suffix('.srt')
    if use_srt and srt.is_file():result['srt_sha256']=hashlib.sha256(srt.read_bytes()).hexdigest()
    return result


def remote_transcribe(item, options, progress, local_path=None):
    execution = options.get('execution', {})
    mode = execution.get('mode', 'local')
    state = progress.state
    if mode == 'local' or state.get('actual') == 'local':
        progress.update(actual='local', node_name=load_config()['node_name'])
        return None
    base = execution['url']
    if not state.get('request_id'):
        progress('检查远端连接')
        try:
            info = capabilities(base)
        except Unavailable:
            if mode == 'auto':
                progress.update(actual='local', node_name=load_config()['node_name'])
                progress('远端提交前不可连接，自动使用本机')
                return None
            raise ValueError('远端不可连接；尚未派发，可手动改用本机') from None
        if options['whisper_model'] not in info.get('models', []):
            raise ValueError('远端不支持本次选择的Whisper模型')
        source = source_descriptor(item, local_path, options.get('use_srt',False))
        if source['type'] == 'nas' and info.get('nas_sources', {}).get(str(source['nas_idx'])) != source['nas_fingerprint']:
            raise ValueError('两台NAS配置或顺序不一致，任务未派发')
        progress.update(request_id=uuid.uuid4().hex, actual='remote', node_name=execution['name'],
                        remote_node=info['node_id'], remote_base=base, source=source)
    base = state['remote_base']
    identifier = state['request_id']
    try:
        info = capabilities(base, require_receive=False)
        if info['node_id'] != state['remote_node']:
            raise ValueError('远端节点身份变化，不向新节点重复提交任务')
        if not state.get('remote_id'):
            metadata = {'request_id': identifier, 'caller_node': node_id(), 'source': state['source'],
                        'options': {k:v for k,v in options.items() if k != 'execution'}, **protocol_info()}
            if item['type'] == 'local':
                boundary = 'listener-'+identifier
                # Local upload is the exceptional source. NAS jobs never pass media.
                if Path(local_path).stat().st_size > load_config()['max_media_mb']*1024**2:
                    raise ValueError('本地上传文件超过配置大小限制')
                content = Path(local_path).read_bytes()
                if hashlib.sha256(content).hexdigest() != state['source']['sha256']:
                    raise ValueError('本地文件在派发后发生变化，拒绝重复上传')
                chunks = [f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\n\r\n'.encode(),
                          json.dumps(metadata).encode(),
                          f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="source{Path(local_path).suffix}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode(),
                          content]
                srt=Path(local_path).with_suffix('.srt')
                if state['source'].get('srt_sha256') and not srt.is_file():
                    raise ValueError('本地SRT在派发后被移除，拒绝重复提交')
                if options['use_srt'] and srt.is_file():
                    if srt.stat().st_size>4*1024**2:raise ValueError('SRT字幕超过4MB限制')
                    subtitle=srt.read_bytes()
                    if len(subtitle)>4*1024**2:raise ValueError('SRT字幕超过4MB限制')
                    if hashlib.sha256(subtitle).hexdigest()!=state['source'].get('srt_sha256'):
                        raise ValueError('本地SRT在派发后发生变化')
                    chunks += [f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="subtitle"; filename="source.srt"\r\nContent-Type: text/plain\r\n\r\n'.encode(),subtitle]
                chunks.append(f'\r\n--{boundary}--\r\n'.encode())
                response = request(base, '/api/compute/upload', raw=b''.join(chunks), timeout=120,
                                   content_type='multipart/form-data; boundary='+boundary)
            else:
                response = request(base, '/api/compute/tasks', metadata)
            if response.get('request_id') != identifier:
                raise ValueError('远端返回了错误任务编号')
            progress.update(remote_id=identifier)
        report = request(base, '/api/compute/tasks/'+identifier)
        if report.get('request_id') != identifier:
            raise ValueError('远端任务身份不一致')
        if report['status'] in ('queued', 'processing'):
            raise JobDeferred('远端'+report.get('stage', '处理中')
                              +(f"（等待第{report['position']}位）" if report.get('position') else '')+'，等待取回结果')
        if report['status'] != 'done':
            raise ValueError('远端任务'+report['status']+'：'+report.get('message', ''))
        result = request(base, '/api/compute/tasks/'+identifier+'/result')
        if result.get('request_id') != identifier or result.get('source') != state['source'] or result.get('options') != {k:v for k,v in options.items() if k != 'execution'}:
            raise ValueError('远端结果与本次文件/参数不一致')
        return validated_result(result['segments'])
    except Unavailable:
        raise JobDeferred('远端连接中断/执行状态未知；等待恢复，不在本机重复执行') from None


def finish_remote(progress):
    state = progress.state
    if state.get('remote_id'):
        try:
            request(state['remote_base'], '/api/compute/tasks/'+state['remote_id']+'/release', {})
        except (Unavailable, ValueError):
            progress('结果已保存，远端临时文件将按保留期清理')


def execution_snapshot(mode=None):
    config = load_config()
    mode = mode or config['default_mode']
    if mode not in ('local', 'remote', 'auto'):
        raise ValueError('执行方式无效')
    return {'mode': mode, 'url': remote_url(config) if mode != 'local' else '',
            'name': config['remote_name'] if mode != 'local' else config['node_name']}