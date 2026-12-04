const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

class FakeAudio {
  constructor() {
    this.listeners = new Map();
    this.currentTime = 0;
    this.readyState = 2;
    this.seeking = false;
    this.paused = true;
    this.ended = false;
    this.volume = 1;
    this.muted = false;
    this.playbackRate = 1;
    this.plays = 0;
    this.src = '';
  }
  addEventListener(name, handler) {
    if (!this.listeners.has(name)) this.listeners.set(name, new Set());
    this.listeners.get(name).add(handler);
  }
  removeEventListener(name, handler) { this.listeners.get(name)?.delete(handler); }
  dispatch(name) { for (const handler of [...(this.listeners.get(name) || [])]) handler(); }
  pause() { this.paused = true; }
  play() { this.paused = false; this.ended = false; this.plays++; return Promise.resolve(); }
  load() { this.currentTime = 0; this.ended = false; }
  removeAttribute(name) { if (name === 'src') this.src = ''; }
}

async function setup(storage = new Map()) {
  const audio = new FakeAudio();
  const timers = new Map();
  let timerId = 0;
  const urls = [];
  const calls = [];
  const context = vm.createContext({
    localStorage: { getItem: key => storage.get(key) || null, setItem: (key, value) => storage.set(key, value) },
    document: { getElementById: () => audio, createElement: () => new FakeAudio(), querySelector: () => null },
    navigator: {},
    AbortController,
    URL: { createObjectURL: () => `blob:clip-${urls.push('created')}`, revokeObjectURL: url => urls.push(url) },
    setTimeout: (handler, ms) => { const id = ++timerId; timers.set(id, { handler, ms }); return id; },
    clearTimeout: id => timers.delete(id),
    setInterval: () => 1,
    clearInterval: () => {},
    requestAnimationFrame: () => { throw new Error('Exact clips must not rely on rAF'); },
    cancelAnimationFrame: () => {},
    fetch: async (url, options) => {
      calls.push({ url, options });
      const body = url === '/api/settings'
        ? { seek_start_offset: 0.5, pause_between_repeats: 0.8, pause_between_segments: 1.2 }
        : url.includes('transcribe') ? { status: 'processing' } : [];
      return { ok: true, json: async () => body, blob: async () => ({}), text: async () => '' };
    },
  });
  vm.runInContext(readFileSync(join(__dirname, '..', 'frontend', 'library-ui.js'), 'utf8'), context);
  vm.runInContext(readFileSync(join(__dirname, '..', 'frontend', 'jobs-ui.js'), 'utf8'), context);
  vm.runInContext(readFileSync(join(__dirname, '..', 'frontend', 'normal-progress.js'), 'utf8'), context);
  vm.runInContext(readFileSync(join(__dirname, '..', 'frontend', 'intensive.js'), 'utf8'), context);
  vm.runInContext(readFileSync(join(__dirname, '..', 'frontend', 'player.js'), 'utf8'), context);
  const player = context.app();
  player.$nextTick = handler => handler();
  await player.init();
  player.segments = [
    { id: 0, start: 1, end: 3.1, start_limit: 0, speech_start: 1 },
    { id: 1, start: 3.2, end: 5, start_limit: 3.1, speech_start: 3.2 },
  ];
  player.currentFile = 'example.mp3';
  player.repeatMode = true;
  return { player, context, audio, timers, calls, urls };
}

test('safe sentence start cannot include previous speech', async () => {
  const { player } = await setup();
  assert.equal(player._segStart(player.segments[1]), 3.1);
  assert.equal(player._segStart(player.segments[0]), 0.5);
  assert.equal(player._segStart(undefined), 0);
});

test('exact repeat uses clip EOF, caches audio, and never uses rAF', async () => {
  const { player, calls, timers, audio } = await setup();
  player.playing = true;
  await player._playClip(0);
  player._attachTracker();
  assert.equal(audio.paused, true);
  assert.equal(player._trackHandler, null);
  assert.equal(player._clipAudio.plays, 1);
  player._clipAudio.ended = true;
  player._clipAudio.dispatch('ended');
  player._clipAudio.dispatch('ended');
  assert.equal(timers.size, 1); // Duplicate ended cannot schedule two repeats.
  await player._playClip(0);
  assert.equal(timers.size, 0);
  assert.equal(calls.filter(c => c.url.includes('/segment/')).length, 1);
});

test('paused clip resumes without skipping its first words', async () => {
  const { player } = await setup();
  player.playing = true;
  await player._playClip(0);
  player._clipAudio.currentTime = 1.2;
  player.togglePlay();
  assert.equal(player.playing, false);
  player.togglePlay();
  assert.equal(player.playing, true);
  assert.equal(player._clipAudio.currentTime, 1.2);
});

test('quick switch ignores stale clip response', async () => {
  const { player, context } = await setup();
  let resolveFirst;
  context.fetch = url => url.split('?')[0].endsWith('/0')
    ? new Promise(resolve => { resolveFirst = resolve; })
    : Promise.resolve({ ok: true, blob: async () => ({}) });
  player.playing = true;
  const first = player._playClip(0);
  const second = player._playClip(1);
  await second;
  const chosen = player._clipAudio.src;
  resolveFirst({ ok: true, blob: async () => ({}) });
  await first;
  assert.equal(player._clipAudio.src, chosen);
  assert.equal(player._clipAudio.plays, 1);
  assert.equal(player._clipStart, 3.1);
});

test('pause during loading prevents stale playback and retries instead of resuming old clip', async () => {
  const { player, context } = await setup();
  let resolve;
  context.fetch = () => new Promise(done => { resolve = done; });
  player.playing = true;
  const loading = player._playClip(1);
  player._pause();
  resolve({ ok: true, blob: async () => ({}) });
  await loading;
  assert.equal(player._clipAudio.plays, 0);
  assert.equal(player._clipReady, false);
  let retried = false;
  player._playFromSeg = () => { retried = true; };
  player.togglePlay();
  assert.equal(retried, true);
});

test('same-position seek does not wait for a seeked event that may never arrive', async () => {
  const { player, audio } = await setup();
  audio.currentTime = 4;
  let completed = 0;
  player._seekAndPlay(4, () => completed++);
  assert.equal(completed, 1);
  assert.equal(player._pendingSeek, null);
});

test('seek waits for metadata and cancels pending listeners on pause', async () => {
  const { player, audio } = await setup();
  audio.readyState = 0;
  let completed = false;
  player._seekAndPlay(4, () => { completed = true; });
  assert.equal(audio.currentTime, 0);
  player._pause();
  audio.dispatch('loadedmetadata');
  audio.dispatch('seeked');
  assert.equal(completed, false);
  assert.equal(audio.currentTime, 0);
});

test('switch out of repeat mode continues at original file time', async () => {
  const { player, audio } = await setup();
  player.playing = true;
  await player._playClip(1);
  player.currentTime = 4.2;
  player.toggleRepeatMode();
  assert.equal(player.repeatMode, false);
  assert.equal(player._clipActive, false);
  assert.equal(audio.currentTime, 4.2);
  audio.dispatch('seeked');
  assert.equal(audio.paused, false);
});

test('local retranscription sends POST after cache deletion', async () => {
  const { player, calls } = await setup();
  let polled = false;
  player.pollTranscribe = () => { polled = true; };
  await player.reTranscribe();
  const requests = calls.filter(c => c.url.includes('transcribe'));
  assert.equal(requests[0].options.method, 'DELETE');
  assert.equal(requests[1].options.method, 'POST');
  assert.equal(polled, true);
  assert.equal(player.currentSegIdx, 0);
});

test('clip loading error is visible and stops playback instead of silently reverting', async () => {
  const { player, context } = await setup();
  context.fetch = async () => ({ ok: false, text: async () => 'Missing sentence cache' });
  player.playing = true;
  await player._playClip(0);
  assert.equal(player.playing, false);
  assert.match(player.playbackError, /Missing sentence cache/);
  assert.equal(player._clipReady, false);
});

test('natural EOF advances after configured gap with no boundary timer', async () => {
  const { player, timers } = await setup();
  player.playing = true;
  player.repeatCount = 1;
  await player._playClip(0);
  assert.equal(timers.size, 0); // No estimated "stop at end" timer.
  player._clipAudio.ended = true;
  player._clipAudio.dispatch('ended');
  const gap = [...timers.values()][0];
  assert.equal(gap.ms, 1200);
  let next;
  player._playFromSeg = (idx, repeat, time) => { next = { idx, repeat, time }; };
  gap.handler();
  assert.deepEqual(next, { idx: 1, repeat: 1, time: 3.1 });
});

test('empty segment list and stale seek events do not start playback', async () => {
  const { player, audio } = await setup();
  let done = false;
  player._seekAndPlay(4, () => { done = true; });
  audio.currentTime = 2;
  audio.dispatch('seeked');
  assert.equal(done, false);
  audio.currentTime = 4;
  audio.dispatch('seeked');
  assert.equal(done, true);
  player.segments = [];
  player.playing = false;
  player.prevSegment();
  player.nextSegment();
  assert.equal(player.playing, false);
});

test('sort persists after API reload and new browser session', async () => {
  const storage = new Map();
  const { player, context } = await setup(storage);
  const entries = [{ type: 'local', name: 'Zebra.mp3' }, { type: 'local', name: 'Alpha.mp3' }];
  context.fetch = async () => ({ ok: true, json: async () => entries });
  player.setLibrarySort('asc');
  await player.loadLibrary();
  assert.deepEqual(Array.from(player.filteredLibraryItems, e => e.name), ['Alpha.mp3', 'Zebra.mp3']);
  const restarted = await setup(storage);
  assert.equal(restarted.player.librarySort, 'asc');
  restarted.player.libraryItems = entries;
  assert.equal(restarted.player.filteredLibraryItems[0].name, 'Alpha.mp3');
});

test('collapsed folder tree and direct folder listing avoid giant flattened list', async () => {
  const { player } = await setup();
  player.libraryFolders = ['BBC', 'BBC/2026', 'BBC/2026/November', 'Other'];
  player.libraryItems = [
    { type: 'local', name: 'a.mp3', library_folder: 'BBC/2026' },
    { type: 'local', name: 'b.mp3', library_folder: 'Other' },
  ];
  assert.deepEqual(Array.from(player.folderTreeRows, f => f.path), ['BBC', 'Other']);
  player.toggleFolder('BBC');
  assert.deepEqual(Array.from(player.folderTreeRows, f => f.path), ['BBC', 'BBC/2026', 'Other']);
  player.selectLibraryFolder('BBC/2026');
  assert.equal(player.visibleLibraryItems.length, 1);
  assert.equal(player.visibleLibraryItems[0].name, 'a.mp3');
});

test('pagination, search and file keys keep large NAS lists bounded and distinct', async () => {
  const { player } = await setup();
  player.libraryItems = Array.from({ length: 101 }, (_, i) => ({ type: 'nas', name: `Lesson ${i}.mp3`, nas_idx: i % 2, path: `/lesson-${i}.mp3` }));
  assert.equal(player.libraryPageCount, 5);
  assert.equal(player.pagedLibraryItems.length, 25);
  player.setLibraryPage(5);
  assert.equal(player.pagedLibraryItems.length, 1);
  player.librarySearch = 'Lesson 100';
  player.resetLibraryPage();
  assert.equal(player.visibleLibraryItems.length, 1);
  assert.notEqual(player.fileKey({ type: 'nas', nas_idx: 0, path: '/same.mp3' }), player.fileKey({ type: 'nas', nas_idx: 1, path: '/same.mp3' }));
});

test('scroll saved before tab hide and restored when returning', async () => {
  const { player, context } = await setup();
  const elements = { 'library-scroll': { scrollTop: 312 }, 'archive-scroll': { scrollTop: 48 } };
  context.document.getElementById = name => elements[name] || null;
  player.switchTab('settings');
  elements['library-scroll'].scrollTop = 0;
  player.switchTab('files');
  assert.equal(elements['library-scroll'].scrollTop, 312);
});

test('file drag sends only metadata IDs, not paths to move audio on disk', async () => {
  const { player, context, calls } = await setup();
  player.libraryItems = [{ type: 'nas', nas_idx: 1, path: '/some.mp3', name: 'some.mp3' }];
  let payload;
  player.dragLibraryFile({ dataTransfer: { setData: (type, data) => { payload = data; } } }, player.libraryItems[0]);
  const requested = [];
  context.fetch = async (url, options) => {
    requested.push({ url, options });
    return { ok: true, json: async () => url === '/api/library' ? player.libraryItems : { status: 'moved' } };
  };
  await player.dropLibraryItems({ dataTransfer: { getData: () => payload } }, 'BBC');
  const request = requested.find(c => c.url === '/api/library/move');
  assert.equal(JSON.parse(request.options.body).folder, 'BBC');
  assert.equal(JSON.parse(request.options.body).entries[0].nas_idx, 1);
  assert.equal(player.libraryError, '');
});

test('main file list excludes categorized files and restores them when classification is removed', async () => {
  const { player } = await setup();
  player.libraryItems = [
    { type: 'local', name: 'new.mp3' },
    { type: 'local', name: 'filed.mp3', library_folder: 'BBC/2026' },
    { type: 'local', name: 'returned.mp3', library_folder: '' },
  ];
  assert.equal(player.libraryFolder, '');
  assert.equal(player.visibleLibraryItems.length, 2);
  assert.equal(player.unfiledLibraryCount, 2);
  player.selectLibraryFolder('BBC/2026');
  assert.equal(player.visibleLibraryItems[0].name, 'filed.mp3');
  player.libraryItems[1].library_folder = '';
  player.selectLibraryFolder('');
  assert.equal(player.visibleLibraryItems.length, 3);
  assert.equal(player.unfiledLibraryCount, 3);
});

test('old all-files browser preference migrates to the single main node', async () => {
  const storage = new Map([['listener.library-view.v1', JSON.stringify({ libraryFolder: '*', librarySort: 'desc' })]]);
  const { player } = await setup(storage);
  assert.equal(player.libraryFolder, '');
  assert.equal(player.librarySort, 'desc');
  player.selectLibraryFolder('*');
  assert.equal(player.libraryFolder, '');
});

async function intensiveSetup() {
  const result = await setup();
  result.player.segments = [
    { id: 0, start: 1, end: 3, text: "I'm learning English every single day." },
    { id: 1, start: 4, end: 6, text: 'This is the next sentence.' },
  ];
  result.player.toggleIntensiveMode();
  return result;
}

function finishClip(player) {
  player._clipAudio.ended = true;
  player._clipAudio.dispatch('ended');
}

async function flushClip() { for (let i = 0; i < 8; i++) await Promise.resolve(); }

async function fireGap(timers) {
  const [id, timer] = [...timers.entries()][0];
  timers.delete(id);
  timer.handler();
  await flushClip();
}

test('intensive default blind repeat then cloze waits then full then next sentence', async () => {
  const { player, timers } = await intensiveSetup();
  player.startListeningRound(0);
  await flushClip();
  assert.equal(player._clipAudio.playbackRate, 1);
  assert.equal(player._clipSpeed, 0.8);
  for (let repeat = 2; repeat <= 3; repeat++) {
    finishClip(player);
    await fireGap(timers);
    assert.equal(player.listeningRepeat, repeat);
    assert.equal(player.listeningRoundIdx, 0);
  }
  finishClip(player);
  await fireGap(timers);
  assert.equal(player.listeningRoundIdx, 1);
  assert.equal(player._clipAudio.playbackRate, 1);
  finishClip(player);
  assert.equal(player.listeningStatus, 'exercise');
  assert.equal(player.playing, false);
  assert.equal(timers.size, 0);
  player.nextListeningRound();
  await flushClip();
  assert.equal(player.listeningRoundIdx, 2);
  finishClip(player);
  assert.equal([...timers.values()][0].ms, 4000);
  await fireGap(timers);
  assert.equal(player.currentSegIdx, 1);
  assert.equal(player.listeningRoundIdx, 0);
  assert.equal(player._clipAudio.playbackRate, 1);
  assert.equal(player._clipSpeed, 0.8);
});

test('manual mode and final sentence stop without looping or escaping to ordinary autoplay', async () => {
  const { player, timers } = await intensiveSetup();
  player.listeningPlan = { rounds: [{ mode: 'full', speed: 1.3, repeats: 1 }], auto_next: false, difficulty: 'easy', sentence_pause: 0 };
  player.startListeningRound(0);
  await flushClip();
  finishClip(player);
  assert.equal(player.listeningStatus, 'sentence-done');
  assert.equal(player.playing, false);
  assert.equal(timers.size, 0);
  player.togglePlay();
  await flushClip();
  assert.equal(player.currentSegIdx, 1);
  finishClip(player);
  assert.equal(player.listeningStatus, 'finished');
  assert.equal(player.playing, false);
});

test('pause during a repeat gap retains pending position and stale timer cannot advance', async () => {
  const { player, timers } = await intensiveSetup();
  player.startListeningRound(0);
  await flushClip();
  finishClip(player);
  const stale = [...timers.values()][0].handler;
  player.togglePlay();
  assert.equal(player.playing, false);
  stale();
  assert.equal(player.listeningRepeat, 1);
  player.togglePlay();
  await flushClip();
  assert.equal(player.listeningRepeat, 2);
});

test('cloze is deterministic, preserves punctuation and normalizes apostrophes while typing keeps playing', async () => {
  const { player } = await intensiveSetup();
  player.listeningPlan.difficulty = 'hard';
  player.startListeningRound(1);
  await flushClip();
  const original = player.clozeTokens.map(t => t.raw).join(' ');
  assert.equal(original, player.currentSegment.text);
  const blanks = player.clozeTokens.filter(t => t.blank);
  assert.ok(blanks.length > 0);
  const positions = blanks.map(t => t.idx).join(',');
  player.prepareCloze();
  assert.equal(player.clozeTokens.filter(t => t.blank).map(t => t.idx).join(','), positions);
  player.focusCloze(player.clozeBlanks[0].idx);
  assert.equal(player.playing, true);
  assert.equal(player._clipAudio.paused, false);
  for (const token of player.clozeTokens.filter(t => t.blank)) player.editCloze(token.idx, token.text.toUpperCase().replace("'", '’'));
  assert.equal(player.playing, true);
  player.checkCloze();
  assert.equal(player.playing, false);
  assert.ok(player.clozeTokens.filter(t => t.blank).every(t => t.result === 'correct'));
  assert.equal(player.normalizeCloze(' I’M '), "i'm");
});

test('focus, typing, Space and Enter navigation preserve audio and repeat-gap scheduling', async () => {
  const { player, timers } = await intensiveSetup();
  player.listeningPlan.rounds[1].repeats = 2;
  player.startListeningRound(1);
  await flushClip();
  const [first, second] = player.clozeBlanks;
  const token = player._seekToken;
  player.focusCloze(first.idx);
  player.editCloze(first.idx, first.text);
  player.spaceCloze({ key: ' ', preventDefault() {} }, first.idx);
  assert.equal(player.currentClozeIdx, second.idx);
  player.focusCloze(first.idx);
  player.enterCloze(first.idx);
  assert.equal(player.currentClozeIdx, second.idx);
  player.moveClozeFocus(-1);
  assert.equal(player.currentClozeIdx, first.idx);
  assert.equal(player.playing, true);
  assert.equal(player._clipAudio.paused, false);
  assert.equal(player._seekToken, token);

  finishClip(player);
  assert.equal(timers.size, 1);
  player.focusCloze(first.idx);
  player.editCloze(first.idx, first.text.toUpperCase());
  player.moveClozeFocus(1);
  assert.equal(timers.size, 1);
  assert.equal(player.playing, true);
  await fireGap(timers);
  assert.equal(player.listeningRepeat, 2);
  assert.equal(player.clozeTokens[first.idx].answer, first.text.toUpperCase());
  finishClip(player);
  assert.equal(player.listeningStatus, 'exercise');
  assert.equal(player.playing, false);
  assert.equal(timers.size, 0);
});

test('cloze hints and reveal do not fabricate a score or replace learner answers', async () => {
  const { player } = await intensiveSetup();
  player.startListeningRound(1);
  await flushClip();
  player.hintCloze();
  assert.ok(player.clozeFeedback.length);
  assert.equal(player.playing, false);
  assert.ok(player.clozeTokens.filter(t => t.blank).every(t => t.answer === ''));
  player.revealListeningText();
  assert.equal(player.listeningReveal, true);
  player.checkCloze();
  assert.ok(player.clozeTokens.filter(t => t.blank).every(t => t.result === 'wrong'));
});

test('switch sentence invalidates pending repeat and exit preserves ordinary repeat preference and rate', async () => {
  const { player, timers, audio } = await intensiveSetup();
  audio.playbackRate = 1.1;
  player.startListeningRound(0);
  await flushClip();
  finishClip(player);
  const stale = [...timers.values()][0].handler;
  player.nextSegment();
  await flushClip();
  stale();
  assert.equal(player.currentSegIdx, 1);
  assert.equal(player.listeningRepeat, 1);
  player.exitIntensiveMode();
  assert.equal(player.intensiveMode, false);
  assert.equal(player.repeatMode, true);
  assert.equal(audio.playbackRate, 1.1);
});

test('plan editor draft changes cancel safely, enforces bounds and saves via independent endpoint', async () => {
  const { player, context } = await intensiveSetup();
  player.openListeningPlan();
  player.adjustListeningRound(0, 'speed', -10);
  assert.equal(player.listeningDraft.rounds[0].speed, 0.5);
  assert.equal(player.listeningPlan.rounds[0].speed, 0.8);
  player.listeningDraft.rounds = [];
  await player.saveListeningPlan();
  assert.ok(player.listeningPlanError);
  player.resetListeningDraft();
  context.fetch = async (url, options) => {
    assert.equal(url, '/api/listening/plan');
    assert.equal(options.method, 'PUT');
    return { ok: true, json: async () => JSON.parse(options.body) };
  };
  await player.saveListeningPlan();
  assert.equal(player.listeningPlanOpen, false);
  assert.equal(player.listeningPlanError, '');
  assert.equal(player.listeningRoundIdx, 0);
});

test('Hi long sentence keeps every word and punctuation in one visual unit per word', async () => {
  const { player } = await intensiveSetup();
  const text = "Hi, Becca. Hi, Phil. Becca, I've got a question for you. What's the last plastic thing you had in your hands? Well, I just did my make -up, so probably a make -up brush.";
  player.segments[0].text = text;
  player.prepareCloze();
  assert.equal(player.clozeTokens.length, text.split(/\s+/).length);
  assert.equal(player.clozeTokens.map(t => t.raw).join(' '), text);
  assert.equal(player.clozeTokens[0].text, 'Hi');
  assert.equal(player.clozeTokens[0].suffix, ',');
  assert.ok(player.clozeTokens.filter(t => !t.blank).length > player.clozeBlanks.length);
  assert.deepEqual(Array.from(player.clozeBlanks, t => t.blankNumber), Array.from({ length: player.clozeBlanks.length }, (_, i) => i + 1));
  assert.ok(player.clozeBlanks.every(t => /^[A-Za-z]/.test(t.text)));
});

test('server rendered speed is in request/cache key and browser stays at normal playbackRate', async () => {
  const { player, context } = await intensiveSetup();
  const endpoints = [];
  context.fetch = async url => {
    endpoints.push(url);
    return { ok: true, blob: async () => ({}) };
  };
  player.startListeningRound(0);
  await flushClip();
  assert.ok(endpoints[0].includes('speed=0.8&high_quality=true'));
  assert.equal(player._clipAudio.playbackRate, 1);
  player._clipAudio.duration = 2.5;
  player._clipAudio.currentTime = 1;
  player._clipAudio.dispatch('timeupdate');
  assert.equal(player.currentTime, player._clipStart + 0.8);
  assert.ok(Math.abs(player.listeningClipTime - 1) < 1e-8);
  player.seekListeningClip({ target: { value: 2 } });
  assert.equal(player.currentTime, player._clipStart + 1.6);
  player.startListeningRound(2);
  await flushClip();
  assert.ok(endpoints[1].includes('speed=1&high_quality=true'));
});

test('per-blank reveal retains learner input; keyboard enter selects next blank and final checks', async () => {
  const { player } = await intensiveSetup();
  player.prepareCloze();
  const first = player.clozeBlanks[0];
  player.editCloze(first.idx, 'my attempt');
  player.showClozeAnswers();
  assert.equal(first.answer, 'my attempt');
  assert.equal(player.clozeAnswersShown, true);
  player.enterCloze(first.idx);
  if (player.clozeBlanks.length > 1) assert.equal(player.currentClozeIdx, player.clozeBlanks[1].idx);
  player.enterCloze(player.clozeBlanks.at(-1).idx);
  assert.equal(player.clozeChecked, true);
  player.clearClozeAnswers();
  assert.ok(player.clozeBlanks.every(t => !t.answer && !t.result));
  assert.equal(player.clozeAnswersShown, false);
});

test('inline blank widths follow original word lengths and never grow while typing', async () => {
  const { player } = await intensiveSetup();
  const short = { text: 'a', answer: '' };
  const long = { text: 'commuters', answer: '' };
  assert.equal(player.clozeWordWidth(short), 4);
  assert.ok(player.clozeWordWidth(long) > player.clozeWordWidth(short));
  const width = player.clozeWordWidth(long);
  long.answer = 'anextremelylongattempt';
  assert.equal(player.clozeWordWidth(long), width);
});

test('all difficulty blanks every word and number while preserving punctuation and one blank per contraction', async () => {
  const { player } = await intensiveSetup();
  const text = '“Hi,” I’m learning well-known phrases in 2026 — every day!';
  player.currentSegment.text = text;
  player.listeningPlan.difficulty = 'all';
  player.validateListeningPlan(player.listeningPlan);
  player.prepareCloze();
  assert.equal(player.clozeTokens.map(t => t.raw).join(' '), text);
  assert.ok(player.clozeTokens.filter(t => t.word).every(t => t.blank));
  assert.equal(player.clozeBlanks.length, 9);
  assert.equal(player.clozeTokens.find(t => t.raw === '—').blank, false);
  assert.equal(player.clozeTokens[0].prefix, '“');
  assert.equal(player.clozeTokens[0].suffix, ',”');
  assert.ok(player.clozeBlanks.some(t => t.text === 'I’m'));
  assert.ok(player.clozeBlanks.some(t => t.text === 'well-known'));
  assert.ok(player.clozeBlanks.some(t => t.text === '2026'));
  const gaps = player.clozeBlanks.map(t => t.idx).join(',');
  player.prepareCloze();
  assert.equal(player.clozeBlanks.map(t => t.idx).join(','), gaps);
  for (const token of player.clozeBlanks) player.editCloze(token.idx, token.text);
  player.checkCloze();
  assert.ok(player.clozeBlanks.every(t => t.result === 'correct'));
  player.showClozeAnswers();
  assert.ok(player.clozeBlanks.every(t => t.answer === t.text));
});

test('all difficulty handles single-word and punctuation-only sentences safely', async () => {
  const { player } = await intensiveSetup();
  player.listeningPlan.difficulty = 'all';
  for (const text of ['Hi!', '2026.']) {
    player.currentSegment.text = text;
    player.prepareCloze();
    assert.equal(player.clozeBlanks.length, 1);
  }
  for (const text of ['', '… — !']) {
    player.currentSegment.text = text;
    player.prepareCloze();
    assert.equal(player.clozeBlanks.length, 0);
    assert.equal(player.currentClozeIdx, -1);
  }
});

test('Space completes a filled blank without inserting whitespace; last/empty/repeated keys do not advance', async () => {
  const { player } = await intensiveSetup();
  player.prepareCloze();
  const first = player.clozeBlanks[0];
  const last = player.clozeBlanks.at(-1);
  let prevented = 0;
  const event = { key: ' ', preventDefault: () => prevented++ };
  player.currentClozeIdx = first.idx;
  player.spaceCloze(event, first.idx);
  assert.equal(player.currentClozeIdx, first.idx);
  player.editCloze(first.idx, first.text);
  player.spaceCloze(event, first.idx);
  assert.equal(player.currentClozeIdx, player.clozeBlanks[1].idx);
  assert.equal(first.answer, first.text);
  player.editCloze(last.idx, last.text);
  player.spaceCloze(event, last.idx);
  assert.equal(player.currentClozeIdx, last.idx);
  assert.equal(player.clozeChecked, false);
  player.currentClozeIdx = first.idx;
  player.spaceCloze({ ...event, repeat: true }, first.idx);
  assert.equal(player.currentClozeIdx, first.idx);
  const before = prevented;
  for (const extra of [{ isComposing: true }, { ctrlKey: true }, { key: 'Tab' }]) player.spaceCloze({ ...event, ...extra }, first.idx);
  assert.equal(prevented, before);
});

test('folder queue submits unfiltered folder scope and shows skipped/duplicate counts', async () => {
  const { player, context } = await setup();
  player.libraryFolder = 'BBC';
  player.batchIncludeChildren = true;
  player.librarySearch = 'only one visible';
  const requests = [];
  context.fetch = async (url, options) => {
    requests.push({ url, options });
    return { ok: true, json: async () => url === '/api/jobs/folder'
      ? { submitted: 2, skipped: 3, duplicates: 1 }
      : { jobs: [], active: [], counts: { queued: 2 }, total: 2 } };
  };
  await player.submitFolderTranscription();
  assert.deepEqual(JSON.parse(requests[0].options.body), { folder: 'BBC', include_children: true });
  assert.equal(player.jobsReportOpen, true);
  assert.equal(player.jobsActiveCount, 2);
  assert.ok(player.jobsNotice.includes('2'));
});

test('task report maps active statuses and survives page-independent reload', async () => {
  const { player, context } = await setup();
  context.fetch = async () => ({ ok: true, json: async () => ({ jobs: [],
    active: [{ id: '1', type: 'local', name: 'a.wav', status: 'processing' },
      { id: '2', type: 'nas', path: '/b.mp3', status: 'queued' }],
    counts: { queued: 1, processing: 1 }, total: 2 }) });
  await player.loadJobs();
  assert.equal(player.jobsActiveCount, 2);
  assert.equal(player.transcribingFiles['a.wav'], true);
  assert.equal(player.transcribingFiles['/b.mp3'], true);
  assert.equal(player.jobStatusLabel('queued'), '等待中');
});

test('normal speed changes full playback without seeking and persists independent of intensive plan', async () => {
  const storage = new Map();
  const { player, audio } = await setup(storage);
  player.repeatMode = false;
  audio.currentTime = 12.3;
  player.playing = true;
  player.setNormalSpeed(0.75);
  assert.equal(audio.currentTime, 12.3);
  assert.equal(audio.playbackRate, 0.75);
  assert.equal(audio.defaultPlaybackRate, 0.75);
  assert.equal(audio.preservesPitch, true);
  assert.equal(player.listeningPlan.rounds[0].speed, 0.8);
  const reloaded = await setup(storage);
  assert.equal(reloaded.player.normalSpeed, 0.75);
  assert.equal(reloaded.audio.playbackRate, 0.75);
  player.setNormalSpeed(100);
  player.setNormalSpeed(NaN);
  assert.equal(player.normalSpeed, 0.75);
});

test('normal playback starts at 1x and ignores legacy 0.5 preference once', async () => {
  for (const storage of [new Map(), new Map([['listener.normal-speed.v1', '0.5']]),
    new Map([['listener.normal-speed.v2', 'invalid']])]) {
    const { player, audio } = await setup(storage);
    assert.equal(player.normalSpeed, 1);
    assert.equal(audio.playbackRate, 1);
    assert.equal(audio.defaultPlaybackRate, 1);
    assert.equal(player.listeningPlan.rounds[0].speed, 0.8);
  }
  const storage = new Map([['listener.normal-speed.v1', '0.5']]);
  const { player } = await setup(storage);
  player.setNormalSpeed(0.8);
  const reopened = await setup(storage);
  assert.equal(reopened.player.normalSpeed, 0.8);
  assert.equal(storage.get('listener.normal-speed.v2'), '0.8');
});

test('normal repeat uses server tempo once, changes current clip and keeps repeat counter', async () => {
  const { player, context, audio } = await setup();
  const requests = [];
  context.fetch = async url => {
    requests.push(url);
    return { ok: true, blob: async () => ({}) };
  };
  player.currentRepeat = 2;
  player.playing = true;
  await player._playClip(0);
  player.setNormalSpeed(0.8);
  await flushClip();
  assert.equal(player.currentRepeat, 2);
  assert.equal(player._clipSpeed, 0.8);
  assert.equal(player._clipAudio.playbackRate, 1);
  assert.equal(audio.playbackRate, 0.8);
  assert.ok(requests.at(-1).includes('speed=0.8&high_quality=true'));
  player._pause();
  player.setNormalSpeed(0.6);
  player.togglePlay();
  await flushClip();
  assert.equal(player.currentRepeat, 2);
  assert.equal(player._clipSpeed, 0.6);
});

test('normal speed update during repeat gap retains scheduled next repeat', async () => {
  const { player, timers } = await setup();
  player.playing = true;
  await player._playClip(0);
  finishClip(player);
  const gap = [...timers.values()][0];
  player.setNormalSpeed(1.2);
  assert.equal(timers.size, 1);
  assert.equal([...timers.values()][0], gap);
  await fireGap(timers);
  assert.equal(player.currentRepeat, 2);
  assert.equal(player._clipSpeed, 1.2);
});

test('intensive uses its own speed and exiting restores normal speed', async () => {
  const { player, audio } = await intensiveSetup();
  player.setNormalSpeed(1.25);
  player.startListeningRound(0);
  await flushClip();
  assert.equal(player._clipSpeed, 0.8);
  assert.equal(player._clipAudio.playbackRate, 1);
  player.exitIntensiveMode();
  assert.equal(audio.playbackRate, 1.25);
});

test('copy copies exact raw sentence without changing playback or selected sentence', async () => {
  const { player, context, timers } = await setup();
  player.segments[1].text = 'Hello, this is the full original sentence.';
  const copied = [];
  context.navigator.clipboard = { writeText: async text => copied.push(text) };
  player.playing = true;
  player.currentSegIdx = 0;
  await player.copySegmentText(1);
  assert.deepEqual(copied, [player.segments[1].text]);
  assert.equal(player.currentSegIdx, 0);
  assert.equal(player.playing, true);
  assert.equal(player.copiedSegmentIdx, 1);
  assert.equal(player.copyFailed, false);
  [...timers.values()][0].handler();
  assert.equal(player.copiedSegmentIdx, -1);
});

test('copy fallback cleans up on HTTP, permission denial and failed copy', async () => {
  const { player, context } = await setup();
  player.segments[0].text = 'First sentence.';
  player.segments[1].text = 'Second sentence.';
  let removed = 0, appended = 0, selected = 0;
  const textarea = { value: '', style: {}, setAttribute() {}, focus() {}, select() { selected++; }, setSelectionRange() {}, remove() { removed++; } };
  context.document.createElement = () => textarea;
  context.document.body = { appendChild() { appended++; } };
  context.document.execCommand = command => command === 'copy';
  await player.copySegmentText(0);
  assert.equal(textarea.value, player.segments[0].text);
  assert.equal(appended, 1);
  assert.equal(selected, 1);
  assert.equal(removed, 1);
  assert.equal(player.copyFailed, false);
  context.navigator.clipboard = { writeText: async () => { throw new Error('Permission denied'); } };
  await player.copySegmentText(1);
  assert.equal(removed, 2);
  assert.equal(player.copiedSegmentIdx, 1);
  context.document.execCommand = () => false;
  await player.copySegmentText(0);
  assert.equal(removed, 3);
  assert.equal(player.copyFailed, true);
  assert.equal(player.copiedSegmentIdx, -1);
});

test('stale clipboard promise cannot show success after closing the file', async () => {
  const { player, context } = await setup();
  player.segments[0].text = 'A sentence to copy.';
  let resolve;
  context.navigator.clipboard = { writeText: () => new Promise(done => { resolve = done; }) };
  const pending = player.copySegmentText(0);
  player._stopAll();
  resolve();
  await pending;
  assert.equal(player.copiedSegmentIdx, -1);
  assert.equal(player.copyMessage, '');
});

function openFakeNormal(player, audio, name = 'example.mp3', duration = 100) {
  player.currentFile = name;
  player._currentNasIdx = null;
  player.beginNormalFile();
  audio.duration = duration;
  audio.dispatch('loadedmetadata');
}

test('normal position persists on pause and restores exact time and highlight without autoplay', async () => {
  const storage = new Map();
  const first = await setup(storage);
  first.player.repeatMode = false;
  openFakeNormal(first.player, first.audio);
  first.audio.currentTime = 3.5;
  first.player.playing = true;
  first.audio.dispatch('timeupdate');
  first.player._pause();
  const second = await setup(storage);
  openFakeNormal(second.player, second.audio);
  assert.equal(second.audio.currentTime, 3.5);
  assert.equal(second.player.currentTime, 3.5);
  assert.equal(second.player.currentSegIdx, 1);
  assert.equal(second.player.playing, false);
  assert.equal(second.audio.paused, true);
});

test('switching files saves old progress before replacing identity and metadata loading never overwrites bookmarks', async () => {
  const storage = new Map();
  const { player, audio } = await setup(storage);
  openFakeNormal(player, audio, 'a.mp3');
  audio.currentTime = 42;
  player.prepareNormalFile();
  player.currentFile = 'b.mp3';
  player.beginNormalFile();
  audio.currentTime = 0;
  player._pause();
  assert.equal(JSON.parse(storage.get('listener.normal-positions.v1'))[JSON.stringify(['local', 'a.mp3'])].time, 42);
  assert.equal(JSON.parse(storage.get('listener.normal-positions.v1'))[JSON.stringify(['local', 'b.mp3'])], undefined);
  audio.dispatch('loadedmetadata');
  player.prepareNormalFile();
  openFakeNormal(player, audio, 'a.mp3');
  assert.equal(audio.currentTime, 42);
});

test('NAS and local same basename plus different NAS paths have independent positions', async () => {
  const { player, audio } = await setup();
  openFakeNormal(player, audio, 'same.mp3');
  const localKey = player.normalFileKey();
  player.prepareNormalFile();
  player.settings.nas_list = [{ url: 'http://nas', username: 'user' }];
  player._currentNasIdx = 0;
  player._currentNasPath = '/one/same.mp3';
  const nasKey = player.normalFileKey();
  player._currentNasPath = '/two/same.mp3';
  assert.notEqual(player.normalFileKey(), nasKey);
  assert.notEqual(nasKey, localKey);
});

test('intensive practice cannot overwrite ordinary progress; exit restores ordinary bookmark', async () => {
  const storage = new Map();
  const { player, audio } = await setup(storage);
  openFakeNormal(player, audio);
  audio.currentTime = 3.4;
  player.toggleIntensiveMode();
  player.currentTime = 80;
  player.saveNormalPosition(true);
  player._pause();
  player.exitIntensiveMode();
  assert.equal(audio.currentTime, 3.4);
  assert.equal(player.currentTime, 3.4);
  assert.equal(player.currentSegIdx, 1);
  assert.equal(JSON.parse(storage.get('listener.normal-positions.v1'))[player.normalFileKey()].time, 3.4);
});

test('finished file and substantially changed audio duration reset bookmark safely', async () => {
  const storage = new Map();
  const { player, audio } = await setup(storage);
  openFakeNormal(player, audio);
  audio.currentTime = 100;
  player.saveNormalPosition(true, true);
  player.beginNormalFile();
  player.restoreNormalPosition();
  assert.equal(audio.currentTime, 0);
  audio.currentTime = 50;
  player.saveNormalPosition(true);
  player.beginNormalFile();
  audio.duration = 20;
  player.restoreNormalPosition();
  assert.equal(audio.currentTime, 0);
});

test('repeat bookmark stores original audio time after tempo mapping and close saves before clearing identity', async () => {
  const storage = new Map();
  const { player, audio } = await setup(storage);
  openFakeNormal(player, audio);
  player._clipActive = true;
  player._clipStart = 30;
  player._clipSpeed = 0.8;
  player._clipAudio.currentTime = 5;
  player.playing = true;
  player._clipAudio.dispatch('timeupdate');
  player.closePlayer();
  const saved = JSON.parse(storage.get('listener.normal-positions.v1'))[JSON.stringify(['local', 'example.mp3'])];
  assert.equal(saved.time, 34);
  assert.equal(player.currentFile, '');
});

test('delete task uses DELETE after confirmation and refuses active task in UI', async () => {
  const { player, context } = await setup();
  const requests = [];
  context.confirm = () => true;
  context.fetch = async (url, options) => {
    requests.push({ url, options });
    return { ok: true, json: async () => ({ jobs: [], active: [], counts: {}, total: 0 }) };
  };
  await player.deleteJob({ id: 'queued-id', name: 'one.wav', status: 'queued' });
  assert.equal(requests[0].url, '/api/jobs/queued-id');
  assert.equal(requests[0].options.method, 'DELETE');
  assert.ok(player.jobsNotice.includes('未删除'));
  const count = requests.length;
  await player.deleteJob({ id: 'processing-id', name: 'running.wav', status: 'processing' });
  assert.equal(requests.length, count);
});

test('normal bookmark handles corrupt or blocked storage without preventing playback', async () => {
  const storage = new Map([['listener.normal-positions.v1', '{corrupt']]);
  const { player, audio, context } = await setup(storage);
  openFakeNormal(player, audio);
  assert.equal(audio.currentTime, 0);
  context.localStorage.getItem = () => { throw new Error('Storage blocked'); };
  context.localStorage.setItem = () => { throw new Error('Storage blocked'); };
  audio.currentTime = 5;
  assert.doesNotThrow(() => player.saveNormalPosition(true));
  player.playing = false;
  player.repeatMode = false;
  player.togglePlay();
  assert.equal(player.playing, true);
});