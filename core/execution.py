"""Node-local execution policy. Never persist remote/NAS passwords in tasks."""
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import threading
import uuid

from core.storage import write_json

CONFIG_PATH = Path('data/execution-config.json')
NODE_PATH = Path('data/execution-node.json')
MODELS = ('tiny.en', 'base.en', 'small.en', 'medium.en')
DEFAULTS = {'node_name': 'Listener', 'receive_enabled': False, 'remote_name': 'R720',
    'remote_host': '', 'remote_port': 19080, 'remote_scheme': 'http', 'default_mode': 'local',
    'parallel_enabled': False, 'workers': 1, 'cpu_threads': 4, 'max_pending': 128, 'max_media_mb': 1024, 'retention_hours': 24}
LOCK = threading.RLock()


def validate(config):
    result = {k: config.get(k, v) for k, v in DEFAULTS.items()}
    for key in ('node_name', 'remote_name'):
        if not isinstance(result[key], str) or not 1 <= len(result[key].strip()) <= 80:
            raise ValueError('节点名称无效')
        result[key] = result[key].strip()
    host = result['remote_host']
    if not isinstance(host, str) or len(host) > 253:
        raise ValueError('远端地址无效')
    host = host.strip()
    if host:
        try:
            address = ipaddress.ip_address(host.strip('[]'))
        except ValueError:
            if not re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?', host):
                raise ValueError('请填写IP或域名，不包含协议、路径或账号') from None
            if any(not label or len(label) > 63 for label in host.split('.')):
                raise ValueError('远端域名无效')
        else:
            if address.is_unspecified or address.is_multicast:
                raise ValueError('远端地址无效')
            host = str(address)
    result['remote_host'] = host
    if result['remote_scheme'] not in ('http', 'https') or result['default_mode'] not in ('local', 'remote', 'auto'):
        raise ValueError('执行方式或协议无效')
    if type(result['receive_enabled']) is not bool or type(result['parallel_enabled']) is not bool:
        raise ValueError('接收开关无效')
    for key, low, high in [('remote_port', 1, 65535), ('workers', 1, 8), ('cpu_threads', 1, 40),
                          ('max_pending', 1, 1000), ('max_media_mb', 16, 4096), ('retention_hours', 1, 168)]:
        if type(result[key]) is not int or not low <= result[key] <= high:
            raise ValueError('执行资源/容量参数超出范围')
    return result


def load_config():
    with LOCK:
        saved = json.loads(CONFIG_PATH.read_text(encoding='utf-8')) if CONFIG_PATH.exists() else {}
        return validate(saved)


def save_config(config):
    with LOCK:
        result = validate(config)
        write_json(CONFIG_PATH, result)
        return result


def effective_workers(config=None):
    config = config or load_config()
    return config['workers'] if config['parallel_enabled'] else 1


def node_id():
    with LOCK:
        if not NODE_PATH.exists():
            write_json(NODE_PATH, {'id': uuid.uuid4().hex})
        return json.loads(NODE_PATH.read_text())['id']


def remote_url(config):
    host = config['remote_host']
    if not host:
        raise ValueError('请先配置远端IP/域名和端口')
    if ':' in host:
        host = '[' + host + ']'
    return f"{config['remote_scheme']}://{host}:{config['remote_port']}"


def protocol_info():
    from core.segmentation import SEGMENTATION_VERSION
    root = Path(__file__).resolve().parent
    digest = hashlib.sha256(b''.join((root/n).read_bytes().replace(b'\r\n',b'\n')
        for n in ('transcriber.py', 'segmentation.py', 'audio.py'))).hexdigest()
    return {'protocol': 1, 'algorithm': digest, 'segmentation_version': SEGMENTATION_VERSION}


def nas_fingerprint(nas):
    return hashlib.sha256(json.dumps([nas['url'].rstrip('/'), nas['username'], nas.get('root', '/')],
                                    ensure_ascii=False).encode()).hexdigest()


class ResourcePool:
    """One shared local compute budget for library and incoming remote tasks."""
    def __init__(self):
        self.condition = threading.Condition()
        self.active = 0

    def acquire(self):
        with self.condition:
            while self.active >= effective_workers():
                self.condition.wait(.5)
            self.active += 1

    def try_acquire(self):
        with self.condition:
            if self.active >= effective_workers():
                return False
            self.active += 1
            return True

    def release(self):
        with self.condition:
            self.active -= 1
            self.condition.notify_all()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *args):
        self.release()


compute_pool = ResourcePool()