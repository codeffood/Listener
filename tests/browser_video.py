"""Real Chrome video/EOF/intensive regression with disposable data only."""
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
from test_video import create_video


def main():
    with tempfile.TemporaryDirectory(prefix='listener-video-') as temporary, ExitStack() as stack:
        root = Path(temporary)
        stack.enter_context(patch('core.execution.NODE_PATH', root / 'node.json'))
        uploads, archive, cache = root / 'uploads', root / 'archive', root / 'cache/nas'
        for directory in (uploads, archive, cache): directory.mkdir(parents=True)
        create_video(uploads / 'sample.video.mp4', duration=8)
        library = root / 'library.json'
        library.write_text(json.dumps([{'type': 'local', 'name': 'sample.video.mp4'}]))
        segments = [{'id': 0, 'start': 1, 'end': 2, 'text': 'First complete sentence.'},
                    {'id': 1, 'start': 3, 'end': 5, 'text': 'Second complete sentence.'}]
        (uploads / 'sample.video.json').write_text(json.dumps(segments))
        for module in ('api.library', 'api.archive'):
            for key, value in {'UPLOAD_DIR': uploads, 'ARCHIVE_DIR': archive,
                               'NAS_CACHE_DIR': cache, 'LIBRARY_PATH': library}.items():
                stack.enter_context(patch(module + '.' + key, value))
        stack.enter_context(patch('api.library.FOLDERS_PATH', root / 'folders.json'))
        stack.enter_context(patch('api.files.UPLOAD_DIR', uploads))
        stack.enter_context(patch('api.files.ARCHIVE_DIR', archive))
        stack.enter_context(patch('api.webdav.NAS_CACHE_DIR', cache))
        stack.enter_context(patch('api.listening.PLAN_PATH', root / 'plan.json'))
        settings = {'repeat_count': 2, 'nas_list': [], 'seek_start_offset': 0,
                    'pause_between_repeats': 0.4, 'pause_between_segments': 0.4}
        stack.enter_context(patch('api.settings.load_settings', return_value=settings))
        stack.enter_context(patch('api.files.load_settings', return_value=settings))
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
                    requests = []; page.on('request', lambda request: requests.append(request.url))
                    page.goto(f'http://127.0.0.1:{port}/')
                    page.locator('#library-scroll').get_by_role('button', name='▶ 播放', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body)._normalProgressReady')
                    assert page.get_by_label('原视频画面', exact=True).is_visible()
                    assert page.evaluate('Alpine.$data(document.body)._audio.videoWidth') == 160
                    page.get_by_label('原视频画面', exact=True).click()
                    page.wait_for_function('!Alpine.$data(document.body)._audio.paused')
                    page.get_by_label('普通播放速度', exact=True).select_option('0.8')
                    page.wait_for_function('Alpine.$data(document.body)._audio.playbackRate===0.8')
                    page.evaluate('Alpine.$data(document.body)._pause()')
                    page.get_by_role('button', name='🔁 复读', exact=True).click()
                    page.evaluate('Alpine.$data(document.body).jumpToSegment(0)')
                    page.wait_for_function('Alpine.$data(document.body)._clipReady && !Alpine.$data(document.body)._clipVideo.paused')
                    assert page.get_by_label('单句复读视频画面', exact=True).is_visible()
                    assert not page.get_by_label('原视频画面', exact=True).is_visible()
                    assert page.evaluate('Alpine.$data(document.body)._audio.paused')
                    assert abs(page.evaluate('Alpine.$data(document.body)._clipVideo.duration') - 1.25) < 0.1
                    page.wait_for_function('Alpine.$data(document.body).currentRepeat===2', timeout=15000)
                    page.evaluate('Alpine.$data(document.body)._pause()')
                    page.get_by_label('普通播放速度', exact=True).select_option('0.5')
                    page.evaluate('Alpine.$data(document.body).jumpToSegment(1)')
                    page.wait_for_function('Alpine.$data(document.body)._clipReady && Alpine.$data(document.body)._clipSpeed===0.5')
                    assert abs(page.evaluate('Alpine.$data(document.body)._clipVideo.duration') - 4) < 0.1
                    assert page.evaluate('Alpine.$data(document.body)._clipVideo.playbackRate') == 1
                    page.get_by_role('button', name='🎧 精听', exact=True).click()
                    assert not page.get_by_label('单句复读视频画面', exact=True).is_visible()
                    assert not page.get_by_label('原视频画面', exact=True).is_visible()
                    assert page.evaluate('Alpine.$data(document.body)._clipVideo.paused')
                    page.get_by_label('精听播放或暂停', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body)._clipReady && !Alpine.$data(document.body)._audioClip.paused')
                    assert page.evaluate('Alpine.$data(document.body)._clipAudio.tagName') == 'AUDIO'
                    assert page.evaluate('Alpine.$data(document.body)._clipVideo.paused && Alpine.$data(document.body)._audio.paused')
                    audio_requests = [url for url in requests if '/segment/' in url]
                    assert 'video=true' not in audio_requests[-1]
                    page.get_by_role('button', name='普通播放', exact=True).click()
                    assert page.get_by_label('原视频画面', exact=True).is_visible()
                    page.set_viewport_size({'width': 390, 'height': 844})
                    page.wait_for_timeout(100)
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    assert page.get_by_label('视频全屏', exact=True).is_visible()
                    # Closing video drops both clip sources; reopen restores the
                    # ordinary bookmark rather than intensive practice position.
                    page.get_by_role('button', name='✕ 关闭', exact=True).click()
                    assert page.evaluate('Alpine.$data(document.body)._clipVideo.getAttribute("src")') is None
                    page.get_by_role('button', name='文件', exact=True).click()
                    page.locator('#library-scroll').get_by_role('button', name='▶ 播放', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body)._normalProgressReady && !Alpine.$data(document.body)._audio.seeking')
                    assert not page.evaluate('Alpine.$data(document.body).playing')
                    assert not errors, errors
                    print('REAL_CHROME_VIDEO_NORMAL_REPEAT_EOF_SPEED_AUDIO_INTENSIVE_MOBILE_BOOKMARK_OK')
                finally:
                    browser.close()
        finally:
            server.should_exit = True; thread.join(timeout=10); sock.close()


if __name__ == '__main__':
    main()