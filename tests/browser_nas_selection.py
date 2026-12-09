"""Isolated Chrome regression for independent NAS MP3/video membership and preview."""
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
from urllib.parse import parse_qs, urlsplit
import wave

import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
from main import app
from test_video import create_video


def main():
    with tempfile.TemporaryDirectory(prefix='listener-nas-selection-') as temporary, ExitStack() as stack:
        root = Path(temporary)
        stack.enter_context(patch('core.execution.NODE_PATH', root / 'node.json'))
        uploads, archive, cache = root / 'uploads', root / 'archive', root / 'cache/nas'
        for directory in (uploads, archive, cache / '0'):
            directory.mkdir(parents=True)
        audio = root / 'fixture.wav'
        with wave.open(str(audio), 'wb') as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
            wav.writeframes(b'\0\0' * 128000)
        video = root / 'fixture.mp4'
        create_video(video, duration=8)
        library = root / 'library.json'
        library.write_text('[]')
        segments = [{'id': 0, 'start': 1, 'end': 3, 'text': 'Corrected video sentence.', 'text_edited': True}]
        video_cache = cache / '0/episode.video.json'
        video_cache.write_text(json.dumps(segments))
        original = video_cache.read_bytes()
        for module in ('api.library', 'api.archive'):
            for key, value in {'UPLOAD_DIR': uploads, 'ARCHIVE_DIR': archive, 'NAS_CACHE_DIR': cache, 'LIBRARY_PATH': library}.items():
                stack.enter_context(patch(module + '.' + key, value))
        stack.enter_context(patch('api.library.FOLDERS_PATH', root / 'folders.json'))
        stack.enter_context(patch('api.files.UPLOAD_DIR', uploads))
        stack.enter_context(patch('api.files.ARCHIVE_DIR', archive))
        stack.enter_context(patch('api.webdav.NAS_CACHE_DIR', cache))
        stack.enter_context(patch('api.listening.PLAN_PATH', root / 'plan.json'))
        settings = {'repeat_count': 3, 'nas_list': [
            {'name': 'NAS A', 'url': 'http://a.invalid', 'username': 'test', 'password': ''},
            {'name': 'NAS B', 'url': 'http://b.invalid', 'username': 'test', 'password': ''}], 'seek_start_offset': 0}
        stack.enter_context(patch('api.settings.load_settings', return_value=settings))
        stack.enter_context(patch('api.webdav.load_settings', return_value=settings))
        items = [{'name': name, 'path': '/BBC/' + name, 'is_dir': False} for name in ('episode.mp3', 'episode.video.mp4')]
        stack.enter_context(patch('api.webdav.wdav.list_files', return_value=items))
        sock = socket.socket(); sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='error'))
        thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True); thread.start()
        try:
            for _ in range(100):
                if server.started: break
                time.sleep(0.05)
            with sync_playwright() as playwright:
                chrome = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
                browser = playwright.chromium.launch(executable_path=str(chrome) if chrome.exists() else None,
                    headless=True, args=['--autoplay-policy=no-user-gesture-required', '--mute-audio'])
                try:
                    page = browser.new_page(viewport={'width': 1100, 'height': 900})
                    errors = []; page.on('pageerror', lambda error: errors.append(str(error)))
                    writes = []; page.on('request', lambda request: writes.append(request.url) if request.method == 'POST' and request.url.endswith('/api/library/nas') else None)

                    def stream(route):
                        path = parse_qs(urlsplit(route.request.url).query)['path'][0]
                        content = (video if path.endswith('.mp4') else audio).read_bytes()
                        mime = 'video/mp4' if path.endswith('.mp4') else 'audio/wav'
                        requested = route.request.headers.get('range')
                        if requested:
                            start, end = requested.removeprefix('bytes=').split('-', 1)
                            start = int(start or 0); end = min(int(end) if end else len(content) - 1, len(content) - 1)
                            route.fulfill(status=206, body=content[start:end+1], content_type=mime,
                                headers={'Accept-Ranges': 'bytes', 'Content-Range': f'bytes {start}-{end}/{len(content)}'})
                        else:
                            route.fulfill(body=content, content_type=mime, headers={'Accept-Ranges': 'bytes'})

                    page.route('**/api/webdav/stream?*', stream)
                    queued = []
                    def enqueue(route):
                        queued.append(route.request.post_data_json)
                        route.fulfill(json={'status': 'processing'})
                    page.route('**/api/webdav/nas/transcribe', enqueue)
                    page.goto(f'http://127.0.0.1:{port}/')
                    page.wait_for_function('window.Alpine && Alpine.$data(document.body).settings?.nas_list?.length===2')
                    page.evaluate("Alpine.$data(document.body).switchTab('webdav')")
                    page.get_by_role('button', name='浏览', exact=True).click()
                    rows = page.locator('#webdav-scroll > div')
                    page.wait_for_function('Alpine.$data(document.body).wdItems.length===2')
                    rows.nth(1).get_by_role('button', name='+ 加入库', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).libraryItems.length===1')
                    assert rows.nth(1).get_by_text('✓ 已在库', exact=True).is_visible()
                    assert rows.nth(0).get_by_role('button', name='+ 加入库', exact=True).is_visible()
                    assert not rows.nth(0).get_by_text('✓ 已在库', exact=True).is_visible()
                    rows.nth(0).get_by_role('button', name='▶ 播放', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body)._normalProgressReady')
                    assert page.evaluate('Alpine.$data(document.body).isVideoFile') is False
                    page.get_by_label('当前播放文件及文件夹位置', exact=True).hover()
                    assert page.get_by_role('tooltip').inner_text() == 'episode.mp3\n文件夹：未加入文件库（NAS 试听）'
                    page.evaluate('Alpine.$data(document.body).togglePlay()')
                    page.wait_for_function('!Alpine.$data(document.body)._audio.paused')
                    assert len(writes) == 1 and len(json.loads(library.read_text())) == 1
                    page.get_by_role('button', name='✕ 关闭', exact=True).click()
                    page.evaluate("Alpine.$data(document.body).switchTab('webdav')")
                    rows.nth(1).get_by_role('button', name='▶ 播放', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body)._normalProgressReady && Alpine.$data(document.body)._audio.videoWidth>0')
                    assert page.get_by_label('原视频画面', exact=True).is_visible()
                    page.get_by_label('当前播放文件及文件夹位置', exact=True).hover()
                    assert page.get_by_role('tooltip').inner_text() == 'episode.video.mp4\n文件夹：全部文件（待整理）'
                    assert page.evaluate('Alpine.$data(document.body).segments[0].text') == segments[0]['text']
                    assert len(writes) == 1
                    page.get_by_role('button', name='✕ 关闭', exact=True).click()
                    page.evaluate("Alpine.$data(document.body).switchTab('webdav')")
                    page.once('dialog', lambda dialog: dialog.dismiss())
                    rows.nth(0).get_by_role('button', name='分句', exact=True).click()
                    assert not queued and len(writes) == 1
                    rows.nth(0).get_by_role('button', name='+ 加入库', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).libraryItems.length===2')
                    assert rows.nth(0).get_by_text('✓ 已在库', exact=True).is_visible()
                    page.locator('select[x-model="wdSelectedNas"]').select_option('1')
                    page.get_by_role('button', name='浏览', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).wdItems.length===2')
                    assert all(rows.nth(i).get_by_role('button', name='+ 加入库', exact=True).is_visible() for i in (0, 1))
                    page.once('dialog', lambda dialog: dialog.accept())
                    rows.nth(0).get_by_role('button', name='分句', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).libraryItems.length===3')
                    page.wait_for_function("Alpine.$data(document.body).jobsNotice.includes('后台队列')")
                    assert queued == [{'nas_idx': 1, 'path': '/BBC/episode.mp3'}]
                    assert video_cache.read_bytes() == original
                    page.set_viewport_size({'width': 390, 'height': 844})
                    assert rows.nth(0).get_by_text('✓ 已在库', exact=True).is_visible()
                    assert not errors, errors
                    print('REAL_CHROME_NAS_MP3_VIDEO_PREVIEW_NO_AUTO_ADD_MEMBERSHIP_NAS_SCOPE_CONFIRM_CACHE_OK')
                finally:
                    browser.close()
        finally:
            server.should_exit = True; thread.join(timeout=10); sock.close()


if __name__ == '__main__':
    main()