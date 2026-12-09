"""Real Chrome EOF/plan/cloze regression, always isolated and self-cleaning."""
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
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
from main import app


def main():
    with tempfile.TemporaryDirectory(prefix='listener-intensive-') as temporary, ExitStack() as stack:
        root = Path(temporary)
        stack.enter_context(patch('core.execution.NODE_PATH', root / 'node.json'))
        uploads, archive, cache = root / 'uploads', root / 'archive', root / 'cache/nas'
        for directory in (uploads, archive, cache):
            directory.mkdir(parents=True)
        library = root / 'library.json'
        library.write_text(json.dumps([{'type': 'local', 'name': 'practice.wav'}]))
        segments = [
            {'id': 0, 'start': 0, 'end': 0.4, 'text': "I'm learning English every day."},
            {'id': 1, 'start': 0.5, 'end': 0.9, 'text': 'This is the final sentence.'},
        ]
        with wave.open(str(uploads / 'practice.wav'), 'wb') as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
            wav.writeframes(b'\0\0' * 16000)
        (uploads / 'practice.json').write_text(json.dumps(segments))
        for module in ('api.library', 'api.archive'):
            for key, value in {'UPLOAD_DIR': uploads, 'ARCHIVE_DIR': archive, 'NAS_CACHE_DIR': cache, 'LIBRARY_PATH': library}.items():
                stack.enter_context(patch(module + '.' + key, value))
        stack.enter_context(patch('api.library.FOLDERS_PATH', root / 'folders.json'))
        stack.enter_context(patch('api.files.UPLOAD_DIR', uploads))
        stack.enter_context(patch('api.files.ARCHIVE_DIR', archive))
        stack.enter_context(patch('api.webdav.NAS_CACHE_DIR', cache))
        plan_path = root / 'listening-plan.json'
        stack.enter_context(patch('api.listening.PLAN_PATH', plan_path))
        settings = {'repeat_count': 3, 'nas_list': [], 'seek_start_offset': 0,
                    'pause_between_repeats': 0.02, 'pause_between_segments': 0.02}
        stack.enter_context(patch('api.settings.load_settings', return_value=settings))
        stack.enter_context(patch('api.files.load_settings', return_value=settings))
        sock = socket.socket(); sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='error'))
        thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
        thread.start()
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
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(f'http://127.0.0.1:{port}/')
                    page.locator('#library-scroll').get_by_role('button', name='▶ 播放', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).segments.length===2')
                    page.get_by_role('button', name='🎧 精听', exact=True).click()
                    panel = page.locator('.intensive-panel')
                    panel.wait_for(state='visible')
                    assert panel.get_by_text("I'm learning English every day.", exact=True).is_visible() is False
                    assert not page.locator('[data-seg-idx="0"]').is_visible()
                    page.get_by_label('精听播放或暂停', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body)._clipAudio.playbackRate===1 && Alpine.$data(document.body)._clipSpeed===0.8 && Alpine.$data(document.body)._clipReady')
                    page.wait_for_function("Alpine.$data(document.body).listeningStatus==='exercise'", timeout=15000)
                    assert page.evaluate('Alpine.$data(document.body).listeningRoundIdx') == 1
                    assert page.locator('.cloze-input:visible').count() > 0
                    assert not page.evaluate('Alpine.$data(document.body).playing')
                    panel.locator('.cloze-tools summary').click()
                    page.get_by_role('button', name='💡 提示', exact=True).click()
                    assert panel.locator('[role=status]').first.text_content()
                    # Loop this short test clip while exercising keyboard input;
                    # EOF behavior was already checked above. Focusing/typing and
                    # all navigation keys must keep actual audio running.
                    page.evaluate('Alpine.$data(document.body)._clipAudio.loop=true')
                    page.get_by_label('精听播放或暂停', exact=True).click()
                    page.wait_for_function('!Alpine.$data(document.body)._clipAudio.paused && Alpine.$data(document.body)._clipReady')
                    inputs = page.locator('.cloze-input:visible')
                    inputs.first.focus()
                    assert page.evaluate('Alpine.$data(document.body).playing && !Alpine.$data(document.body)._clipAudio.paused')
                    answers = page.evaluate('Alpine.$data(document.body).clozeTokens.filter(t=>t.blank).map(t=>t.text)')
                    first_idx = inputs.first.get_attribute('data-cloze-idx')
                    page.keyboard.press('Space')
                    assert page.evaluate("document.activeElement.getAttribute('data-cloze-idx')") == first_idx
                    assert inputs.first.input_value() == ''
                    page.keyboard.press('Tab')
                    assert page.evaluate("document.activeElement.getAttribute('data-cloze-idx')") == inputs.nth(1).get_attribute('data-cloze-idx')
                    assert page.evaluate('!Alpine.$data(document.body)._clipAudio.paused')
                    page.keyboard.press('Shift+Tab')
                    inputs.first.fill(answers[0])
                    difficulty = page.get_by_label('挖空比例', exact=True)
                    difficulty.select_option('all')
                    assert page.evaluate('Alpine.$data(document.body).playing && !Alpine.$data(document.body)._clipAudio.paused')
                    difficulty.select_option('medium')
                    inputs = page.locator('.cloze-input:visible')
                    assert inputs.first.input_value() == answers[0]
                    inputs.first.focus()
                    page.keyboard.press('Enter')
                    assert page.evaluate("document.activeElement.getAttribute('data-cloze-idx')") == inputs.nth(1).get_attribute('data-cloze-idx')
                    assert page.evaluate('!Alpine.$data(document.body)._clipAudio.paused')
                    for idx, answer in enumerate(answers):
                        inputs.nth(idx).fill(answer.upper())
                        page.keyboard.press('Space')
                        next_idx = min(idx + 1, len(answers) - 1)
                        assert page.evaluate("document.activeElement.getAttribute('data-cloze-idx')") == inputs.nth(next_idx).get_attribute('data-cloze-idx')
                        assert inputs.nth(idx).input_value() == answer.upper()
                        assert page.evaluate('Alpine.$data(document.body).playing && !Alpine.$data(document.body)._clipAudio.paused')
                    assert not page.evaluate('Alpine.$data(document.body).clozeChecked')
                    # Playback clock genuinely advances while a blank has focus.
                    page.evaluate('Alpine.$data(document.body)._clipAudio.currentTime=0')
                    page.wait_for_timeout(120)
                    assert page.evaluate('Alpine.$data(document.body)._clipAudio.currentTime') > 0.05
                    page.evaluate('Alpine.$data(document.body)._clipAudio.loop=false')
                    page.get_by_role('button', name='检查答案', exact=True).click()
                    assert page.evaluate('!Alpine.$data(document.body).playing && Alpine.$data(document.body)._clipAudio.paused')
                    assert inputs.count() == page.locator('.cloze-correct:visible').count()
                    page.get_by_role('button', name='显示答案', exact=True).click()
                    expect(panel.locator('.cloze-answer-text:visible')).to_have_count(len(answers))
                    assert [page.locator('.cloze-input[data-cloze-idx]').nth(i).input_value() for i in range(len(answers))] == [answer.upper() for answer in answers]
                    page.get_by_role('button', name='收起答案', exact=True).click()
                    page.get_by_role('button', name='继续 / 跳过', exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).listeningStatus==='gap' && Alpine.$data(document.body).listeningRoundIdx===2")
                    # Open editor while waiting: cancels gap, does not advance in background.
                    page.get_by_role('button', name='播放计划', exact=True).click()
                    dialog = page.get_by_role('dialog', name='精听播放计划', exact=True)
                    dialog.wait_for(state='visible')
                    page.get_by_label('第 1 轮速度', exact=True).fill('1.2')
                    page.get_by_role('button', name='手动下一句', exact=True).click()
                    assert dialog.get_by_label('挖空比例', exact=True).count() == 0
                    page.get_by_label('精听句间停顿', exact=True).fill('0')
                    page.get_by_role('button', name='＋ 添加一轮', exact=True).click()
                    page.get_by_label('删除第 4 轮', exact=True).click()
                    page.get_by_role('button', name='保存计划', exact=True).click()
                    page.wait_for_function('!Alpine.$data(document.body).listeningPlanOpen')
                    saved = json.loads(plan_path.read_text())
                    assert saved['rounds'][0]['speed'] == 1.2 and not saved['auto_next']
                    page.get_by_label('下一轮', exact=True).click()
                    page.get_by_label('下一轮', exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).listeningStatus==='sentence-done'")
                    assert page.evaluate('Alpine.$data(document.body).currentSegIdx') == 0
                    page.get_by_label('精听下一句', exact=True).click()
                    page.get_by_label('下一轮', exact=True).click()
                    page.get_by_label('下一轮', exact=True).click()
                    page.wait_for_function("Alpine.$data(document.body).listeningStatus==='finished'")
                    assert not page.evaluate('Alpine.$data(document.body).playing')
                    page.set_viewport_size({'width': 390, 'height': 844})
                    page.wait_for_timeout(100)
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    assert page.get_by_label('精听播放或暂停', exact=True).is_visible()
                    page.get_by_role('button', name='普通播放', exact=True).click()
                    panel.wait_for(state='hidden')
                    page.locator('[data-seg-idx="0"]').wait_for(state='visible')
                    # Reproduce the reported Hi long-sentence layout failure.
                    text = "Today on 6 Minute English, we're talking about why someone might ghost you, and asking the question, is ignoring someone ever okay?"
                    page.evaluate('''text => {
                        const s=Alpine.$data(document.body); s.currentSegIdx=0;
                        s.segments[0].text=text; s.toggleIntensiveMode();
                        s.listeningRoundIdx=1; s.prepareCloze();
                    }''', text)
                    page.wait_for_timeout(150)
                    # A difficulty change must never show both a blank and its
                    # original answer, including after keyed tokens are reused.
                    for difficulty in ('easy', 'medium', 'hard', 'all', 'medium', 'all'):
                        page.get_by_label('挖空比例', exact=True).select_option(difficulty)
                        page.wait_for_timeout(150)
                        leaks = page.locator('.cloze-unit').evaluate_all('''units => units.map(unit => ({
                            blank: unit.classList.contains('cloze-gap-unit'),
                            word: unit.querySelector('.cloze-visible-word') ? getComputedStyle(unit.querySelector('.cloze-visible-word')).display : 'none',
                            answer: unit.querySelector('.cloze-answer-text') ? getComputedStyle(unit.querySelector('.cloze-answer-text')).display : 'none',
                            text: unit.textContent.trim()
                        })).filter(item => item.blank && (item.word !== 'none' || item.answer !== 'none'))''')
                        assert not leaks, (difficulty, leaks)
                        if difficulty == 'all':
                            assert page.locator('.cloze-input:visible').count() == 22
                            assert page.locator('.cloze-visible-word:visible, .cloze-answer-text:visible').count() == 0
                    page.get_by_label('挖空比例', exact=True).select_option('medium')
                    page.wait_for_timeout(150)
                    units = page.locator('.cloze-sentence .cloze-unit')
                    assert units.count() == len(text.split())
                    expected_blanks = page.evaluate('Alpine.$data(document.body).clozeBlanks.length')
                    assert page.locator('.cloze-input:visible').count() == expected_blanks
                    assert page.locator('.cloze-gap-number').count() == 0
                    assert page.locator('.cloze-gap-help').count() == 0
                    # First two words occupy the same row, not huge whitespace
                    # blocks from source-template indentation/newlines.
                    boxes = [units.nth(i).bounding_box() for i in range(4)]
                    assert abs(boxes[0]['y'] - boxes[1]['y']) < 35, boxes
                    height = page.locator('.cloze-sentence').bounding_box()['height']
                    assert height < 420, f'Long sentence stretched vertically: {height}'
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    answers = page.evaluate('Alpine.$data(document.body).clozeBlanks.map(t=>t.text)')
                    inputs = page.locator('.cloze-input:visible')
                    inputs.first.fill('attempt')
                    if not panel.locator('.cloze-tools').evaluate('el => el.open'):
                        panel.locator('.cloze-tools summary').click()
                    page.get_by_role('button', name='显示答案', exact=True).click()
                    assert page.locator('.cloze-input[data-cloze-idx]').first.input_value() == 'attempt'
                    assert page.locator('.cloze-answer-text:visible').count() == expected_blanks
                    assert abs(page.locator('.cloze-sentence').bounding_box()['height'] - height) < 2, 'Showing answers changed paragraph height'
                    page.get_by_role('button', name='收起答案', exact=True).click()
                    assert page.locator('.cloze-answer-text:visible').count() == 0
                    assert page.locator('.cloze-visible-word:visible').count() == units.count() - expected_blanks
                    page.get_by_role('button', name='下一空 →', exact=True).click()
                    assert page.evaluate("document.activeElement.getAttribute('data-cloze-idx')") == str(page.evaluate('Alpine.$data(document.body).clozeBlanks[1].idx'))
                    # The reference paragraph should occupy a small number of
                    # lines, with varying word-sized blanks, on all phone widths.
                    reference = "It makes me feel better to talk about this question and why so many commuters prefer to live outside the city every day. Well, that's a good question, Neil, and maybe we'll find some answers in the next interview."
                    for width in (360, 390, 430):
                        page.set_viewport_size({'width': width, 'height': 844})
                        page.evaluate('''text => { const s=Alpine.$data(document.body); s.segments[0].text=text; s.listeningPlan.difficulty='medium'; s.prepareCloze(); }''', reference)
                        page.wait_for_timeout(100)
                        units = page.locator('.cloze-unit')
                        assert units.count() == len(reference.split())
                        heights = page.locator('.cloze-sentence').bounding_box()['height']
                        assert heights <= 450, (width, heights)
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                        boxes = [units.nth(i).bounding_box() for i in range(units.count())]
                        for a, b in zip(boxes, boxes[1:]):
                            if b['x'] > a['x'] and abs(b['y'] - a['y']) < 20:
                                gap = b['x'] - (a['x'] + a['width'])
                                assert 8 <= gap <= 12, ('Inconsistent word spacing', width, gap)
                        assert page.locator('.cloze-input:visible').first.bounding_box()['width'] >= 35
                        # Inline text and inputs have different rectangle heights
                        # even on a shared baseline; count horizontal neighbors,
                        # not distinct rectangle top coordinates as fake rows.
                        horizontal_neighbors = sum(b['x'] > a['x'] and abs(b['y'] - a['y']) < 20 for a, b in zip(boxes, boxes[1:]))
                        assert horizontal_neighbors >= len(boxes) // 2, 'Word-per-line layout returned'
                        before = [(b['x'], b['y']) for b in boxes]
                        inputs = page.locator('.cloze-input:visible')
                        inputs.first.fill('extraordinarilylongattempt')
                        after = [units.nth(i).bounding_box() for i in range(units.count())]
                        assert before == [(b['x'], b['y']) for b in after], 'Typing reflowed the paragraph'
                    # Change difficulty in the exercise itself, preserving attempts
                    # even for words that temporarily cease to be blanks.
                    difficulty = page.get_by_label('挖空比例', exact=True)
                    difficulty.select_option('all')
                    inputs = page.locator('.cloze-input:visible')
                    inputs.first.fill('my attempt')
                    difficulty.select_option('easy')
                    difficulty.select_option('all')
                    assert page.locator('.cloze-input:visible').first.input_value() == 'my attempt'
                    assert json.loads(plan_path.read_text())['difficulty'] == 'medium'
                    # Reload proves the browser preference is independent of the shared plan.
                    page.reload()
                    page.wait_for_function('window.Alpine && Alpine.$data(document.body).listeningPlan.rounds[0].speed===1.2')
                    assert page.evaluate('Alpine.$data(document.body).activeClozeDifficulty') == 'all'
                    page.locator('#library-scroll').get_by_role('button', name='▶ 播放', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).segments.length===2')
                    page.get_by_role('button', name='🎧 精听', exact=True).click()
                    page.get_by_label('下一轮', exact=True).click()
                    page.wait_for_function('Alpine.$data(document.body).clozeBlanks.length===5')
                    assert page.locator('.cloze-input:visible').count() == 5
                    assert page.get_by_label('挖空比例', exact=True).input_value() == 'all'
                    assert page.locator('.cloze-visible-word:visible').count() == 0
                    assert page.locator('.cloze-punctuation:visible').all_text_contents().count('.') == 1
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                    assert not errors, errors
                    print('REAL_BROWSER_INTENSIVE_EOF_SPEED_CLOZE_PAUSE_ANSWERS_PLAN_PERSIST_MANUAL_FINAL_MOBILE_OK')
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()


if __name__ == '__main__':
    main()