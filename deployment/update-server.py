"""Safe code-only update on 109; isolated tests, rollback, and temp cleanup.

Usage on server: python3 update-server.py /tmp/listener-RELEASE.tar.gz RELEASE
The package must contain release-manifest.json (SHA256 of every program file).
No data, local .env, symlinks, or Git content are accepted.
"""
import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

PROGRAM = Path('/data/dev/Listener')
DATA = Path('/data/app-data/listener')
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def reopen(url, timeout=5):
    return OPENER.open(url, timeout=timeout)


def run(*args):
    subprocess.run(args, check=True)


def file_hashes(root):
    result = {}
    for path in root.rglob('*'):
        if path.is_file():
            digest = hashlib.sha256()
            with path.open('rb') as file:
                for chunk in iter(lambda: file.read(1024 * 1024), b''):
                    digest.update(chunk)
            result[path.relative_to(root).as_posix()] = digest.hexdigest()
    return result


def task_snapshot(path):
    """Logical task contents permit ONLY the known additive schema migration."""
    import sqlite3
    if not path.is_file():return None
    connection=sqlite3.connect(f'file:{path}?mode=ro',uri=True)
    try:
        columns=[row[1] for row in connection.execute('PRAGMA table_info(jobs)')]
        rows=connection.execute('SELECT '+','.join('"'+name+'"' for name in columns)+' FROM jobs ORDER BY sequence').fetchall()
        return {'columns':columns,'rows':rows}
    finally:connection.close()


def container():
    return json.loads(subprocess.check_output(['docker', 'inspect', 'listener']))[0]


def cleanup_listener_images(keep_ids):
    """Keep current + previous image and anything referenced by any container.

    No global prune, force deletion, build-cache prune or unrelated repositories.
    """
    ids = subprocess.check_output(['docker', 'ps', '-aq']).decode().split()
    referenced = {c['Image'] for c in json.loads(subprocess.check_output(['docker', 'inspect'] + ids))} if ids else set()
    image_ids = sorted(set(subprocess.check_output(['docker', 'image', 'ls', '-aq', '--no-trunc']).decode().split()))
    images = json.loads(subprocess.check_output(['docker', 'image', 'inspect'] + image_ids)) if image_ids else []
    removed = []
    for image in images:
        if image['Id'] in keep_ids or image['Id'] in referenced:
            continue
        for tag in image.get('RepoTags') or []:
            if tag.split(':', 1)[0] not in {'listener', 'listener-release', 'listener-runtime-before', 'listener-listener'}:
                continue
            # Recheck before removal, including stopped containers.
            if subprocess.check_output(['docker', 'ps', '-aq', '--filter', 'ancestor=' + tag]).strip():
                continue
            run('docker', 'image', 'rm', tag)
            removed.append(tag)
    return removed


def health():
    for _ in range(60):
        try:
            current = container()
            if current['State'].get('Health', {}).get('Status') == 'healthy':
                with reopen('http://127.0.0.1:19080/', timeout=5) as response:
                    if response.status == 200:
                        return
        except Exception:
            pass
        time.sleep(1)
    raise RuntimeError('Listener health check failed')


def ensure_ai_idle():
    # Check persistent request state without calling any paid endpoint.
    for path in (DATA / 'ai-reviews').glob('*.json'):
        if path.name.startswith('history-'):
            continue
        record = json.loads(path.read_text(encoding='utf-8'))
        assert record.get('status') != 'processing', 'AI 校验仍在处理，请等待完成后再部署'
    for path in (DATA/'translation-requests').glob('*.json'):
        assert json.loads(path.read_text(encoding='utf-8')).get('status')!='processing', '中文翻译仍在处理，请等待完成后再部署'


def main():
    archive = Path(sys.argv[1]).resolve()
    release = sys.argv[2]
    assert re.fullmatch(r'\d{8}-[1-9]\d*', release), 'Release must be YYYYMMDD-N (no feature names)'
    datetime.strptime(release.split('-')[0], '%Y%m%d')
    assert archive.parent == Path('/tmp') and archive.is_file()
    backup = Path('/data/backups') / ('listener-before-' + release)
    assert not backup.exists(), 'Never overwrite an existing backup'
    current = container()
    mounts = {m['Destination']: m['Source'] for m in current['Mounts']}
    assert mounts.get('/app/data') == str(DATA)
    assert current['State']['Running']
    ensure_ai_idle()
    # Do not interrupt active transcription work during a program update.
    try:
        with reopen('http://127.0.0.1:19080/api/jobs', timeout=5) as response:
            active = json.load(response).get('active', [])
            assert not active, '分句队列仍有任务，请等待完成或取消等待任务后再部署'
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    before_other = {c['Name']: c['Id'] for c in json.loads(subprocess.check_output(
        ['docker', 'inspect'] + subprocess.check_output(['docker', 'ps', '-q']).decode().split())) if c['Name'] != '/listener'}
    with tempfile.TemporaryDirectory(prefix='listener-release-', dir='/tmp') as temporary:
        stage = Path(temporary)
        with tarfile.open(archive) as package:
            for member in package.getmembers():
                path = Path(member.name)
                assert not path.is_absolute() and '..' not in path.parts
                assert not set(path.parts) & {'data', '.git', '.env', '__pycache__'}
                assert member.isfile() or member.isdir(), 'No symlinks in release'
            package.extractall(stage)
        manifest = json.loads((stage / 'release-manifest.json').read_text())
        for name, digest in manifest.items():
            assert hashlib.sha256((stage / name).read_bytes()).hexdigest() == digest, name
        base = current['Config']['Image']
        assert json.loads(subprocess.check_output(['docker', 'image', 'inspect', base]))[0]['Id'] == current['Image'], 'Base tag no longer matches running image'
        image = 'listener:' + release
        assert subprocess.run(['docker', 'image', 'inspect', image], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode != 0, 'Release tag already exists; do not overwrite'
        run('docker', 'build', '--pull=false', '--build-arg', 'BASE_IMAGE=' + base,
            '-f', str(stage / 'deployment/Dockerfile.update'), '-t', image, str(stage))
        # Test-only adapter for the existing Starlette 0.37 / httpx 0.28 pair.
        # It never changes installed packages or production code.
        validation = '''import inspect,unittest,httpx
if 'app' not in inspect.signature(httpx.Client.__init__).parameters:
 original=httpx.Client.__init__
 def compatible(self,*args,app=None,**kwargs): original(self,*args,**kwargs)
 httpx.Client.__init__=compatible
result=unittest.TextTestRunner(verbosity=1).run(unittest.defaultTestLoader.discover('/app/tests',pattern='test_*.py'))
assert result.wasSuccessful()
from main import app
from fastapi.testclient import TestClient
c=TestClient(app)
assert c.get('/').status_code==200
assert c.get('/api/library/folders').status_code==200
assert c.get('/static/library-ui.js').status_code==200
assert c.get('/api/listening/plan').status_code==200
assert c.get('/static/intensive.js').status_code==200
assert c.get('/api/jobs').status_code==200
assert c.get('/static/jobs-ui.js').status_code==200
assert c.get('/static/execution-ui.js').status_code==200
assert c.get('/api/execution/config').json()['default_mode']=='local'
assert c.get('/api/execution/config').json()['parallel_enabled'] is False
assert c.get('/static/translation-ui.js').status_code==200
assert '/api/ai/translations' in c.get('/openapi.json').json()['paths']
assert '显示中文提示' in c.get('/').text
assert 'AI中文翻译' in c.get('/').text
assert not c.get('/api/compute/info').json()['receive_enabled']
assert '/api/compute/tasks' in c.get('/openapi.json').json()['paths']
assert '/api/jobs/bulk' in c.get('/openapi.json').json()['paths']
assert c.get('/static/text-editor.js').status_code==200
assert '/api/segments/text' in c.get('/openapi.json').json()['paths']
assert '全选当前文件夹' in c.get('/').text
assert 'openTextEditor(idx)' in c.get('/').text
assert c.get('/api/ai/config').status_code==200
config=c.get('/api/ai/config').json()
assert config['model']=='deepseek-flash'
assert config['thinking']=='enabled' and config['reasoning_effort']=='low'
assert config['max_tokens']==32768 and config['timeout']==300
assert 'DeepSeek 最大输出预算' in c.get('/').text
assert 'AI 调用诊断' in c.get('/').text
assert c.get('/api/ai/config').headers['cache-control']=='no-store'
assert not c.get('/api/ai/config').json()['has_api_key']
assert c.get('/static/ai-review.js').status_code==200
assert '/api/ai/reviews' in c.get('/openapi.json').json()['paths']
assert '/api/ai/preview/edit' in c.get('/openapi.json').json()['paths']
assert '/api/ai/preview/segment' in c.get('/openapi.json').json()['paths']
assert 'AI 保存状态' in c.get('/').text
assert '定位原段号' in c.get('/').text
assert not __import__('pathlib').Path('/app/data/ai-secrets.json').exists()
print('ISOLATED_IMAGE_ALL_TESTS_HTTP_OK')
from core.audio import _tempo_renderer
assert _tempo_renderer()[1]=='rubberband', '109 requires Rubber Band high-quality tempo renderer'
print('SERVER_RUBBERBAND_RENDERER_VERIFIED')
'''
        run('docker', 'run', '--rm', '--network', 'none', '--tmpfs', '/app/data', image, 'python', '-c', validation)
        # Image build/tests can take minutes. Recheck immediately before cutover
        # in case a user submitted work after the initial idle check.
        with reopen('http://127.0.0.1:19080/api/jobs', timeout=5) as response:
            assert not json.load(response).get('active', []), '部署准备期间新增了分句任务，停止切换以避免中断'
        assert container()['Id'] == current['Id'], 'Container changed during deployment preparation'
        ensure_ai_idle()
        backup.mkdir(mode=0o700)
        (backup / 'container-inspect.json').write_text(json.dumps(current, indent=2))
        (backup / 'release-manifest.json').write_text(json.dumps(manifest, indent=2))
        (backup / 'previous-image.txt').write_text(current['Config']['Image'])
        run('docker', 'stop', '--timeout', '30', 'listener')
        changed = False
        compose = ['docker', 'compose', '-p', 'listener', '--env-file', str(PROGRAM / '.env'), '-f', str(PROGRAM / 'docker-compose.yml')]
        try:
            baseline = file_hashes(DATA)
            tasks_before=task_snapshot(DATA/'transcription-jobs.sqlite3')
            excluded = [name for name in baseline if Path(name).parts[:3] == ('cache', 'nas', 'audio')]
            (backup / 'backup-policy.json').write_text(json.dumps({'excluded_rebuildable_media': excluded,
                'reason': 'NAS audio/video cache remains in place and is not backed up repeatedly'}, indent=2))
            with tarfile.open(backup / 'data.tar.gz', 'w:gz') as package:
                def important(member):
                    return None if Path(member.name).parts[:4] == ('data', 'cache', 'nas', 'audio') else member
                package.add(DATA, arcname='data', filter=important)
            with tarfile.open(backup / 'data.tar.gz') as package:
                saved = {m.name.removeprefix('data/'): hashlib.sha256(package.extractfile(m).read()).hexdigest()
                    for m in package.getmembers() if m.isfile()}
            assert saved == {name: digest for name, digest in baseline.items() if name not in excluded}, 'Important backup verification failed'
            with tarfile.open(backup / 'program.tar.gz', 'w:gz') as package:
                for path in PROGRAM.iterdir():
                    if path.name not in ('data', '.git'):
                        package.add(path, arcname=path.name)
            (backup / 'data-sha256.json').write_text(json.dumps(baseline, indent=2))
            for path in backup.iterdir():
                path.chmod(0o600)
            changed = True
            for name in manifest:
                if name == 'docker-compose.yml':
                    continue
                target = PROGRAM / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(stage / name, target)
            shutil.copy2(stage / 'deployment/docker-compose.server.yml', PROGRAM / 'docker-compose.yml')
            (PROGRAM / '.env').write_text('LISTENER_IMAGE=' + image + '\n')
            (PROGRAM / '.env').chmod(0o600)
            run(*compose, 'config', '--quiet')
            run(*compose, 'up', '-d', '--no-build', '--pull', 'never', 'listener')
            health()
            after_data=file_hashes(DATA)
            tasks_after=task_snapshot(DATA/'transcription-jobs.sqlite3')
            if tasks_before is not None:
                assert set(tasks_after['columns'])-set(tasks_before['columns']) <= {'state','next_attempt'}
                indices=[tasks_after['columns'].index(name) for name in tasks_before['columns']]
                assert [tuple(row[i] for i in indices) for row in tasks_after['rows']]==tasks_before['rows'], 'Original tasks changed'
            changed_data=[n for n,h in baseline.items() if after_data.get(n)!=h]
            assert set(changed_data) <= ({'transcription-jobs.sqlite3'} if tasks_before else set()), 'Existing user data changed'
            assert set(after_data)-set(baseline) <= {'execution-node.json'}, 'Unexpected startup files created'
            for name, digest in manifest.items():
                if name != 'docker-compose.yml':
                    assert hashlib.sha256((PROGRAM / name).read_bytes()).hexdigest() == digest
            after = {c['Name']: c['Id'] for c in json.loads(subprocess.check_output(
                ['docker', 'inspect'] + subprocess.check_output(['docker', 'ps', '-q']).decode().split())) if c['Name'] != '/listener'}
            assert after == before_other, 'Other containers changed'
            summary = {'image': image, 'backup': str(backup), 'data_files_unchanged': len(baseline),
                       'other_containers_unchanged': True, 'healthy': True,
                       'important_data_backed_up': len(saved), 'rebuildable_media_not_duplicated': len(excluded),
                       'previous_image_retained': current['Config']['Image']}
            (backup / 'deployment-success.json').write_text(json.dumps(summary, indent=2))
            print(json.dumps(summary, indent=2), flush=True)
        except Exception:
            if changed:
                with tarfile.open(backup / 'program.tar.gz') as package:
                    package.extractall(PROGRAM)
                run(*compose, 'up', '-d', '--no-build', '--pull', 'never', 'listener')
            else:
                run('docker', 'start', 'listener')
            health()
            print('OLD_VERSION_RESTORED', flush=True)
            raise
        try:
            removed = cleanup_listener_images({current['Image'], container()['Image']})
            (backup / 'image-cleanup.json').write_text(json.dumps({'removed_tags': removed,
                'kept_current': image, 'kept_previous': current['Config']['Image']}, indent=2))
            (backup / 'image-cleanup.json').chmod(0o600)
        except Exception as exc:
            # A cleanup failure must not roll back an otherwise healthy release.
            print('IMAGE_CLEANUP_WARNING', str(exc), flush=True)
    archive.unlink()
    # Only delete the uploaded /tmp runner, never the maintained project script.
    runner = Path(__file__).resolve()
    if runner.parent == Path('/tmp') and runner.name.startswith('listener-update-'):
        runner.unlink()
    print('DEPLOYMENT_OK_TEMP_FILES_CLEANED', flush=True)


if __name__ == '__main__':
    main()