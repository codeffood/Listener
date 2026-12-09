// Per-sentence learning state machine. EOF, not a boundary timer, ends audio.
function defaultListeningPlan() {
  return { rounds: [{ mode: 'blind', speed: 0.8, repeats: 3 },
    { mode: 'cloze', speed: 1, repeats: 1 }, { mode: 'full', speed: 1, repeats: 1 }],
  auto_next: true, difficulty: 'medium', sentence_pause: 4 };
}

function intensiveUI() {
  return {
    intensiveMode: false,
    listeningPlan: defaultListeningPlan(),
    listeningDraft: defaultListeningPlan(),
    listeningRoundIdx: 0,
    listeningRepeat: 1,
    listeningStatus: '', // gap | exercise | sentence-done | finished
    listeningPlanOpen: false,
    listeningPlanBusy: false,
    listeningPlanError: '',
    listeningNotice: '',
    listeningReveal: false,
    clozeTokens: [],
    clozeFeedback: '',
    clozeChecked: false,
    clozeAnswersShown: false,
    currentClozeIdx: -1,
    clozeDifficulty: null, // null inherits the existing shared plan's setting
    _listeningPending: null,
    _beforeIntensiveRepeat: false,

    async loadListeningPlan() {
      try {
        const response = await fetch('/api/listening/plan');
        if (!response.ok) throw new Error('无法加载播放计划，暂用默认计划');
        const plan = await response.json();
        // Do not accept an invalid server response as runnable playback state.
        this.validateListeningPlan(plan);
        this.listeningPlan = plan;
        this.listeningPlanError = '';
      } catch (error) { this.listeningPlanError = error.message; }
      try {
        const saved = localStorage.getItem('listener.cloze-difficulty.v1');
        if (['easy', 'medium', 'hard', 'all'].includes(saved)) this.clozeDifficulty = saved;
      } catch { /* Keep the current session usable without browser storage. */ }
    },

    validateListeningPlan(plan) {
      if (!plan || !Array.isArray(plan.rounds) || !plan.rounds.length || plan.rounds.length > 10
        || !plan.rounds.every(round => ['blind', 'cloze', 'full'].includes(round.mode)
          && Number.isFinite(round.speed) && round.speed >= 0.5 && round.speed <= 2
          && Number.isInteger(round.repeats) && round.repeats >= 1 && round.repeats <= 10)
        || typeof plan.auto_next !== 'boolean' || !['easy', 'medium', 'hard', 'all'].includes(plan.difficulty)
        || !Number.isFinite(plan.sentence_pause) || plan.sentence_pause < 0 || plan.sentence_pause > 30) {
        throw new Error('请检查计划：1–10 轮，速度 0.5–2.0 倍，重复 1–10 次，句间停顿 0–30 秒。');
      }
    },

    openListeningPlan() {
      if (this.playing) this._pause();
      this.listeningDraft = JSON.parse(JSON.stringify(this.listeningPlan));
      this.listeningPlanError = '';
      this.listeningPlanOpen = true;
    },

    addListeningRound() {
      if (this.listeningDraft.rounds.length < 10) {
        this.listeningDraft.rounds.push({ mode: 'full', speed: 1, repeats: 1 });
      }
    },

    removeListeningRound(idx) {
      if (this.listeningDraft.rounds.length > 1) this.listeningDraft.rounds.splice(idx, 1);
    },

    adjustListeningRound(idx, key, amount) {
      const round = this.listeningDraft.rounds[idx];
      const value = Number(round[key]) + amount;
      round[key] = key === 'speed' ? Math.round(Math.min(2, Math.max(0.5, value)) * 10) / 10
        : Math.min(10, Math.max(1, Math.round(value)));
    },

    resetListeningDraft() {
      const difficulty = this.listeningDraft.difficulty;
      this.listeningDraft = defaultListeningPlan();
      this.listeningDraft.difficulty = difficulty;
    },

    async saveListeningPlan() {
      if (this.listeningPlanBusy) return;
      this.listeningPlanBusy = true;
      this.listeningPlanError = '';
      try {
        this.validateListeningPlan(this.listeningDraft);
        const response = await fetch('/api/listening/plan', { method: 'PUT',
          headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(this.listeningDraft) });
        if (!response.ok) throw new Error(await response.text());
        const plan = await response.json();
        this.validateListeningPlan(plan);
        this.listeningPlan = plan;
        this.listeningPlanOpen = false;
        this.resetIntensiveSession();
        if (this.intensiveMode && this.activeListeningRound.mode === 'cloze') this.prepareCloze();
        this.listeningNotice = '计划已保存；当前句从第 1 轮重新开始。';
      } catch (error) { this.listeningPlanError = error.message; }
      finally { this.listeningPlanBusy = false; }
    },

    get activeListeningRound() {
      return this.listeningPlan.rounds[this.listeningRoundIdx] || this.listeningPlan.rounds[0];
    },

    listeningModeName(mode) { return { blind: '盲听', cloze: '挖空', full: '全文' }[mode] || ''; },

    get listeningClipDuration() {
      if (this._clipReady && Number.isFinite(this._clipAudio?.duration)) return this._clipAudio.duration;
      return Math.max(0, (this.currentSegment?.end || 0) - this._segStart(this.currentSegment)) / this.activeListeningRound.speed;
    },

    get listeningClipTime() {
      return this._clipActive && this._clipReady ? Math.min(this.listeningClipDuration, Math.max(0, (this.currentTime - this._clipStart) / this._clipSpeed)) : 0;
    },

    toggleIntensiveMode() {
      if (this.intensiveMode) { this.exitIntensiveMode(); return; }
      if (!this.segments.length) { this.playbackError = '请先对文件分句，再进入精听。'; return; }
      this._pause();
      this._beforeIntensiveRepeat = this.repeatMode;
      this.intensiveMode = true;
      this._normalProgressReady = false;
      this.resetIntensiveSession();
      if (this.activeListeningRound.mode === 'cloze') this.prepareCloze();
      this.listeningNotice = '';
    },

    exitIntensiveMode() {
      this._pause();
      this.intensiveMode = false;
      this.repeatMode = this._beforeIntensiveRepeat;
      this.resetIntensiveSession();
      this._clearClipCache();
      // Intensive practice does not replace the ordinary playback bookmark.
      this.beginNormalFile();
      this.restoreNormalPosition();
    },

    resetIntensiveSession() {
      this.listeningRoundIdx = 0;
      this.listeningRepeat = 1;
      this.listeningStatus = '';
      this._listeningPending = null;
      this.listeningNotice = '';
      this.listeningReveal = false;
      this.clozeTokens = [];
      this.clozeFeedback = '';
      this.clozeChecked = false;
      this.clozeAnswersShown = false;
      this.currentClozeIdx = -1;
      if (this.intensiveMode) this._clipReady = false;
    },

    startIntensiveSentence(idx) {
      if (!this.segments[idx]) return;
      this._pause();
      this.currentSegIdx = idx;
      this.resetIntensiveSession();
      this.startListeningRound(0);
    },

    startListeningRound(idx, repeat = 1) {
      if (!this.intensiveMode || !this.currentSegment || !this.listeningPlan.rounds[idx]) return;
      const changed = idx !== this.listeningRoundIdx;
      this._pause();
      this._listeningPending = null;
      this.listeningStatus = '';
      this.listeningRoundIdx = idx;
      this.listeningRepeat = repeat;
      this.listeningReveal = false;
      if (changed) { this.clozeTokens = []; this.clozeFeedback = ''; this.clozeChecked = false; this.clozeAnswersShown = false; this.currentClozeIdx = -1; }
      if (this.activeListeningRound.mode === 'cloze' && !this.clozeTokens.length) this.prepareCloze();
      this.playing = true;
      this.listeningNotice = '';
      this._playClip(this.currentSegIdx);
    },

    previousListeningRound() {
      this.startListeningRound(Math.max(0, this.listeningRoundIdx - 1));
    },

    nextListeningRound() {
      if (this.listeningRoundIdx + 1 < this.listeningPlan.rounds.length) this.startListeningRound(this.listeningRoundIdx + 1);
      else this.completeListeningSentence();
    },

    queueListening(target, delay) {
      this._listeningPending = target;
      this.listeningStatus = 'gap';
      const token = this._seekToken;
      this._repeatTimer = setTimeout(() => {
        this._repeatTimer = null;
        if (!this.playing || !this.intensiveMode || token !== this._seekToken) return;
        this.runListeningPending();
      }, Math.max(0, Number(delay) || 0) * 1000);
    },

    runListeningPending() {
      const pending = this._listeningPending;
      this._listeningPending = null;
      if (!pending) return;
      if (pending.sentence !== this.currentSegIdx) {
        this.startIntensiveSentence(pending.sentence);
      } else this.startListeningRound(pending.round, pending.repeat);
    },

    onIntensiveEnded() {
      if (!this.intensiveMode || !this.playing || this._repeatTimer || this.listeningStatus) return;
      const round = this.activeListeningRound;
      if (this.listeningRepeat < round.repeats) {
        this.queueListening({ sentence: this.currentSegIdx, round: this.listeningRoundIdx, repeat: this.listeningRepeat + 1 },
          this.settings.pause_between_repeats ?? 0.8);
      } else if (round.mode === 'cloze') {
        // Exercises are never discarded by an autoplay timer. The user checks
        // their work and chooses Continue/Skip; other rounds advance normally.
        this.playing = false;
        this.listeningStatus = 'exercise';
      } else if (this.listeningRoundIdx + 1 < this.listeningPlan.rounds.length) {
        this.queueListening({ sentence: this.currentSegIdx, round: this.listeningRoundIdx + 1, repeat: 1 },
          this.settings.pause_between_repeats ?? 0.8);
      } else this.completeListeningSentence();
    },

    completeListeningSentence() {
      this._pause();
      this._listeningPending = null;
      if (this.currentSegIdx + 1 >= this.segments.length) {
        this.listeningStatus = 'finished';
      } else if (!this.listeningPlan.auto_next) {
        this.listeningStatus = 'sentence-done';
      } else {
        this.playing = true;
        this.queueListening({ sentence: this.currentSegIdx + 1, round: 0, repeat: 1 }, this.listeningPlan.sentence_pause);
      }
    },

    toggleIntensivePlay() {
      if (this.playing) { this._pause(); return; }
      if (this._listeningPending) { this.runListeningPending(); return; }
      if (this.listeningStatus === 'sentence-done') { this.startIntensiveSentence(this.currentSegIdx + 1); return; }
      if (this.listeningStatus === 'finished') { this.startIntensiveSentence(this.currentSegIdx); return; }
      if (this.listeningStatus === 'exercise') {
        // Replay just this round, retaining the learner's answers.
        this.startListeningRound(this.listeningRoundIdx);
        return;
      }
      if (this._clipActive && this._clipReady && this._clipAudio.readyState >= 2 && !this._clipAudio.ended) {
        this.playing = true;
        this._startAudio(this._clipAudio);
      } else this.startListeningRound(this.listeningRoundIdx, this.listeningRepeat);
    },

    seekListeningClip(event) {
      if (!this._clipReady || !this.listeningClipDuration || this.listeningStatus) return;
      const value = Number(event.target.value);
      if (!Number.isFinite(value)) return;
      this._clipAudio.currentTime = Math.min(this.listeningClipDuration, Math.max(0, value));
      this.currentTime = this._clipStart + this._clipAudio.currentTime * this._clipSpeed;
    },

    normalizeCloze(value) {
      return String(value).normalize('NFKC').replace(/[’‘]/g, "'").toLocaleLowerCase().trim();
    },

    get activeClozeDifficulty() { return this.clozeDifficulty || this.listeningPlan.difficulty; },

    setClozeDifficulty(value) {
      if (!['easy', 'medium', 'hard', 'all'].includes(value) || value === this.activeClozeDifficulty) return;
      this.clozeDifficulty = value;
      try { localStorage.setItem('listener.cloze-difficulty.v1', value); } catch { /* Session only. */ }
      this.prepareCloze(true);
    },

    prepareCloze(preserveAnswers = false) {
      const text = this.currentSegment?.text || '';
      // One whitespace-delimited word = one visual unit. Prefix/suffix
      // punctuation stays attached and never becomes a separate input.
      const parts = (text.match(/\S+/gu) || []).map((raw, idx) => {
        const match = raw.match(/^([^\p{L}\p{N}]*)([\p{L}\p{N}]+(?:['’-][\p{L}\p{N}]+)*)(.*)$/u);
        return { idx, raw, prefix: match ? match[1] : '', text: match ? match[2] : raw,
          suffix: match ? match[3] : '', word: !!match };
      });
      const candidates = parts.filter(part => part.word && (this.activeClozeDifficulty === 'all' || /[A-Za-z]/.test(part.text)));
      const ratio = { easy: 0.2, medium: 0.4, hard: 0.65, all: 1 }[this.activeClozeDifficulty];
      const count = Math.max(1, Math.round(candidates.length * ratio));
      // Deterministic, evenly distributed blanks: repeat listening keeps the
      // same exercise, rather than randomly moving gaps as audio plays.
      const blankIndices = new Set();
      for (let i = 0; i < Math.min(count, candidates.length); i++) {
        blankIndices.add(candidates[Math.min(candidates.length - 1, Math.floor((i + 0.5) * candidates.length / count))].idx);
      }
      let blankNumber = 0;
      const previous = preserveAnswers ? this.clozeTokens : [];
      this.clozeTokens = parts.map(part => ({ ...part, blank: blankIndices.has(part.idx),
        blankNumber: blankIndices.has(part.idx) ? ++blankNumber : 0,
        answer: previous[part.idx]?.raw === part.raw ? previous[part.idx].answer : '', result: '', hinted: false }));
      this.clozeChecked = false;
      this.clozeFeedback = '';
      this.clozeAnswersShown = false;
      this.currentClozeIdx = this.clozeTokens.find(t => t.blank)?.idx ?? -1;
    },

    get clozeBlanks() { return this.clozeTokens.filter(token => token.blank); },

    get clozeCompletedCount() { return this.clozeBlanks.filter(token => token.answer.trim()).length; },

    clozeWordWidth(token) {
      // Stable word-sized lines: typing must not move following words or change
      // the exercise's line breaks. Narrow words stay narrow (a, I, to, etc.).
      return Math.min(28, Math.max(4, token.text.length + 1));
    },

    spaceCloze(event, idx) {
      // Keep Tab native. Space is a word-completion shortcut only; never
      // consume composition/modifier shortcuts or jump repeatedly when held.
      if (event.key !== ' ' || event.isComposing || event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
      event.preventDefault();
      if (event.repeat) return;
      const token = this.clozeTokens.find(t => t.idx === idx && t.blank);
      if (!token?.answer.trim()) return;
      this.currentClozeIdx = idx;
      if (this.clozeBlanks.at(-1)?.idx !== idx) this.moveClozeFocus(1);
    },

    focusCloze(idx) {
      this.currentClozeIdx = idx;
    },

    moveClozeFocus(direction) {
      const blanks = this.clozeBlanks;
      const position = blanks.findIndex(token => token.idx === this.currentClozeIdx);
      const next = Math.min(blanks.length - 1, Math.max(0, position + direction));
      if (next < 0) return;
      this.currentClozeIdx = blanks[next].idx;
      this.clozeAnswersShown = false;
      this.$nextTick(() => document.querySelector(`[data-cloze-idx="${blanks[next].idx}"]`)?.focus());
    },

    enterCloze(idx) {
      this.currentClozeIdx = idx;
      if (this.clozeBlanks.at(-1)?.idx === idx) this.checkCloze();
      else this.moveClozeFocus(1);
    },

    showClozeAnswers() {
      this.pauseForCloze();
      this.clozeAnswersShown = !this.clozeAnswersShown;
    },

    clearClozeAnswers() {
      this.pauseForCloze();
      for (const token of this.clozeTokens) { token.answer = ''; token.result = ''; token.hinted = false; }
      this.clozeChecked = false;
      this.clozeFeedback = '';
      this.clozeAnswersShown = false;
    },

    replayClozeRound() {
      this.startListeningRound(this.listeningRoundIdx);
    },

    pauseForCloze() {
      if (this.playing) this._pause();
    },

    editCloze(idx, value) {
      const token = this.clozeTokens[idx];
      if (!token?.blank) return;
      token.answer = value;
      token.result = '';
      this.clozeChecked = false;
      this.clozeFeedback = '';
    },

    checkCloze() {
      this.pauseForCloze();
      const blanks = this.clozeTokens.filter(t => t.blank);
      let correct = 0;
      for (const token of blanks) {
        const matched = this.normalizeCloze(token.answer) === this.normalizeCloze(token.text);
        token.result = matched ? 'correct' : 'wrong';
        if (matched) correct++;
      }
      this.clozeChecked = true;
      this.clozeFeedback = blanks.length ? `${correct} / ${blanks.length} 个空正确${correct === blanks.length ? '，很好！' : '，可继续修改或查看答案。'}` : '本句没有可挖空的英文单词。';
    },

    hintCloze() {
      this.pauseForCloze();
      const selected = this.clozeTokens.find(t => t.idx === this.currentClozeIdx && t.blank);
      const token = selected && this.normalizeCloze(selected.answer) !== this.normalizeCloze(selected.text) ? selected
        : this.clozeTokens.find(t => t.blank && this.normalizeCloze(t.answer) !== this.normalizeCloze(t.text));
      if (!token) { this.clozeFeedback = '所有空都已填对。'; return; }
      token.hinted = true;
      this.currentClozeIdx = token.idx;
      this.clozeFeedback = `第 ${token.blankNumber} 个空：以 ${token.text[0]} 开头，共 ${token.text.length} 个字符。`;
    },

    revealListeningText() {
      this.pauseForCloze();
      this.listeningReveal = !this.listeningReveal;
    },
  };
}