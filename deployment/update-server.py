"""Safe code-only update on 109; isolated tests, rollback, and temp cleanup.

Usage on server: python3 update-server.py /tmp/listener-RELEASE.tar.gz RELEASE
The package must contain release-manifest.json (SHA256 of every program file).
No data, local .env, symlinks, or Git content are accepted.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

PROGRAM = Path('/data/dev/Listener')
DATA = Path('/data/app-data/listener')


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


def container():
    return json.loads(subprocess.check_output(['docker', 'inspect', 'listener']))[0]


def health():
    for _ in range(60):
        try:
            current = container()
            if current['State'].get('Health', {}).get('Status') == 'healthy':
                with urllib.request.urlopen('http://127.0.0.1:19080/', timeout=5) as response:
                    if response.status == 200:
                        return
        except Exception:
            pass
        time.sleep(1)
    raise RuntimeError('Listener health check failed')


def main():
    archive = Path(sys.argv[1]).resolve()
    release = sys.argv[2]
    assert release and all(c.isalnum() or c in '-_' for c in release)
    assert archive.parent == Path('/tmp') and archive.is_file()
    backup = Path('/data/backups') / ('listener-before-' + release)
    assert not backup.exists(), 'Never overwrite an existing backup'
    current = container()
    mounts = {m['Destination']: m['Source'] for m in current['Mounts']}
    assert mounts.get('/app/data') == str(DATA)
    assert current['State']['Running']
    # Do not interrupt active transcription work during a program update.
    try:
        with urllib.request.urlopen('http://127.0.0.1:19080/api/jobs', timeout=5) as response:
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
        base = 'listener-runtime-before:' + release
        image = 'listener-release:' + release
        run('docker', 'tag', current['Image'], base)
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
print('ISOLATED_IMAGE_ALL_TESTS_HTTP_OK')
from core.audio import _tempo_renderer
assert _tempo_renderer()[1]=='rubberband', '109 requires Rubber Band high-quality tempo renderer'
print('SERVER_RUBBERBAND_RENDERER_VERIFIED')
'''
        run('docker', 'run', '--rm', '--network', 'none', '--tmpfs', '/app/data', image, 'python', '-c', validation)
        # Image build/tests can take minutes. Recheck immediately before cutover
        # in case a user submitted work after the initial idle check.
        with urllib.request.urlopen('http://127.0.0.1:19080/api/jobs', timeout=5) as response:
            assert not json.load(response).get('active', []), '部署准备期间新增了分句任务，停止切换以避免中断'
        assert container()['Id'] == current['Id'], 'Container changed during deployment preparation'
        backup.mkdir(mode=0o700)
        (backup / 'container-inspect.json').write_text(json.dumps(current, indent=2))
        (backup / 'release-manifest.json').write_text(json.dumps(manifest, indent=2))
        (backup / 'previous-image.txt').write_text(current['Config']['Image'])
        run('docker', 'stop', '--timeout', '30', 'listener')
        changed = False
        compose = ['docker', 'compose', '-p', 'listener', '--env-file', str(PROGRAM / '.env'), '-f', str(PROGRAM / 'docker-compose.yml')]
        try:
            baseline = file_hashes(DATA)
            with tarfile.open(backup / 'data.tar.gz', 'w:gz') as package:
                package.add(DATA, arcname='data')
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
            assert file_hashes(DATA) == baseline, 'Existing user data changed'
            for name, digest in manifest.items():
                if name != 'docker-compose.yml':
                    assert hashlib.sha256((PROGRAM / name).read_bytes()).hexdigest() == digest
            after = {c['Name']: c['Id'] for c in json.loads(subprocess.check_output(
                ['docker', 'inspect'] + subprocess.check_output(['docker', 'ps', '-q']).decode().split())) if c['Name'] != '/listener'}
            assert after == before_other, 'Other containers changed'
            summary = {'image': image, 'backup': str(backup), 'data_files_unchanged': len(baseline),
                       'other_containers_unchanged': True, 'healthy': True}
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
    archive.unlink()
    # Only delete the uploaded /tmp runner, never the maintained project script.
    runner = Path(__file__).resolve()
    if runner.parent == Path('/tmp') and runner.name.startswith('listener-update-'):
        runner.unlink()
    print('DEPLOYMENT_OK_TEMP_FILES_CLEANED', flush=True)


if __name__ == '__main__':
    main()