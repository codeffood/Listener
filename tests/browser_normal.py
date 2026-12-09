"""Normal playback rate/copy regression; isolated data, no server deployment."""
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
import wave

import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
from main import app


def main():
    with tempfile.TemporaryDirectory(prefix='listener-normal-') as temporary, ExitStack() as stack:
        root = Path(temporary)
        stack.enter_context(patch('core.execution.NODE_PATH', root / 'node.json'))
        uploads, archive, cache = root / 'uploads', root / 'archive', root / 'cache/nas'
        for directory in (uploads, archive, cache): directory.mkdir(parents=True)
        library = root / 'library.json'
        library.write_text(json.dumps([{'type': 'local', 'name': 'normal.wav'}]))
        segments = [
            {'id': 0, 'start': 0, 'end': 3, 'text': 'Hello, this is the first complete sentence.'},
            {'id': 1, 'start': 3.2, 'end': 7, 'text': 'Copy this second sentence without starting playback.', 'needs_boundary_review': True},
        ]
        with wave.open(str(uploads / 'normal.wav'), 'wb') as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
            wav.writeframes(b'\0\0' * 128000)
        (uploads / 'normal.json').write_text(json.dumps(segments))
        for module in ('api.library', 'api.archive'):
            for key, value in {'UPLOAD_DIR': uploads, 'ARCHIVE_DIR': archive, 'NAS_CACHE_DIR': cache, 'LIBRARY_PATH': library}.items():
                stack.enter_context(patch(module + '.' + key, value))
        stack.enter_context(patch('api.library.FOLDERS_PATH', root / 'folders.json'))
        stack.enter_context(patch('api.files.UPLOAD_DIR', uploads))
        stack.enter_context(patch('api.files.ARCHIVE_DIR', archive))
        stack.enter_context(patch('api.webdav.NAS_CACHE_DIR', cache))
        stack.enter_context(patch('api.listening.PLAN_PATH', root / 'listening-plan.json'))
        settings = {'repeat_count': 3, 'nas_list': [], 'seek_start_offset': 0,
                    'pause_between_repeats': 0.1, 'pause_between_segments': 0.1}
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
                    context = browser.new_context(permissions=['clipboard-read', 'clipboard-write'], viewport={'width': 1100, 'height': 900})
                    page = context.new_page()
                    errors = []; page.on('pageerror', lambda e: errors.append(str(e)))
                    page.goto(f'http://127.0.0.1:{port}/')
                    page.locator('#library-scroll').get_by_role('button', name='▶ 播放', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).segments.length===2')
                    assert page.locator('header h1').inner_text() == '🎧 Listener'
                    assert page.get_by_text('较长，建议核对边界', exact=True).count() == 0
                    assert page.evaluate('Alpine.$data(document.body).segments[1].needs_boundary_review')
                    title = page.get_by_label('当前播放文件及文件夹位置', exact=True)
                    tooltip = page.get_by_role('tooltip')
                    assert not tooltip.is_visible()
                    title.hover()
                    assert tooltip.is_visible()
                    assert tooltip.inner_text() == 'normal.wav\n文件夹：全部文件（待整理）'
                    page.evaluate("Alpine.$data(document.body).libraryItems[0].library_folder='BBC/2026/Week 1'")
                    page.wait_for_function("document.getElementById('player-file-location').textContent.includes('BBC › 2026 › Week 1')")
                    assert tooltip.is_visible()
                    page.mouse.move(0, 0)
                    assert not tooltip.is_visible()
                    title.focus()
                    assert tooltip.is_visible()
                    page.evaluate("Alpine.$data(document.body).libraryItems[0].library_folder=''")
                    page.wait_for_function("document.getElementById('player-file-location').textContent.includes('待整理')")
                    title.evaluate('el=>el.blur()')
                    control = page.get_by_label('普通播放速度', exact=True)
                    page.wait_for_function("document.querySelector('select[aria-label=\"普通播放速度\"]').value==='1'")
                    assert page.evaluate('Alpine.$data(document.body)._audio.playbackRate') == 1
                    control.select_option('0.8')
                    page.wait_for_function('Alpine.$data(document.body)._audio.playbackRate===0.8')
                    assert page.evaluate('Alpine.$data(document.body)._audio.defaultPlaybackRate') == 0.8
                    page.get_by_label('复制第 2 句文本', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).copiedSegmentIdx===1')
                    assert page.evaluate('navigator.clipboard.readText()') == segments[1]['text']
                    assert page.evaluate('Alpine.$data(document.body).currentSegIdx') == 0
                    assert not page.evaluate('Alpine.$data(document.body).playing')
                    # Hide the text and force HTTP-style clipboard fallback.
                    page.evaluate('''() => {
                        const s=Alpine.$data(document.body);s.hideText=true;
                        Object.defineProperty(navigator,'clipboard',{value:undefined,configurable:true});
                        const original=document.execCommand.bind(document);
                        window.fallbackCalls=0;
                        document.execCommand=command=>{window.fallbackCalls++;return original(command);};
                    }''')
                    page.get_by_label('复制第 1 句文本', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).copiedSegmentIdx===0')
                    assert page.evaluate('window.fallbackCalls') == 1
                    assert page.get_by_label('临时复制文本', exact=True).count() == 0
                    # Closing/reloading saves an exact ordinary position and
                    # restores seek and sentence highlight without autoplay.
                    page.evaluate('''() => {const s=Alpine.$data(document.body);s.hideText=false;s._audio.currentTime=4.3;}''')
                    page.wait_for_function('!Alpine.$data(document.body)._audio.seeking')
                    page.get_by_role('button', name='✕ 关闭', exact=True).click()
                    page.get_by_role('button', name='文件', exact=True).click()
                    page.locator('#library-scroll').get_by_role('button', name='▶ 播放', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body)._normalProgressReady && !Alpine.$data(document.body)._audio.seeking && Math.abs(Alpine.$data(document.body)._audio.currentTime-4.3)<0.05')
                    assert page.evaluate('Alpine.$data(document.body).currentSegIdx') == 1
                    assert not page.evaluate('Alpine.$data(document.body).playing')
                    page.reload()
                    page.locator('#library-scroll').get_by_role('button', name='▶ 播放', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body)._normalProgressReady && !Alpine.$data(document.body)._audio.seeking && Math.abs(Alpine.$data(document.body)._audio.currentTime-4.3)<0.05')
                    assert not page.evaluate('Alpine.$data(document.body).playing')
                    control = page.get_by_label('普通播放速度', exact=True)
                    page.evaluate('''() => {const s=Alpine.$data(document.body);s.hideText=false;s._audio.loop=true;s.togglePlay();}''')
                    page.wait_for_function('!Alpine.$data(document.body)._audio.paused')
                    control.select_option('1.5')
                    page.wait_for_function('Alpine.$data(document.body)._audio.playbackRate===1.5')
                    assert page.evaluate('!Alpine.$data(document.body)._audio.paused')
                    # Looping test clips keeps keyboard/UI checks independent of
                    # sample duration; actual EOF is covered by existing tests.
                    page.evaluate('''() => {const s=Alpine.$data(document.body);s._pause();s._clipAudio.loop=true;s.repeatMode=true;s.jumpToSegment(0);}''')
                    page.wait_for_function('Alpine.$data(document.body)._clipReady && !Alpine.$data(document.body)._clipAudio.paused')
                    assert page.evaluate('Alpine.$data(document.body)._clipAudio.playbackRate') == 1
                    assert abs(page.evaluate('Alpine.$data(document.body)._clipAudio.duration') - 2) < 0.03
                    page.evaluate('Alpine.$data(document.body).currentRepeat=2')
                    control.select_option('0.75')
                    page.wait_for_function('Alpine.$data(document.body)._clipReady && Alpine.$data(document.body)._clipSpeed===0.75')
                    assert abs(page.evaluate('Alpine.$data(document.body)._clipAudio.duration') - 4) < 0.03
                    assert page.evaluate('Alpine.$data(document.body).currentRepeat') == 2
                    assert page.evaluate('Alpine.$data(document.body)._clipAudio.playbackRate') == 1
                    page.get_by_role('button', name='🎧 精听', exact=True).click()
                    assert not control.is_visible()
                    page.get_by_label('精听播放或暂停', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body)._clipReady && Alpine.$data(document.body)._clipSpeed===0.8')
                    assert page.evaluate('Alpine.$data(document.body)._clipAudio.playbackRate') == 1
                    page.get_by_role('button', name='普通播放', exact=True).click()
                    assert page.evaluate('Alpine.$data(document.body)._audio.playbackRate') == 0.75
                    # A fixed card must remain stable for short and very long
                    # bilingual sentences on mobile, tablet and desktop. Scroll
                    # both to the beginning and end, then verify a sentence
                    # switch resets its internal scroll without moving controls.
                    long_en = ('A very long sentence for listening practice, with meaningful content. ' * 20) + 'Final English ending.'
                    long_zh = ('这是用于测试的较长中文译文。' * 30) + '中文结尾。'
                    for width, height in ((360, 780), (390, 844), (768, 1024), (1024, 768), (1440, 900)):
                        page.set_viewport_size({'width': width, 'height': height})
                        page.evaluate('''() => {const s=Alpine.$data(document.body);
                            s._pause();s.currentSegIdx=0;s.hideText=false;s.showChinese=false;
                            s.segments[0].text='A short sentence.';}''')
                        page.wait_for_timeout(150)
                        card = page.locator('.sentence-card')
                        scroll = page.get_by_label('当前句内容，长句可上下滚动', exact=True)
                        before = card.bounding_box()
                        button = page.locator('button[\\@click="togglePlay()"]:visible')
                        button_y = button.bounding_box()['y']
                        page.evaluate('''([en,zh]) => {const s=Alpine.$data(document.body);
                            s.segments[0].text=en;s.translationSource=[en];s.translationRows=[zh];s.showChinese=true;}''', [long_en, long_zh])
                        page.wait_for_timeout(150)
                        after = card.bounding_box()
                        assert abs(before['height']-after['height']) < 1, (width, before, after)
                        assert abs(button.bounding_box()['y']-button_y) < 1, width
                        overflow = page.evaluate('''() => Array.from(document.querySelectorAll('body *')).filter(el=>{
                            const r=el.getBoundingClientRect(); return r.width && r.right>innerWidth+1 && getComputedStyle(el).position!=='fixed';
                        }).slice(0,12).map(el=>({tag:el.tagName,cls:el.className,right:el.getBoundingClientRect().right}))''')
                        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'), (width, overflow)
                        metrics = scroll.evaluate('el=>({top:el.scrollTop, max:el.scrollHeight-el.clientHeight, text:el.innerText})')
                        assert metrics['max'] > 20 and metrics['top'] == 0, (width, metrics)
                        assert 'A very long sentence' in metrics['text'] and '中文结尾。' in metrics['text']
                        scroll.evaluate('el=>el.scrollTop=el.scrollHeight')
                        assert scroll.evaluate('el=>Math.abs(el.scrollHeight-el.clientHeight-el.scrollTop)<2')
                        assert page.locator('.sentence-card-count').is_visible()
                        page.evaluate('Alpine.$data(document.body).currentSegIdx=1')
                        page.wait_for_function("document.querySelector('.sentence-card-scroll').scrollTop===0")
                    page.evaluate('''texts => {const s=Alpine.$data(document.body);s.segments[0].text=texts[0];
                        s.segments[1].text=texts[1];s.showChinese=false;s.currentSegIdx=0;}''', [segments[0]['text'], segments[1]['text']])
                    page.set_viewport_size({'width': 390, 'height': 844})
                    page.wait_for_timeout(150)
                    title.focus()
                    assert tooltip.is_visible()
                    bounds = tooltip.bounding_box()
                    assert bounds['x'] >= 0 and bounds['x'] + bounds['width'] <= 390
                    title.evaluate('el=>el.blur()')
                    assert page.get_by_label('复制第 2 句文本', exact=True).is_visible()
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    # NAS paths with identical basenames must not share bookmarks.
                    def nas_audio(route):
                        content = (uploads / 'normal.wav').read_bytes()
                        requested = route.request.headers.get('range')
                        if requested:
                            start, end = requested.removeprefix('bytes=').split('-', 1)
                            start = int(start or 0)
                            end = min(int(end) if end else len(content) - 1, len(content) - 1)
                            route.fulfill(status=206, body=content[start:end+1], content_type='audio/wav',
                                headers={'Accept-Ranges': 'bytes', 'Content-Range': f'bytes {start}-{end}/{len(content)}'})
                        else:
                            route.fulfill(body=content, content_type='audio/wav', headers={'Accept-Ranges': 'bytes'})
                    page.route('**/api/webdav/stream?*', nas_audio)
                    page.route('**/api/webdav/nas/transcribe/status', lambda route: route.fulfill(json={'status': 'done', 'segments': segments}))
                    page.route('**/api/library/nas', lambda route: route.fulfill(json={'status': 'added'}))
                    page.evaluate("Alpine.$data(document.body).settings.nas_list=[{url:'http://test.invalid',username:'test',name:'Test'}]")
                    page.evaluate("Alpine.$data(document.body).openNasFile(0,'/one/normal.wav')")
                    page.wait_for_function("Alpine.$data(document.body)._normalProgressReady && !Alpine.$data(document.body)._audio.seeking")
                    page.evaluate('Alpine.$data(document.body)._audio.currentTime=5.1')
                    page.wait_for_function('!Alpine.$data(document.body)._audio.seeking && Math.abs(Alpine.$data(document.body)._audio.currentTime-5.1)<0.05')
                    page.evaluate("Alpine.$data(document.body).openNasFile(0,'/two/normal.wav')")
                    page.wait_for_function("Alpine.$data(document.body)._normalProgressReady && !Alpine.$data(document.body)._audio.seeking")
                    assert page.evaluate('Alpine.$data(document.body)._audio.currentTime') < 0.1
                    page.evaluate('Alpine.$data(document.body)._audio.currentTime=2.1')
                    page.wait_for_function('!Alpine.$data(document.body)._audio.seeking && Math.abs(Alpine.$data(document.body)._audio.currentTime-2.1)<0.05')
                    page.evaluate("Alpine.$data(document.body).openNasFile(0,'/one/normal.wav')")
                    page.wait_for_function("Alpine.$data(document.body)._normalProgressReady && !Alpine.$data(document.body)._audio.seeking && Math.abs(Alpine.$data(document.body)._audio.currentTime-5.1)<0.05")
                    page.evaluate("Alpine.$data(document.body).openFile('normal.wav')")
                    page.wait_for_function('Alpine.$data(document.body)._normalProgressReady && !Alpine.$data(document.body)._audio.seeking')
                    page.evaluate('''() => {const s=Alpine.$data(document.body);s.repeatMode=false;s._audio.currentTime=1.7;s.togglePlay();}''')
                    page.wait_for_function('!Alpine.$data(document.body)._audio.paused && !Alpine.$data(document.body)._audio.seeking')
                    page.reload()
                    page.wait_for_function('window.Alpine && Alpine.$data(document.body).normalSpeed===0.75')
                    position = page.evaluate("JSON.parse(localStorage.getItem('listener.normal-positions.v1'))[JSON.stringify(['local','normal.wav'])].time")
                    assert position >= 1.7
                    page.locator('#library-scroll').get_by_role('button', name='▶ 播放', exact=True).click()
                    page.wait_for_function('time=>!Alpine.$data(document.body)._audio.seeking && Math.abs(Alpine.$data(document.body)._audio.currentTime-time)<0.05', arg=position)
                    assert not page.evaluate('Alpine.$data(document.body).playing')
                    control = page.get_by_label('普通播放速度', exact=True)
                    assert control.input_value() == '0.75'
                    assert not errors, errors
                    print('REAL_BROWSER_NORMAL_SPEED_REPEAT_RENDER_COPY_CLIPBOARD_HTTP_FALLBACK_NO_ROW_PLAY_MOBILE_PERSIST_OK')
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()


if __name__ == '__main__':
    main()