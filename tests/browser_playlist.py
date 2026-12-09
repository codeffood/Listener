"""Real Chrome natural EOF, list order, loop and bookmarks using isolated files."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from unittest.mock import patch
import wave

import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
from main import app


def main():
    with tempfile.TemporaryDirectory(prefix='listener-playlist-') as temporary, ExitStack() as stack:
        root = Path(temporary)
        stack.enter_context(patch('core.execution.NODE_PATH', root / 'node.json'))
        uploads, archive, nas = root / 'uploads', root / 'archive', root / 'nas'
        for directory in (uploads, archive, nas):
            directory.mkdir()
        for name in ('first.wav', 'second.wav'):
            with wave.open(str(uploads / name), 'wb') as wav:
                wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
                wav.writeframes(b'\0\0' * 32000)
            (uploads / (Path(name).stem + '.json')).write_text(json.dumps([
                {'id': 0, 'start': 0, 'end': 1.0, 'text': 'A short sentence.'}]))
        library = root / 'library.json'
        library.write_text(json.dumps([{'type': 'local', 'name': 'first.wav'}, {'type': 'local', 'name': 'second.wav'}]))
        for module in ('api.library', 'api.archive'):
            for key, value in {'UPLOAD_DIR': uploads, 'ARCHIVE_DIR': archive, 'NAS_CACHE_DIR': nas, 'LIBRARY_PATH': library}.items():
                stack.enter_context(patch(module + '.' + key, value))
        for module in ('api.files',):
            stack.enter_context(patch(module + '.UPLOAD_DIR', uploads))
            stack.enter_context(patch(module + '.ARCHIVE_DIR', archive))
        stack.enter_context(patch('api.library.FOLDERS_PATH', root / 'folders.json'))
        stack.enter_context(patch('api.webdav.NAS_CACHE_DIR', nas))
        stack.enter_context(patch('api.listening.PLAN_PATH', root / 'plan.json'))
        stack.enter_context(patch('main.queue.start'))
        stack.enter_context(patch('main.queue.stop'))
        sock = socket.socket(); sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='error'))
        thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True); thread.start()
        try:
            for _ in range(100):
                if server.started: break
                time.sleep(.05)
            with sync_playwright() as playwright:
                chrome = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
                browser = playwright.chromium.launch(executable_path=str(chrome) if chrome.exists() else None,
                    headless=True, args=['--mute-audio'])
                try:
                    page = browser.new_page()
                    errors = []; page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(f'http://127.0.0.1:{port}/')
                    page.wait_for_function('window.Alpine && Alpine.$data(document.body).libraryItems.length===2')
                    page.evaluate('''() => localStorage.setItem('listener.normal-positions.v1',JSON.stringify({
                        [JSON.stringify(['local','second.wav'])]: {time:1.2,duration:2,updated:1}}))''')
                    page.locator('#library-scroll').get_by_role('button', name='▶ 播放', exact=True).first.click()
                    page.wait_for_function("Alpine.$data(document.body).currentFile==='first.wav' && Alpine.$data(document.body)._normalProgressReady")
                    assert not page.evaluate('Alpine.$data(document.body).playing')
                    page.get_by_role('button', name='列表', exact=True).click()
                    page.locator('button[\@click="togglePlay()"]:visible').click()
                    page.wait_for_function("Alpine.$data(document.body).currentFile==='second.wav' && Alpine.$data(document.body).playing && !Alpine.$data(document.body)._audio.paused", timeout=10000)
                    assert page.evaluate('Alpine.$data(document.body)._audio.currentTime') < 1.2
                    page.wait_for_function("Alpine.$data(document.body).currentFile==='second.wav' && !Alpine.$data(document.body).playing", timeout=10000)
                    page.get_by_role('button', name='列表循环', exact=True).click()
                    page.locator('button[\@click="togglePlay()"]:visible').click()
                    page.wait_for_function("Alpine.$data(document.body).currentFile==='first.wav' && Alpine.$data(document.body).playing && !Alpine.$data(document.body)._audio.paused", timeout=10000)
                    # Sentence-repeat mode also advances through the list after
                    # the final clip ends, without losing repeat mode.
                    page.evaluate('''() => { const s=Alpine.$data(document.body); s._pause();
                        s.settings.pause_between_segments=0.01; s.settings.pause_between_repeats=0.01;
                        s.repeatCount=1; s.playMode='list'; s.repeatMode=true; s.jumpToSegment(0); }''')
                    page.wait_for_function("Alpine.$data(document.body).currentFile==='second.wav' && Alpine.$data(document.body).playing && Alpine.$data(document.body)._clipReady && !Alpine.$data(document.body)._clipAudio.paused", timeout=15000)
                    assert page.evaluate('Alpine.$data(document.body).repeatMode')
                    # Manual file navigation follows the current folder and
                    # sort, including items on other pages. Paused stays paused;
                    # playing continues at the start, and close returns to files.
                    page.evaluate('''() => {const s=Alpine.$data(document.body);s._pause();s.repeatMode=false;
                        s.libraryPageSize=1;s.librarySort='desc';s.libraryPage=1;}''')
                    assert page.get_by_label('下一文件', exact=True).is_enabled()
                    page.get_by_label('下一文件', exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).currentFile==='first.wav' && !Alpine.$data(document.body)._fileNavBusy")
                    assert not page.evaluate('Alpine.$data(document.body).playing')
                    assert page.get_by_label('下一文件', exact=True).is_disabled()
                    page.locator('button[\@click="togglePlay()"]:visible').click()
                    page.wait_for_function('Alpine.$data(document.body).playing && !Alpine.$data(document.body)._audio.paused')
                    page.get_by_label('上一文件', exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).currentFile==='second.wav' && Alpine.$data(document.body).playing && !Alpine.$data(document.body)._audio.paused")
                    page.get_by_role('button', name='✕ 关闭', exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).tab==='files' && !Alpine.$data(document.body).playing")
                    assert page.locator('#library-scroll').is_visible()
                    assert page.evaluate("Alpine.$data(document.body).librarySort==='desc' && Alpine.$data(document.body).libraryPage===1")
                    page.set_viewport_size({'width': 360, 'height': 780})
                    page.locator('#library-scroll').get_by_role('button', name='▶ 播放', exact=True).first.click()
                    page.wait_for_function("Alpine.$data(document.body).currentFile==='second.wav'")
                    assert page.get_by_label('下一文件', exact=True).is_visible()
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    assert not errors, errors
                    print('REAL_BROWSER_PLAYLIST_EOF_CONTINUE_STOP_LOOP_AND_BOOKMARK_OK')
                finally:
                    browser.close()
        finally:
            server.should_exit = True; thread.join(timeout=10); sock.close()


if __name__ == '__main__':
    main()