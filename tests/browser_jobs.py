"""Real-browser folder queue/report test with an isolated server worker."""
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from unittest.mock import patch

import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
from main import app
from core.jobs import JobQueue


def main():
    with tempfile.TemporaryDirectory(prefix='listener-jobs-test-') as temporary, ExitStack() as stack:
        root = Path(temporary)
        stack.enter_context(patch('core.execution.NODE_PATH', root / 'node.json'))
        uploads, archive = root / 'uploads', root / 'archive'
        uploads.mkdir(); archive.mkdir()
        library = root / 'library.json'
        entries = [
            {'type': 'local', 'name': 'first.wav', 'library_folder': 'BBC'},
            {'type': 'local', 'name': 'second.wav', 'library_folder': 'BBC'},
            {'type': 'local', 'name': 'fail.wav', 'library_folder': 'BBC'},
            {'type': 'local', 'name': 'child.wav', 'library_folder': 'BBC/Sub'},
            {'type': 'local', 'name': 'cached.wav', 'library_folder': 'BBC'},
            {'type': 'local', 'name': 'unfiled.wav'},
        ]
        for entry in entries: (uploads / entry['name']).write_bytes(b'audio')
        cached = b'[{"start":0,"end":1,"text":"Cached."}]'
        (uploads / 'cached.json').write_bytes(cached)
        library.write_text(json.dumps(entries))
        folders = root / 'folders.json'; folders.write_text(json.dumps(['BBC', 'BBC/Sub']))
        release = threading.Event()
        fail_once = [True]
        calls = []

        def runner(item, options, progress):
            calls.append(item['name'])
            progress('测试识别中')
            if item['name'] == 'first.wav': release.wait(10)
            if item['name'] == 'fail.wav' and fail_once[0]:
                fail_once[0] = False
                raise ValueError('Test failure details')
            (uploads / item['name']).with_suffix('.json').write_text('[{"start":0,"end":1,"text":"Complete."}]')
            return 1

        queue = JobQueue(root / 'jobs.sqlite3', runner)
        stack.enter_context(patch('api.jobs.queue', queue))
        stack.enter_context(patch('main.queue', queue))
        for module in ('api.library', 'api.archive'):
            for key, value in {'LIBRARY_PATH': library, 'UPLOAD_DIR': uploads, 'ARCHIVE_DIR': archive}.items():
                stack.enter_context(patch(module + '.' + key, value))
        stack.enter_context(patch('api.library.FOLDERS_PATH', folders))
        stack.enter_context(patch('api.files.UPLOAD_DIR', uploads))
        stack.enter_context(patch('api.files.ARCHIVE_DIR', archive))
        sock = socket.socket(); sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='error'))
        thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True); thread.start()
        try:
            for _ in range(100):
                if server.started: break
                time.sleep(0.05)
            with sync_playwright() as playwright:
                chrome = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
                browser = playwright.chromium.launch(executable_path=str(chrome) if chrome.exists() else None, headless=True)
                try:
                    page = browser.new_page(viewport={'width': 1100, 'height': 900}); errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    url = f'http://127.0.0.1:{port}/'
                    page.goto(url)
                    page.wait_for_function('window.Alpine && Alpine.$data(document.body).libraryItems.length===6')
                    assert page.locator('aside').get_by_role('button').first.inner_text().strip().endswith('6')
                    assert page.locator('#library-scroll [data-file-key]').count() == 1
                    page.locator('[data-folder-path="BBC"] button').last.click()
                    page.get_by_label('包含子文件夹', exact=True).check()
                    page.get_by_role('button', name='⚡ 加入分句队列', exact=True).click()
                    dialog = page.get_by_role('dialog', name='分句任务报表', exact=True)
                    dialog.wait_for(state='visible')
                    page.wait_for_function('Alpine.$data(document.body).jobsReport.active.length===4')
                    assert queue.report()['counts']['queued'] == 3
                    assert queue.report()['counts']['processing'] == 1
                    assert (uploads / 'cached.json').read_bytes() == cached
                    assert dialog.get_by_text('等待第 1 位', exact=True).is_visible()
                    page.get_by_label('关闭分句报表', exact=True).click()
                    page.get_by_role('button', name='⚡ 加入分句队列', exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).jobsNotice.includes('4 个已在队列')")
                    running_row = dialog.locator('tr[data-job-id]').filter(has_text='first.wav')
                    assert running_row.get_by_role('button', name='删除任务 first.wav', exact=True).is_disabled()
                    page.once('dialog', lambda prompt: prompt.accept())
                    dialog.get_by_role('button', name='删除任务 second.wav', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).jobsReport.active.length===3')
                    assert queue.latest({'type': 'local', 'name': 'second.wav'}) is None
                    assert (uploads / 'second.wav').exists()
                    # Close the client, release the server worker, and prove all
                    # later jobs still execute without a browser submitting them.
                    page.close()
                    release.set()
                    for _ in range(150):
                        if queue.report()['counts']['done'] == 2 and queue.report()['counts']['error'] == 1: break
                        time.sleep(0.02)
                    assert calls == ['first.wav', 'fail.wav', 'child.wav']
                    page = browser.new_page(viewport={'width': 390, 'height': 844})
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(url)
                    page.locator('button').filter(has_text='📊 分句任务').click()
                    dialog = page.get_by_role('dialog', name='分句任务报表', exact=True)
                    page.wait_for_function('Alpine.$data(document.body).jobsReport.counts.error===1')
                    dialog.locator('details:visible summary').click()
                    assert dialog.get_by_text('Test failure details', exact=True).is_visible()
                    dialog.get_by_role('button',name='重试',exact=True).click()
                    for _ in range(100):
                        if queue.report()['counts']['done'] == 3: break
                        time.sleep(0.02)
                    dialog.get_by_role('button', name='刷新', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).jobsReport.counts.done===3')
                    page.once('dialog', lambda prompt: prompt.accept())
                    dialog.get_by_role('button', name='删除任务 child.wav', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).jobsReport.counts.done===2')
                    assert (uploads / 'child.json').exists()
                    page.once('dialog', lambda prompt: prompt.accept())
                    dialog.get_by_role('button', name='清除已结束记录', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).jobsReport.total===0')
                    assert (uploads / 'first.json').exists()
                    assert (uploads / 'cached.json').read_bytes() == cached
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    assert not errors, errors
                    print('REAL_BROWSER_FOLDER_BATCH_DUPLICATES_FIFO_CLOSE_PAGE_REPORT_FAILURE_RETRY_HISTORY_TOTAL_COUNT_OK')
                finally:
                    browser.close()
        finally:
            release.set()
            queue.stop()
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()


if __name__ == '__main__':
    main()