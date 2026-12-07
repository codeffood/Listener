"""DeepSeek settings are independent of normal settings and queue records."""
import json
from pathlib import Path
from urllib.parse import urlsplit

from core.storage import write_json

CONFIG_PATH = Path('data/ai-config.json')
SECRET_PATH = Path('data/ai-secrets.json')
DEFAULT_CONFIG = {'base_url': 'https://api.deepseek.com', 'model': 'deepseek-flash', 'timeout': 300,
                  'thinking': 'enabled', 'reasoning_effort': 'low', 'max_tokens': 32768}


def validate_config(config):
    config = {k: config.get(k, default) for k, default in DEFAULT_CONFIG.items()}
    config['base_url'] = validate_base_url(config['base_url'])
    model = config['model']
    if (not isinstance(model, str) or not 1 <= len(model) <= 100
            or any(not (c.isascii() and (c.isalnum() or c in '_.-')) for c in model)):
        raise ValueError('模型名格式不正确')
    if config['thinking'] not in ('enabled', 'disabled'):
        raise ValueError('思考模式无效')
    if config['reasoning_effort'] not in ('low', 'high', 'max'):
        raise ValueError('思考强度无效')
    for field, low, high in (('timeout', 30, 600), ('max_tokens', 1, 393216)):
        if type(config[field]) is not int or not low <= config[field] <= high:
            raise ValueError('超时或输出预算无效')
    return config


def validate_base_url(value):
    value = value.strip().rstrip('/')
    url = urlsplit(value)
    # Never send a stored key to an arbitrary host or follow a redirect.
    if (url.scheme != 'https' or url.hostname != 'api.deepseek.com'
            or url.netloc != 'api.deepseek.com' or url.path not in ('', '/v1')
            or url.query or url.fragment):
        raise ValueError('本版仅允许官方 HTTPS 地址 https://api.deepseek.com 或其 /v1 地址')
    return value


def load_config():
    saved = json.loads(CONFIG_PATH.read_text(encoding='utf-8')) if CONFIG_PATH.exists() else {}
    # Supply new fields in memory only. Never rewrite an old model/key on read.
    return validate_config({**DEFAULT_CONFIG, **saved})


def load_key():
    if not SECRET_PATH.exists():
        return ''
    return json.loads(SECRET_PATH.read_text(encoding='utf-8')).get('api_key', '')


def public_config():
    config = load_config()
    return {k: config[k] for k in DEFAULT_CONFIG} | {'has_api_key': bool(load_key())}


def save_config(config, key=None, clear=False):
    config = validate_config(config)
    key = key.strip() if key is not None else None
    if key and (len(key) > 500 or any(c.isspace() or ord(c) < 32 for c in key)):
        raise ValueError('API Key 格式不正确')
    if clear and key:
        raise ValueError('不能同时填写与删除 API Key')
    write_json(CONFIG_PATH, config)
    if clear:
        SECRET_PATH.unlink(missing_ok=True)
    elif key:
        write_json(SECRET_PATH, {'api_key': key})
        SECRET_PATH.chmod(0o600)
    return public_config()