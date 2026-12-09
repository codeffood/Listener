"""R720 code-only update; preserves data, model mounts and independent config.

Run only on R720: python3 update-r720.py /tmp/listener-RELEASE.tar.gz RELEASE
No uploads of data, secrets, Git or local .env. Backs up important data, not media.
"""
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from datetime import datetime

ROOT = Path('/srv/listener')
PROGRAM = ROOT / 'program'
DATA = ROOT / 'data'
CONTAINER = 'listener-r720'
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def run(*args):
    subprocess.run(args, check=True)


def inspect():
    return json.loads(subprocess.check_output(['docker', 'inspect', CONTAINER]))[0]


def hashes(root):
    result={}
    for p in root.rglob('*'):
        if not p.is_file():continue
        digest=hashlib.sha256()
        with p.open('rb') as f:
            for data in iter(lambda:f.read(1024*1024),b''):digest.update(data)
        result[p.relative_to(root).as_posix()]=digest.hexdigest()
    return result


def idle():
    with OPENER.open('http://127.0.0.1:19080/api/jobs', timeout=10) as response:
        assert not json.load(response).get('active'), 'Tasks still active; no cutover'
    for p in (DATA / 'ai-reviews').glob('*.json'):
        if not p.name.startswith('history-'):
            assert json.loads(p.read_text()).get('status') != 'processing', 'AI request still active'
    for p in (DATA/'translation-requests').glob('*.json'):
        assert json.loads(p.read_text()).get('status')!='processing', 'Translation still active'


def healthy():
    for _ in range(90):
        try:
            if inspect()['State'].get('Health', {}).get('Status') == 'healthy':
                with OPENER.open('http://127.0.0.1:19080/', timeout=5) as response:
                    if response.status == 200:
                        return
        except Exception:
            pass
        time.sleep(1)
    raise RuntimeError('R720 health check failed')


def main():
    archive = Path(sys.argv[1]).resolve(); release = sys.argv[2]
    assert re.fullmatch(r'\d{8}-[1-9]\d*', release)
    datetime.strptime(release.split('-')[0],'%Y%m%d')
    assert archive.parent == Path('/tmp') and archive.is_file()
    backup = Path('/srv/backups') / ('listener-before-' + release)
    assert not backup.exists()
    current = inspect(); mounts = {m['Destination']:m['Source'] for m in current['Mounts']}
    assert mounts.get('/app/data') == str(DATA)
    assert mounts.get('/root/.cache/huggingface') == str(ROOT/'cache/huggingface')
    assert current['State']['Running']; idle()
    all_ids = subprocess.check_output(['docker','ps','-aq']).decode().split()
    others = {c['Name']:c['Id'] for c in json.loads(subprocess.check_output(['docker','inspect',*all_ids]))
              if c['Name'] != '/'+CONTAINER}
    image = 'listener:' + release
    assert subprocess.run(['docker','image','inspect',image],stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode != 0
    with tempfile.TemporaryDirectory(prefix='listener-r720-release-',dir='/tmp') as temporary:
        stage = Path(temporary)
        with tarfile.open(archive) as package:
            for member in package.getmembers():
                path = Path(member.name)
                assert member.isfile() and not path.is_absolute() and '..' not in path.parts
                assert not set(path.parts) & {'data','.git','.env','__pycache__','models'}
            package.extractall(stage)
        manifest = json.loads((stage/'release-manifest.json').read_text())
        assert all(hashlib.sha256((stage/n).read_bytes()).hexdigest()==h for n,h in manifest.items())
        assert json.loads(subprocess.check_output(['docker','image','inspect',current['Config']['Image']]))[0]['Id']==current['Image'], 'Base tag differs from running image'
        run('docker','build','--pull=false','--build-arg','BASE_IMAGE='+current['Config']['Image'],
            '-f',str(stage/'deployment/Dockerfile.update'),'-t',image,str(stage))
        # Use same isolated test adapter as 109, never alter installed packages.
        validation = '''import inspect,httpx,unittest
if 'app' not in inspect.signature(httpx.Client.__init__).parameters:
 original=httpx.Client.__init__
 def compatible(self,*args,app=None,**kwargs):original(self,*args,**kwargs)
 httpx.Client.__init__=compatible
result=unittest.TextTestRunner().run(unittest.defaultTestLoader.discover('/app/tests',pattern='test_*.py'))
assert result.wasSuccessful()
from main import app
from fastapi.testclient import TestClient
c=TestClient(app)
assert c.get('/').status_code==200
assert c.get('/api/execution/config').json()['default_mode']=='local'
assert not c.get('/api/compute/info').json()['receive_enabled']
assert '/api/jobs/bulk' in c.get('/openapi.json').json()['paths']
from core.audio import _tempo_renderer
assert _tempo_renderer()[1]=='rubberband'
print('R720_ISOLATED_IMAGE_TESTS_HTTP_RUBBERBAND_OK')
'''
        run('docker','run','--rm','--network','none','--tmpfs','/app/data',image,'python','-c',validation)
        idle(); assert inspect()['Id'] == current['Id']
        backup.mkdir(parents=True,mode=0o700)
        (backup/'container-inspect.json').write_text(json.dumps(current,indent=2))
        (backup/'manifest.json').write_text(json.dumps(manifest,indent=2))
        for name in ['compose.yaml','.env']:
            if (ROOT/name).exists():shutil.copy2(ROOT/name,backup/name)
        with tarfile.open(backup/'program.tar.gz','w:gz') as package:
            package.add(PROGRAM,arcname='program',filter=lambda m:None if '.git' in Path(m.name).parts or 'data' in Path(m.name).parts else m)
        run('docker','stop','--timeout','30',CONTAINER)
        old_env = (ROOT/'.env').exists()
        baseline = hashes(DATA)
        changed = False
        try:
            from importlib.util import spec_from_file_location,module_from_spec
            spec=spec_from_file_location('release_deploy',stage/'deployment/update-server.py');tools=module_from_spec(spec);spec.loader.exec_module(tools)
            tasks_before=tools.task_snapshot(DATA/'transcription-jobs.sqlite3')
            with tarfile.open(backup/'important-data.tar.gz','w:gz') as package:
                package.add(DATA,arcname='data',filter=lambda m:None if Path(m.name).parts[:4]==('data','cache','nas','audio') else m)
            with tarfile.open(backup/'important-data.tar.gz') as package:
                stored={m.name.removeprefix('data/'):hashlib.sha256(package.extractfile(m).read()).hexdigest()
                        for m in package.getmembers() if m.isfile()}
            excluded={n for n in baseline if Path(n).parts[:3]==('cache','nas','audio')}
            assert stored=={n:h for n,h in baseline.items() if n not in excluded}
            (backup/'data-sha256.json').write_text(json.dumps(baseline,indent=2))
            changed=True
            for name in manifest:
                target=PROGRAM/name;target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(stage/name,target)
            shutil.copy2(stage/'deployment/docker-compose.r720.yml',ROOT/'compose.yaml')
            (ROOT/'.env').write_text('LISTENER_IMAGE='+image+'\n')
            (ROOT/'.env').chmod(0o600)
            # Node configuration is independent of library/NAS settings.
            execution=DATA/'execution-config.json'
            if not execution.exists():
                execution.write_text(json.dumps({'node_name':'R720','receive_enabled':True,
                    'remote_name':'109','remote_host':'','remote_port':19080,'remote_scheme':'http','default_mode':'local',
                    'workers':2,'cpu_threads':8,'max_pending':128,'max_media_mb':1024,'retention_hours':24},indent=2))
                execution.chmod(0o600)
            compose=['docker','compose','--env-file',str(ROOT/'.env'),'-f',str(ROOT/'compose.yaml')]
            run(*compose,'config','--quiet');run(*compose,'up','-d','--no-build','--pull','never','listener');healthy()
            after=hashes(DATA);tasks_after=tools.task_snapshot(DATA/'transcription-jobs.sqlite3')
            if tasks_before:
                assert set(tasks_after['columns'])-set(tasks_before['columns']) <= {'state','next_attempt'}
                indices=[tasks_after['columns'].index(n) for n in tasks_before['columns']]
                assert [tuple(row[i] for i in indices) for row in tasks_after['rows']]==tasks_before['rows']
            differences={n for n,h in baseline.items() if after.get(n)!=h}
            assert differences <= {'transcription-jobs.sqlite3'}
            assert set(after)-set(baseline) <= {'execution-config.json','execution-node.json'}
            assert all(hashlib.sha256((PROGRAM/n).read_bytes()).hexdigest()==h for n,h in manifest.items())
            all_ids=subprocess.check_output(['docker','ps','-aq']).decode().split()
            after_others={c['Name']:c['Id'] for c in json.loads(subprocess.check_output(['docker','inspect',*all_ids])) if c['Name']!='/'+CONTAINER}
            assert after_others==others
            summary={'image':image,'container':CONTAINER,'healthy':True,'data_files_preserved':len(baseline),
                'original_task_records_preserved':True,'other_containers_unchanged':True,
                'new_node_config':execution.name,'backup':str(backup),'previous_image':current['Config']['Image']}
            (backup/'success.json').write_text(json.dumps(summary,indent=2));print(json.dumps(summary,indent=2),flush=True)
        except Exception:
            if changed:
                with tarfile.open(backup/'program.tar.gz') as package:package.extractall(ROOT)
                shutil.copy2(backup/'compose.yaml',ROOT/'compose.yaml')
                if old_env:shutil.copy2(backup/'.env',ROOT/'.env')
                else:(ROOT/'.env').unlink(missing_ok=True)
                rollback=['docker','compose','-f',str(ROOT/'compose.yaml')]
                if old_env:rollback += ['--env-file',str(ROOT/'.env')]
                run(*rollback,'up','-d','--no-build','--pull','never','listener')
            else:run('docker','start',CONTAINER)
            healthy();print('R720_OLD_VERSION_RESTORED',flush=True);raise
        finally:
            for file in backup.iterdir():file.chmod(0o600)
        # Keep only current + immediately previous Listener images, protecting
        # all running/stopped container references. Never prune other apps.
        try:
            removed=tools.cleanup_listener_images({current['Image'],inspect()['Image']})
            cleanup={'removed_tags':removed,'kept_current':image,'kept_previous':current['Config']['Image']}
            (backup/'image-cleanup.json').write_text(json.dumps(cleanup,indent=2))
            (backup/'image-cleanup.json').chmod(0o600)
        except Exception as exc:
            print('IMAGE_CLEANUP_WARNING',str(exc),flush=True)
    archive.unlink()
    runner=Path(__file__).resolve()
    if runner.parent==Path('/tmp') and runner.name.startswith('listener-r720-update-'):runner.unlink()
    print('R720_DEPLOYMENT_OK_TEMP_CLEANED',flush=True)


if __name__=='__main__':main()