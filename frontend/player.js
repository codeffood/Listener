function app() {
  const state = {
    tab: 'files',
    localFiles: [],
    libraryItems: [],
    currentFile: '',
    segments: [],
    currentSegIdx: 0,
    currentRepeat: 1,
    playing: false,
    repeatMode: false,
    autoScroll: true,
    repeatCount: 3,
    normalSpeed: 1,
    copiedSegmentIdx: -1,
    copyMessage: '',
    copyFailed: false,
    _copyToken: 0,
    _copyTimer: null,
    currentTime: 0,
    duration: 0,
    transcribeStatus: '',
    transcribeError: '',
    transcribePoll: null,
    hideText: false,
    splitByPunctuation: false,
    uploading: false,
    transcribingFiles: {},
    settings: {},
    settingsSaved: false,
    wdItems: [],
    wdSort: 'none',  // 'none' | 'asc' | 'desc'
    wdPath: '/',
    wdPathStack: [],
    wdSelectedNas: '',
    wdError: '',
    wdTestMsg: '',
    wdTestOk: false,
    wdTesting: false,
    wdDownloading: false,
    wdDownloadingName: '',
    nasTestingIdx: -1,
    nasTestMsg: {},
    nasTestOk: {},
    editingNasIdx: 0,
    _currentNasIdx: null,
    _currentNasPath: '',
    _audio: null,
    _clipAudio: null,
    _audioClip: null,
    _clipVideo: null,
    _clipActive: false,
    _clipReady: false,
    _clipStart: 0,
    _clipSpeed: 1,
    _clipUrls: {},
    _clipRequest: null,
    _pendingSeek: null,
    playbackError: '',
    _repeatTimer: null,
    _trackHandler: null,
    _seekToken: 0,
    _fileNavBusy: false,
    _fileNavToken: null,
    playMode: 'single',
    libraryFilter: 'all', // 'all' | 'transcribed' | 'untranscribed'
    cleanupResult: null,

    // ── 归档 ──────────────────────────────────────────────
    archiveFolders: [],
    archiveItems: [],
    showArchiveModal: false,
    archiveTarget: null,
    archiveFolderInput: '',
    archiveSelectedFolder: '',
    showArchiveSection: false,
    // browse state
    archivePath: '',          // current path inside data/archive/
    archivePathStack: [],     // navigation stack
    archiveBrowseSubdirs: [], // subdirs at current level
    archiveBrowseFiles: [],   // files at current level
    archiveSort: 'none',      // 'none' | 'asc' | 'desc'

    async init() {
      this.loadViewState();
      this._audio = document.getElementById('audio-player');
      this.loadNormalSpeed();
      this.initNormalProgress();
      this._clipAudio = document.createElement('audio');
      this._clipAudio.preload = 'auto';
      this._audioClip = this._clipAudio;
      this._clipVideo = document.getElementById('video-clip-player');
      for (const media of [this._audioClip, this._clipVideo]) {
        media.addEventListener('timeupdate', () => {
          if (media !== this._clipAudio) return;
          if (this._clipActive) this.currentTime = this._clipStart + this._clipAudio.currentTime * this._clipSpeed;
          if (this.playing) this.saveNormalPosition();
        });
        media.addEventListener('ended', () => {
          if (media !== this._clipAudio) return;
          if (this._clipActive && this._clipReady && this._clipAudio.ended && this.playing) {
            if (this.intensiveMode) this.onIntensiveEnded();
            else this._scheduleRepeatNext();
          }
        });
        media.addEventListener('error', () => {
          if (media !== this._clipAudio) return;
          if (this._clipActive && this._clipReady && this.playing) {
            this._pause();
            this._clipReady = false;
            this.playbackError = '句子片段加载失败，请重试或检查视频编码。';
          }
        });
      }
      this._audio.addEventListener('error', () => {
        if (!this.currentFile || this._clipActive || this.intensiveMode) return;
        this._pause();
        this.playbackError = '媒体无法播放：浏览器可能不支持此文件编码，请尝试 H.264/AAC 的 MP4 或 WebM。';
      });
      this._audio.addEventListener('timeupdate', () => {
        if (!this._clipActive && !this._normalRestoring) this.currentTime = this._audio.currentTime;
        if (this.playing) this.saveNormalPosition();
      });
      this._audio.addEventListener('loadedmetadata', () => {
        this.duration = this._audio.duration;
        this.restoreNormalPosition();
      });
      this._audio.addEventListener('ended', () => {
        if (this._clipActive || !this.playing) return;
        this.saveNormalPosition(true, true);
        this.playing = false;
        this._clearTrack();
        this._onTrackEnded();
      });
      await this.loadSettings();
      this.initTranslations();
      await this.loadAIConfig();
    await this.loadExecutionConfig();
      if (this.$watch) this.$watch('tab', value => {
        if (value !== 'settings') { this.aiKeyDraft = ''; this.aiClearKey = false; }
      });
      await this.loadListeningPlan();
      if (this.wdSelectedNas !== '' && !this.settings.nas_list?.[Number(this.wdSelectedNas)]) this.wdSelectedNas = '';
      await this.loadLibrary();
      await this.loadLibraryFolders();
      await this.loadArchiveFolders();
      await this.loadArchiveBrowse();
      this.restoreListScroll();
      await this.initJobPolling();

      // System media controls (lock screen / notification bar)
      if ('mediaSession' in navigator) {
        navigator.mediaSession.setActionHandler('play',         () => this.togglePlay());
        navigator.mediaSession.setActionHandler('pause',        () => this.togglePlay());
        navigator.mediaSession.setActionHandler('previoustrack',() => this.prevSegment());
        navigator.mediaSession.setActionHandler('nexttrack',    () => this.nextSegment());
      }
    },

    // ── 设置 ──────────────────────────────────────────────
    async loadSettings() {
      const r = await fetch('/api/settings');
      this.settings = await r.json();
      this.repeatCount = this.settings.repeat_count ?? 3;
      this.splitByPunctuation = this.settings.split_by_punctuation ?? false;
      if (this.settings.nas_list?.length > 0 && this.wdSelectedNas === '') {
        this.wdSelectedNas = 0;
      }
    },

    async saveSettings() {
      const response = await fetch('/api/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(this.settings),
      });
      if (!response.ok) { alert('保存失败：' + await response.text()); return; }
      this.settings = await response.json();
      this.splitByPunctuation = this.settings.split_by_punctuation ?? false;
      this.settingsSaved = true;
      setTimeout(() => this.settingsSaved = false, 2000);
    },

    // ── 库 ────────────────────────────────────────────────
    async loadLibrary() {
      const r = await fetch('/api/library');
      const all = await r.json();
      this.libraryItems = all.filter(f => !f.archived);
      this.archiveItems  = all.filter(f =>  f.archived);
      this.localFiles = this.libraryItems.filter(f => f.type === 'local');
      this.libraryPage = Math.min(this.libraryPage, this.libraryPageCount);
      this.selectedFiles = this.selectedFiles.filter(key => this.libraryItems.some(f => this.fileKey(f) === key));
      this.restoreListScroll();
    },

    async loadArchiveFolders() {
      const r = await fetch('/api/archive/folders');
      this.archiveFolders = await r.json();
    },

    async loadArchiveBrowse() {
      const r = await fetch(`/api/archive/browse?path=${encodeURIComponent(this.archivePath)}`);
      const data = await r.json();
      this.archiveBrowseSubdirs = data.subdirs;
      this.archiveBrowseFiles   = data.files;
      this._applyArchiveSort();
      this.restoreListScroll();
    },

    _applyArchiveSort() {
      const cmp = (a, b) => a.name.toLowerCase() < b.name.toLowerCase() ? -1 : 1;
      if (this.archiveSort === 'asc') {
        this.archiveBrowseSubdirs = [...this.archiveBrowseSubdirs].sort();
        this.archiveBrowseFiles   = [...this.archiveBrowseFiles].sort(cmp);
      } else if (this.archiveSort === 'desc') {
        this.archiveBrowseSubdirs = [...this.archiveBrowseSubdirs].sort().reverse();
        this.archiveBrowseFiles   = [...this.archiveBrowseFiles].sort(cmp).reverse();
      }
    },

    archiveEnterDir(name) {
      this.captureListScroll();
      this.archivePathStack.push(this.archivePath);
      this.archivePath = this.archivePath ? this.archivePath + '/' + name : name;
      this.saveViewState();
      this.loadArchiveBrowse();
    },

    archiveGoBack() {
      this.captureListScroll();
      if (!this.archivePathStack.length) return;
      this.archivePath = this.archivePathStack.pop();
      this.saveViewState();
      this.loadArchiveBrowse();
    },

    openArchiveModal(item) {
      this.archiveTarget = item;
      this.archiveFolderInput = '';
      this.archiveSelectedFolder = this.archiveFolders[0] || '';
      this.showArchiveModal = true;
    },

    async confirmArchive() {
      const folder = (this.archiveFolderInput.trim() || this.archiveSelectedFolder).trim();
      if (!folder) { alert('请输入或选择归档文件夹'); return; }
      const item = this.archiveTarget;
      const body = item.type === 'nas'
        ? { folder, path: item.path, nas_idx: item.nas_idx }
        : { folder, name: item.name };
      const r = await fetch('/api/archive/archive', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!r.ok) { alert('归档失败: ' + await r.text()); return; }
      this.showArchiveModal = false;
      await this.loadArchiveFolders();
      await this.loadLibrary();
      await this.loadArchiveBrowse();
    },

    async restoreItem(item) {
      const body = item.type === 'nas'
        ? { path: item.path, nas_idx: item.nas_idx }
        : { name: item.name };
      const r = await fetch('/api/archive/restore', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!r.ok) { alert('恢复失败: ' + await r.text()); return; }
      await this.loadLibrary();
      await this.loadArchiveBrowse();
    },

    exportSegments() {
      if (!this.segments.length) return;
      fetch('/api/archive/export', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filename: this.currentFile, segments: this.segments }),
      }).then(r => {
        const cd = r.headers.get('content-disposition') || '';
        const m = cd.match(/filename="(.+?)"/);
        const name = m ? m[1] : 'export.txt';
        return r.blob().then(b => ({ b, name }));
      }).then(({ b, name }) => {
        const url = URL.createObjectURL(b);
        const a = document.createElement('a');
        a.href = url; a.download = name; a.click();
        setTimeout(() => URL.revokeObjectURL(url), 5000);
      });
    },

    async uploadFile(event) {
      const file = event.target.files[0];
      if (!file) return;
      this.uploading = true;
      const fd = new FormData();
      fd.append('file', file);
      await fetch('/api/files/upload', { method: 'POST', body: fd });
      this.uploading = false;
      await this.loadLibrary();
    },

    async startTranscribe(filename) {
      await this.submitTranscription({ type: 'local', name: filename });
    },

    async startNasTranscribe(nasIdx, remotePath) {
      if (!await this.ensureNasInLibrary(nasIdx, remotePath)) return;
      await this.submitTranscription({ type: 'nas', nas_idx: nasIdx, path: remotePath });
    },

    async ensureNasInLibrary(nasIdx, remotePath) {
      this.wdError = '';
      if (!this.nasIsInLibrary(nasIdx, remotePath)) {
        if (this.nasIsArchived(nasIdx, remotePath)) {
          this.wdError = '该文件已归档，请先在归档库恢复后再分句。';
          return false;
        }
        const name = remotePath.split('/').pop();
        if (!confirm(`分句需要先加入文件库，是否仅加入「${name}」并提交分句？同目录的其他音频或视频不会加入。`)) return false;
        return this.addNasToLibrary(nasIdx, remotePath);
      }
      return true;
    },

    async openFile(filename, splitByPunctuation = false, { fromStart = false } = {}) {
      this.prepareNormalFile();
      this.switchTab('player');
      this.currentFile = filename;
      this.segments = [];
      this.currentSegIdx = 0;
      this.currentRepeat = 1;
      this._currentNasIdx = null;
      this._currentNasPath = '';
      this._stopAll();
      this._clearClipCache();
      if (this.transcribePoll) { clearInterval(this.transcribePoll); this.transcribePoll = null; }

      this.beginNormalFile();
      if (fromStart) { this._normalRestoreTime = 0; this._normalRestoreDuration = 0; this.currentTime = 0; }
      this._audio.src = `/api/files/audio/${encodeURIComponent(filename)}`;
      this._audio.load();

      // Only load existing cache — do NOT trigger transcription automatically
      const r = await fetch(`/api/files/transcribe/${encodeURIComponent(filename)}/status`);
      const data = await r.json();
      if (this._currentNasIdx !== null || this.currentFile !== filename) return;
      if (data.status === 'done') {
        this.segments = data.segments;
        this.transcribeStatus = 'done';
      } else if (data.status === 'error') {
        this.transcribeStatus = 'error';
        this.transcribeError = data.message;
      } else if (data.status === 'processing') {
        this.transcribeStatus = 'processing';
        this.pollTranscribe(filename);
      } else {
        // not_started or unknown
        this.transcribeStatus = '';
      }
      this.highlightNormalPosition();
      await this.loadTranslations();
    },

    pollTranscribe(filename) {
      this.transcribePoll = setInterval(async () => {
        const r = await fetch(`/api/files/transcribe/${encodeURIComponent(filename)}/status`);
        const data = await r.json();
        if (data.status === 'done') {
          clearInterval(this.transcribePoll);
          this.segments = data.segments;
          this.highlightNormalPosition();
          this.transcribeStatus = 'done';
          await this.loadTranslations();
          await this.loadLibrary();
        } else if (data.status === 'error') {
          clearInterval(this.transcribePoll);
          this.transcribeStatus = 'error';
          this.transcribeError = data.message;
        } else if (data.status === 'not_started') {
          clearInterval(this.transcribePoll);
          this.transcribeStatus = '';
        }
      }, 2000);
    },

    async deleteFile(filename) {
      if (!confirm(`删除 ${filename}？`)) return;
      await fetch(`/api/files/delete/${encodeURIComponent(filename)}`, { method: 'DELETE' });
      if (this.currentFile === filename) {
        this.closePlayer();
      }
      await this.loadLibrary();
    },

    async removeLibraryEntry(item) {
      const label = item.name;
      if (!confirm(`从库中移除 ${label}？`)) return;
      await fetch('/api/library/entry', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(item.type === 'nas' ? { path: item.path, nas_idx: item.nas_idx } : { name: item.name }),
      });
      await this.loadLibrary();
    },

    async selectFile(filename) {
      if (!filename) return;
      await this.openFile(filename);
    },

    // ── NAS 直接播放（不下载到本地）────────────────────────
    async openNasFile(nasIdx, remotePath, { fromStart = false } = {}) {
      this.prepareNormalFile();
      this.switchTab('player');
      const streamUrl = `/api/webdav/stream?nas_idx=${nasIdx}&path=${encodeURIComponent(remotePath)}`;
      const displayName = remotePath.split('/').pop();

      this.currentFile = displayName;
      this.segments = [];
      this.currentSegIdx = 0;
      this.currentRepeat = 1;
      this._currentNasIdx = nasIdx;
      this._currentNasPath = remotePath;
      this._stopAll();
      this._clearClipCache();
      if (this.transcribePoll) { clearInterval(this.transcribePoll); this.transcribePoll = null; }

      this.beginNormalFile();
      if (fromStart) { this._normalRestoreTime = 0; this._normalRestoreDuration = 0; this.currentTime = 0; }
      this._audio.src = streamUrl;
      this._audio.load();

      // Preview only: opening an MP3 or video must not change library membership.
      // Only load existing cache — do NOT trigger transcription automatically
      const r = await fetch('/api/webdav/nas/transcribe/status', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ nas_idx: nasIdx, path: remotePath }),
      });
      const data = await r.json();
      if (this._currentNasPath !== remotePath || Number(this._currentNasIdx) !== Number(nasIdx)) return;
      if (data.status === 'done') {
        this.segments = data.segments;
        this.transcribeStatus = 'done';
        await this.loadLibrary();
      } else if (data.status === 'error') {
        this.transcribeStatus = 'error';
        this.transcribeError = data.message;
      } else if (data.status === 'processing') {
        this.transcribeStatus = 'processing';
        this._pollNasTranscribe(nasIdx, remotePath);
      } else {
        this.transcribeStatus = '';
      }
      this.highlightNormalPosition();
      await this.loadTranslations();
    },

    _pollNasTranscribe(nasIdx, remotePath) {
      this.transcribePoll = setInterval(async () => {
        const r = await fetch('/api/webdav/nas/transcribe/status', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ nas_idx: nasIdx, path: remotePath }),
        });
        const data = await r.json();
        if (data.status === 'done') {
          clearInterval(this.transcribePoll);
          this.segments = data.segments;
          this.highlightNormalPosition();
          this.transcribeStatus = 'done';
          await this.loadTranslations();
          await this.loadLibrary();
        } else if (data.status === 'error') {
          clearInterval(this.transcribePoll);
          this.transcribeStatus = 'error';
          this.transcribeError = data.message;
        }
      }, 2000);
    },

    async reTranscribe() {
      if (!this.currentFile) return;
      const fileKey=this.normalFileKey();
      if (this.transcribingFiles[this._currentNasIdx !== null ? this._currentNasPath : this.currentFile]) {
        this.playbackError = '当前文件正在排队或分句，请等待完成或在任务报表中取消等待任务。';
        return;
      }
      if (this._currentNasIdx !== null && !await this.ensureNasInLibrary(this._currentNasIdx, this._currentNasPath)) {
        this.playbackError = this.wdError;
        return;
      }
      if(fileKey!==this.normalFileKey())return;
      this.segments = [];
      this.transcribeStatus = 'processing';
      this.transcribeError = '';
      this._stopAll();
      this.currentSegIdx = 0;
      this._clearClipCache();
      if (this.transcribePoll) { clearInterval(this.transcribePoll); this.transcribePoll = null; }

      if (this._currentNasIdx !== null) {
        const cleared = await fetch('/api/webdav/nas/transcribe/clear', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ nas_idx: this._currentNasIdx, path: this._currentNasPath }),
        });
        if (!cleared.ok) { this.transcribeStatus = 'error'; this.transcribeError = await cleared.text(); return; }
        const r = await fetch('/api/webdav/nas/transcribe', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ nas_idx: this._currentNasIdx, path: this._currentNasPath, split_by_punctuation: this.splitByPunctuation }),
        });
        if (!r.ok) {
          this.transcribeStatus = 'error';
          this.transcribeError = await r.text();
          return;
        }
        const data = await r.json();
        if (data.status === 'done' || data.status === 'cached') {
          this.segments = data.segments;
          this.transcribeStatus = 'done';
        } else {
          this._pollNasTranscribe(this._currentNasIdx, this._currentNasPath);
        }
      } else {
        const cleared = await fetch(`/api/files/transcribe/${encodeURIComponent(this.currentFile)}/clear`, { method: 'DELETE' });
        if (!cleared.ok) { this.transcribeStatus = 'error'; this.transcribeError = await cleared.text(); return; }
        const r = await fetch(`/api/files/transcribe/${encodeURIComponent(this.currentFile)}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ split_by_punctuation: this.splitByPunctuation }),
        });
        if (!r.ok) {
          this.transcribeStatus = 'error';
          this.transcribeError = await r.text();
          return;
        }
        const data = await r.json();
        if (data.status === 'cached' || data.status === 'done') {
          this.segments = data.segments;
          this.transcribeStatus = 'done';
        } else {
          this.pollTranscribe(this.currentFile);
        }
      }
    },

    // ── 核心 seek ─────────────────────────────────────────
    get currentFileLocation() {
      if (!this.currentFile) return '';
      const identity = this._currentNasIdx === null
        ? { type: 'local', name: this.currentFile }
        : { type: 'nas', nas_idx: this._currentNasIdx, path: this._currentNasPath };
      const key = this.fileKey(identity);
      const entry = [...this.libraryItems, ...this.archiveItems].find(item => this.fileKey(item) === key);
      const breadcrumb = path => path.split('/').filter(Boolean).join(' › ');
      let location;
      if (!entry) {
        location = this._currentNasIdx === null ? '未加入文件库' : '未加入文件库（NAS 试听）';
      } else if (entry.archived) {
        location = '归档库' + (entry.archive_folder ? ' › ' + breadcrumb(entry.archive_folder) : '');
        if (entry.library_folder) location += '\n原分类：' + breadcrumb(entry.library_folder);
      } else {
        location = entry.library_folder ? breadcrumb(entry.library_folder) : '全部文件（待整理）';
      }
      return this.currentFile + '\n文件夹：' + location;
    },

    get isVideoFile() {
      return /\.(mp4|mkv|avi|mov|webm)$/i.test(this.currentFile);
    },

    async fullscreenVideo() {
      const media = this._clipActive ? this._clipVideo : this._audio;
      try {
        if (media.requestFullscreen) await media.requestFullscreen();
        else if (media.webkitEnterFullscreen) media.webkitEnterFullscreen();
        else this.playbackError = '当前浏览器不支持视频全屏。';
      } catch { this.playbackError = '无法进入全屏，请在浏览器中允许全屏操作。'; }
    },

    loadNormalSpeed() {
      this.normalSpeed = 1;
      try {
        // New preference version intentionally resets legacy slow defaults once.
        // Explicit choices made with this UI still persist on subsequent visits.
        const saved = localStorage.getItem('listener.normal-speed.v2');
        const speed = saved === null ? 1 : Number(saved);
        if (Number.isFinite(speed) && speed >= 0.5 && speed <= 2) this.normalSpeed = speed;
      } catch { /* Keep default in restricted browsers. */ }
      this._applyNormalSpeed();
    },

    _applyNormalSpeed() {
      this._audio.defaultPlaybackRate = this.normalSpeed;
      this._audio.playbackRate = this.normalSpeed;
      this._audio.preservesPitch = true;
      // Older Safari/Firefox expose a prefixed pitch-preservation property.
      if ('webkitPreservesPitch' in this._audio) this._audio.webkitPreservesPitch = true;
      if ('mozPreservesPitch' in this._audio) this._audio.mozPreservesPitch = true;
    },

    setNormalSpeed(value) {
      const speed = Number(value);
      if (!Number.isFinite(speed) || speed < 0.5 || speed > 2) return;
      if (speed === this.normalSpeed) return;
      this.normalSpeed = speed;
      this._applyNormalSpeed();
      try { localStorage.setItem('listener.normal-speed.v2', String(speed)); } catch { /* Session only. */ }
      if (!this.intensiveMode && this.repeatMode && this._clipActive) {
        // Render a fresh clip, not a second browser stretch. During the repeat
        // gap preserve its timer; the next scheduled play uses the new speed.
        this._clipReady = false;
        if (this.playing && !this._repeatTimer) this._playClip(this.currentSegIdx);
      }
    },

    adjustNormalSpeed(amount) {
      this.setNormalSpeed(Math.round(Math.min(2, Math.max(0.5, this.normalSpeed + amount)) * 100) / 100);
    },

    async copySegmentText(idx) {
      const text = this.segments[idx]?.text;
      if (typeof text !== 'string' || !text.trim()) return;
      const token = ++this._copyToken;
      const file = this.currentFile;
      this.copiedSegmentIdx = -1;
      this.copyMessage = '';
      this.copyFailed = false;
      if (this._copyTimer) { clearTimeout(this._copyTimer); this._copyTimer = null; }
      try {
        if (navigator.clipboard?.writeText) {
          try { await navigator.clipboard.writeText(text); }
          catch { this._copyTextFallback(text); }
        } else this._copyTextFallback(text);
        if (token !== this._copyToken || file !== this.currentFile || this.segments[idx]?.text !== text) return;
        this.copiedSegmentIdx = idx;
        this.copyMessage = `第 ${idx + 1} 句已复制。`;
      } catch {
        if (token !== this._copyToken || file !== this.currentFile) return;
        this.copyFailed = true;
        this.copyMessage = '复制失败，请手动选择句子文字复制，或检查浏览器权限。';
      }
      this._copyTimer = setTimeout(() => {
        if (token !== this._copyToken) return;
        this.copiedSegmentIdx = -1;
        this.copyMessage = '';
        this._copyTimer = null;
      }, 2500);
    },

    _copyTextFallback(text) {
      // LAN HTTP has no navigator.clipboard. A temporary selectable textarea
      // keeps legacy copying inside the user's click, with no server request.
      const focused = document.activeElement;
      const selection = typeof window !== 'undefined' ? window.getSelection?.() : null;
      const ranges = [];
      if (selection) for (let i = 0; i < selection.rangeCount; i++) ranges.push(selection.getRangeAt(i).cloneRange());
      const textarea = document.createElement('textarea');
      textarea.value = text;
      textarea.readOnly = true;
      textarea.setAttribute('aria-label', '临时复制文本');
      textarea.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0;';
      try {
        document.body.appendChild(textarea);
        textarea.focus({ preventScroll: true });
        textarea.select();
        textarea.setSelectionRange(0, text.length);
        if (!document.execCommand('copy')) throw new Error('Clipboard unavailable');
      } finally {
        textarea.remove();
        if (focused?.isConnected) focused.focus({ preventScroll: true });
        if (selection) {
          selection.removeAllRanges();
          for (const range of ranges) selection.addRange(range);
        }
      }
    },

    _seekAndPlay(targetTime, afterSeek) {
      const token = ++this._seekToken;
      this._clearTrack();
      if (this._repeatTimer) { clearTimeout(this._repeatTimer); this._repeatTimer = null; }

      this._audio.pause();
      this._cancelPendingSeek();

      const onSeeked = () => {
        if (this._audio.seeking) return;
        if (Math.abs(this._audio.currentTime - targetTime) > 0.02) return;
        this._cancelPendingSeek();
        if (token !== this._seekToken) return;
        afterSeek();
      };
      const seek = () => {
        if (token !== this._seekToken) return;
        if (Math.abs(this._audio.currentTime - targetTime) < 0.001 && !this._audio.seeking) {
          onSeeked();
        } else {
          this._audio.currentTime = targetTime;
        }
      };
      this._pendingSeek = { onSeeked, seek };
      this._audio.addEventListener('seeked', onSeeked);
      if (this._audio.readyState >= 1) seek();
      else this._audio.addEventListener('loadedmetadata', seek, { once: true });
    },

    _cancelPendingSeek() {
      if (!this._pendingSeek) return;
      this._audio.removeEventListener('seeked', this._pendingSeek.onSeeked);
      this._audio.removeEventListener('loadedmetadata', this._pendingSeek.seek);
      this._pendingSeek = null;
    },

    _clearClipCache() {
      this._clipActive = false;
      this._clipReady = false;
      for (const media of [this._audioClip, this._clipVideo]) {
        if (!media) continue;
        media.pause();
        media.removeAttribute('src');
        media.load();
      }
      this._clipAudio = this._audioClip;
      for (const url of Object.values(this._clipUrls)) URL.revokeObjectURL(url);
      this._clipUrls = {};
      this.playbackError = '';
    },

    async _playClip(idx) {
      const token = ++this._seekToken;
      this._cancelPendingSeek();
      this._audio.pause();
      this._clipAudio.pause();
      this._clipAudio = this.isVideoFile && !this.intensiveMode ? this._clipVideo : this._audioClip;
      this._clipAudio.pause();
      if (this._clipRequest) this._clipRequest.abort();
      if (this._repeatTimer) { clearTimeout(this._repeatTimer); this._repeatTimer = null; }
      this._clipActive = true;
      this._clipReady = false;
      this.playbackError = '';
      this._clipStart = this._segStart(this.segments[idx]);
      let endpoint = this._currentNasIdx !== null
        ? `/api/webdav/nas/segment?nas_idx=${this._currentNasIdx}&path=${encodeURIComponent(this._currentNasPath)}&segment_id=${idx}`
        : `/api/files/segment/${encodeURIComponent(this.currentFile)}/${idx}`;
      const renderedSpeed = this.intensiveMode ? this.activeListeningRound.speed : this.normalSpeed;
      endpoint += `${endpoint.includes('?') ? '&' : '?'}speed=${renderedSpeed}&high_quality=true`;
      if (this.isVideoFile && !this.intensiveMode) endpoint += '&video=true';
      const key = endpoint + ':' + (this.settings.seek_start_offset ?? 0.1);
      try {
        let url = this._clipUrls[key];
        if (!url) {
          const controller = new AbortController();
          this._clipRequest = controller;
          const response = await fetch(endpoint, { signal: controller.signal });
          if (!response.ok) throw new Error(await response.text());
          const blob = await response.blob();
          if (token !== this._seekToken) return;
          url = URL.createObjectURL(blob);
          this._clipUrls[key] = url;
        }
        if (token !== this._seekToken) return;
        this._clipSpeed = renderedSpeed;
        this._clipAudio.playbackRate = 1;
        this._clipAudio.defaultPlaybackRate = this._clipAudio.playbackRate;
        this._clipAudio.preservesPitch = true;
        this._clipAudio.volume = this._audio.volume;
        this._clipAudio.muted = this._audio.muted;
        this._clipAudio.src = url;
        this._clipAudio.load();
        this._clipReady = true;
        this.currentTime = this._clipStart;
        await this._clipAudio.play();
        if (token !== this._seekToken) return;
        // Keep a small LRU-like cache so long recordings do not retain every clip.
        const keys = Object.keys(this._clipUrls);
        for (const old of keys.slice(0, Math.max(0, keys.length - 8))) {
          if (old !== key) { URL.revokeObjectURL(this._clipUrls[old]); delete this._clipUrls[old]; }
        }
      } catch (error) {
        if (token !== this._seekToken || error.name === 'AbortError') return;
        this._pause();
        this._clipReady = false;
        this.playbackError = '句子播放失败：' + error.message;
      }
    },

    _startAudio(audio) {
      const token = this._seekToken;
      const result = audio.play();
      if (result) result.catch(error => {
        if (token !== this._seekToken) return;
        this._pause();
        this.playbackError = '播放失败：' + error.message;
      });
    },

    // ── 复读模式 ──────────────────────────────────────────
    toggleRepeatMode() {
      if (this.intensiveMode) this.exitIntensiveMode();
      const resumeAt = this.currentTime;
      const wasPlaying = this.playing;
      this._pause();
      this.repeatMode = !this.repeatMode;
      if (this.repeatMode && this.segments.length && wasPlaying) {
        this._playFromSeg(this.currentSegIdx, 1, this._segStart(this.currentSegment));
      } else if (!this.repeatMode && this._clipActive) {
        this._clipActive = false;
        if (wasPlaying) {
          this.playing = true;
          this._seekAndPlay(resumeAt, () => {
            this._startAudio(this._audio);
            this._attachTracker();
          });
        } else {
          this._audio.currentTime = resumeAt;
        }
      } else if (wasPlaying) {
        this.playing = true;
        this._startAudio(this._audio);
        this._attachTracker();
      }
    },

    // ── 播放控制 ──────────────────────────────────────────
    get currentSegment() {
      return this.segments[this.currentSegIdx] || null;
    },

    togglePlay() {
      if (this.intensiveMode) { this.toggleIntensivePlay(); return; }
      if (this.playing) {
        this._pause();
      } else if (this.repeatMode && this.segments.length > 0) {
        if (this._clipActive && this._clipReady && this._clipAudio.readyState >= 2 && !this._clipAudio.ended) {
          this.playing = true;
          this._startAudio(this._clipAudio);
        } else {
          this._playFromSeg(this.currentSegIdx, this._clipActive ? this.currentRepeat : 1, this._segStart(this.currentSegment));
        }
      } else if (this.segments.length > 0) {
        // 直接从当前位置继续播，不 seek
        this.playing = true;
        this._startAudio(this._audio);
        this._attachTracker();
      } else {
        this.playing = true;
        this._startAudio(this._audio);
      }
    },

    _segStart(seg) {
      if (!seg) return 0;
      const offset = this.settings.seek_start_offset ?? 0.1;
      const idx = this.segments.indexOf(seg);
      const lower = seg.start_limit ?? (idx > 0 ? Math.min(this.segments[idx - 1].end, seg.start) : 0);
      return Math.max(0, lower, seg.start - Math.max(0, offset));
    },

    _playFromSeg(idx, repeat, targetTime) {
      if (!this.segments[idx]) return;
      if (this.intensiveMode) { this.startIntensiveSentence(idx); return; }
      this._clearTrack();
      this.currentSegIdx = idx;
      this.currentRepeat = repeat;
      this.playing = true;

      if (this.repeatMode) {
        this._playClip(idx);
      } else {
        this._clipActive = false;
        this._clipAudio.pause();
        this._seekAndPlay(targetTime, () => {
          this._startAudio(this._audio);
          this._attachTracker();
        });
      }

      if (this.autoScroll) {
        this.$nextTick(() => {
          const el = document.querySelector(`[data-seg-idx="${idx}"]`);
          if (el) el.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
        });
      }
    },

    _attachTracker() {
      this._clearTrack();
      // Exact clips stop by reaching EOF, including in background tabs. Retain
      // the existing rAF + timeupdate tracker for non-clip playback compatibility.
      if (this._clipActive) return;
      const token = this._seekToken;
      if (this.repeatMode) {
        const seg = this.segments[this.currentSegIdx];
        if (!seg) return;

        // rAF fires every ~16ms vs timeupdate's ~250ms — overshoot is imperceptible.
        // seg.end already carries 150ms tail padding from the server.
        // timeupdate is the background fallback: rAF is suspended when the tab/window
        // loses focus, but timeupdate fires regardless.
        const stopAt = seg.end;
        let rafId = null;
        let stopped = false;
        const audio = this._audio;

        const doStop = () => {
          if (stopped) return;
          stopped = true;
          this._clearTrack();
          audio.pause();
          this._scheduleRepeatNext(audio.currentTime);
        };

        const onTimeUpdate = () => {
          if (token !== this._seekToken) return;
          if (audio.currentTime >= stopAt) doStop();
        };

        const tick = () => {
          if (token !== this._seekToken) { rafId = null; return; }
          if (audio.currentTime >= stopAt) {
            rafId = null;
            doStop();
          } else {
            rafId = requestAnimationFrame(tick);
          }
        };

        audio.addEventListener('timeupdate', onTimeUpdate);
        rafId = requestAnimationFrame(tick);
        this._trackHandler = {
          cancel() {
            if (rafId !== null) { cancelAnimationFrame(rafId); rafId = null; }
            audio.removeEventListener('timeupdate', onTimeUpdate);
          },
        };
      } else {
        this._trackHandler = () => this._trackNormal();
        this._audio.addEventListener('timeupdate', this._trackHandler);
      }
    },

    _clearTrack() {
      if (this._trackHandler === null) return;
      if (typeof this._trackHandler === 'function') {
        this._audio.removeEventListener('timeupdate', this._trackHandler);
      } else {
        this._trackHandler.cancel();
      }
      this._trackHandler = null;
    },

    // 普通模式：只更新高亮，音频不停
    _trackNormal() {
      const t = this._audio.currentTime;
      const idx = this.segments.findIndex(s => t >= s.start && t < s.end);
      if (idx >= 0 && idx !== this.currentSegIdx) {
        this.currentSegIdx = idx;
        if (this.autoScroll) {
          this.$nextTick(() => {
            const el = document.querySelector(`[data-seg-idx="${idx}"]`);
            if (el) el.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
          });
        }
      }
    },

    _scheduleRepeatNext(stoppedAt) {
      if (!this.playing || this._repeatTimer) return;
      const maxRepeat = parseInt(this.repeatCount) || 0;
      const infinite = maxRepeat === 0;

      if (infinite || this.currentRepeat < maxRepeat) {
        const seg = this.segments[this.currentSegIdx];
        this._repeatTimer = setTimeout(() => {
          this._repeatTimer = null;
          this._playFromSeg(this.currentSegIdx, this.currentRepeat + 1, this._segStart(seg));
        }, this.settings.pause_between_repeats * 1000);
      } else {
        const nextIdx = this.currentSegIdx + 1;
        if (nextIdx < this.segments.length) {
          this._repeatTimer = setTimeout(() => {
            this._repeatTimer = null;
            this._playFromSeg(nextIdx, 1, this._segStart(this.segments[nextIdx]));
          }, this.settings.pause_between_segments * 1000);
        } else {
          this._repeatTimer = setTimeout(() => {
            this._repeatTimer = null;
            this.playing = false;
            this._onTrackEnded();
          }, this.settings.pause_between_segments * 1000);
        }
      }
    },

    _onTrackEnded() {
      if (this.playMode === 'single') return;
      if (this.playMode === 'single-loop') {
        if (this.repeatMode && this.segments.length) {
          this._playFromSeg(0, 1, this._segStart(this.segments[0]));
          return;
        }
        this._audio.currentTime = 0;
        this.currentSegIdx = 0;
        this.currentRepeat = 1;
        this.playing = true;
        this._startAudio(this._audio);
        if (this.segments.length > 0) this._attachTracker();
        return;
      }
      this._playNextTrack(this.playMode === 'list-loop');
    },

    async _playNextTrack(loop) {
      const list = this.libraryItems;
      if (list.length === 0) return;
      const idx = list.findIndex(f => this._currentNasIdx !== null
        ? f.type === 'nas' && Number(f.nas_idx) === Number(this._currentNasIdx) && f.path === this._currentNasPath
        : f.type !== 'nas' && f.name === this.currentFile);
      if (idx < 0) return;
      let nextIdx = idx + 1;
      if (nextIdx >= list.length) {
        if (!loop) return;
        nextIdx = 0;
      }
      const next = list[nextIdx];
      let token;
      try {
        // Opening manually must remain paused; only natural playlist advance
        // resumes playback. Capture the generation after open's synchronous setup.
        const opening = next.type === 'nas' ? this.openNasFile(next.nas_idx, next.path, { fromStart: true }) : this.openFile(next.name, false, { fromStart: true });
        token = this._seekToken;
        await opening;
        if (token !== this._seekToken || this.playing || this.intensiveMode) return;
        const sameFile = next.type === 'nas'
          ? this._currentNasIdx !== null && Number(this._currentNasIdx) === Number(next.nas_idx) && this._currentNasPath === next.path
          : this._currentNasIdx === null && this.currentFile === next.name;
        if (sameFile) this.togglePlay();
      } catch (error) {
        if (token === this._seekToken) this.playbackError = '打开下一文件失败：' + (error?.message || '请检查文件或网络');
      }
    },

    get currentFolderFileIndex() {
      if (!this.currentFile) return -1;
      const key = this._currentNasIdx === null
        ? this.fileKey({ type: 'local', name: this.currentFile })
        : this.fileKey({ type: 'nas', nas_idx: this._currentNasIdx, path: this._currentNasPath });
      return this.visibleLibraryItems.findIndex(item => this.fileKey(item) === key);
    },

    canNavigateFile(direction) {
      const index = this.currentFolderFileIndex;
      return !this._fileNavBusy && index >= 0 && index + direction >= 0
        && index + direction < this.visibleLibraryItems.length;
    },

    async navigateFile(direction) {
      if (![-1, 1].includes(direction) || !this.canNavigateFile(direction)) return;
      const next = this.visibleLibraryItems[this.currentFolderFileIndex + direction];
      const wasPlaying = this.playing;
      let token;
      try {
        const opening = next.type === 'nas'
          ? this.openNasFile(next.nas_idx, next.path, { fromStart: true })
          : this.openFile(next.name, false, { fromStart: true });
        token = this._seekToken;
        this._fileNavBusy = true;
        this._fileNavToken = token;
        await opening;
        if (token !== this._seekToken || this.playing || this.intensiveMode) return;
        const sameFile = next.type === 'nas'
          ? this._currentNasIdx !== null && Number(this._currentNasIdx) === Number(next.nas_idx) && this._currentNasPath === next.path
          : this._currentNasIdx === null && this.currentFile === next.name;
        if (wasPlaying && sameFile) this.togglePlay();
      } catch (error) {
        if (token === this._seekToken) this.playbackError = '切换文件失败：' + (error?.message || '请检查文件或网络');
      } finally {
        if (this._fileNavToken === token) { this._fileNavBusy = false; this._fileNavToken = null; }
      }
    },

    _pause() {
      this.saveNormalPosition(true);
      this._seekToken++;
      this.playing = false;
      this._audio.volume = 1;
      this._audio.muted = false;
      this._audio.pause();
      if (this._clipAudio) this._clipAudio.pause();
      if (this._clipRequest) { this._clipRequest.abort(); this._clipRequest = null; }
      this._cancelPendingSeek();
      this._clearTrack();
      if (this._repeatTimer) { clearTimeout(this._repeatTimer); this._repeatTimer = null; }
    },

    _stopAll() {
      this._fileNavBusy = false;
      this._fileNavToken = null;
      this.clearTranslationSession();
      this.closeAIReview();
      this.closeTextEditor();
      this.textEditorMessage = '';
      this._pause();
      this._copyToken++;
      this.copiedSegmentIdx = -1;
      this.copyMessage = '';
      if (this._copyTimer) { clearTimeout(this._copyTimer); this._copyTimer = null; }
      this.resetIntensiveSession();
      this.currentRepeat = 1;
      this._seekToken++;
    },

    prevSegment() {
      const idx = Math.max(0, this.currentSegIdx - 1);
      this._playFromSeg(idx, 1, this._segStart(this.segments[idx]));
    },

    nextSegment() {
      const idx = Math.min(this.segments.length - 1, this.currentSegIdx + 1);
      this._playFromSeg(idx, 1, this._segStart(this.segments[idx]));
    },

    jumpToSegment(idx) {
      this._playFromSeg(idx, 1, this._segStart(this.segments[idx]));
    },

    seekFromBar(event) {
      if (!this.duration) return;
      const rect = event.currentTarget.getBoundingClientRect();
      const ratio = (event.clientX - rect.left) / rect.width;
      const targetTime = ratio * this.duration;

      if (this.segments.length > 0) {
        let idx = this.segments.findIndex(s => s.end > targetTime);
        if (idx < 0) idx = this.segments.length - 1;
        this._playFromSeg(idx, 1, this._segStart(this.segments[idx]));
      } else {
        this._seekToken++;
        this._audio.currentTime = targetTime;
        if (!this.playing) {
          this.playing = true;
          this._startAudio(this._audio);
        }
      }
    },

    stopPlayback() {
      this._stopAll();
    },

    // ── WebDAV ────────────────────────────────────────────
    _currentNas() {
      if (this.wdSelectedNas === '') return null;
      return this.settings.nas_list[parseInt(this.wdSelectedNas)] || null;
    },

    async loadWebdav() {
      const nas = this._currentNas();
      if (!nas) return;
      this.wdError = '';
      try {
        const r = await fetch('/api/webdav/list', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url: nas.url, username: nas.username, password: nas.password, path: this.wdPath }),
        });
        if (!r.ok) { const e = await r.json(); this.wdError = e.detail || '连接失败'; return; }
        const data = await r.json();
        this.wdItems = data.items;
        this._applyWdSort();
        this.restoreListScroll();
      } catch { this.wdError = '网络错误'; }
    },

    _applyWdSort() {
      if (this.wdSort === 'asc') {
        this.wdItems = [...this.wdItems].sort((a, b) => a.name.toLowerCase() < b.name.toLowerCase() ? -1 : 1);
      } else if (this.wdSort === 'desc') {
        this.wdItems = [...this.wdItems].sort((a, b) => a.name.toLowerCase() > b.name.toLowerCase() ? -1 : 1);
      }
    },

    enterDir(path) {
      this.captureListScroll();
      this.wdPathStack.push(this.wdPath);
      this.wdPath = path;
      this.saveViewState();
      this.loadWebdav();
    },

    goBack() {
      this.captureListScroll();
      if (!this.wdPathStack.length) return;
      this.wdPath = this.wdPathStack.pop();
      this.saveViewState();
      this.loadWebdav();
    },

    async downloadWd(item) {
      const nas = this._currentNas();
      if (!nas) return;
      this.wdDownloading = true;
      this.wdDownloadingName = item.name;
      try {
        await fetch('/api/webdav/download', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url: nas.url, username: nas.username, password: nas.password, path: item.path }),
        });
        await this.loadLibrary();
      } catch { alert('下载失败'); }
      this.wdDownloading = false;
      this.wdDownloadingName = '';
    },

    async downloadAndPlay(item) {
      const nas = this._currentNas();
      if (!nas) return;
      this.wdDownloading = true;
      this.wdDownloadingName = item.name;
      try {
        const r = await fetch('/api/webdav/download', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url: nas.url, username: nas.username, password: nas.password, path: item.path }),
        });
        const data = await r.json();
        await this.loadLibrary();
        this.wdDownloading = false;
        this.wdDownloadingName = '';
        await this.openFile(data.name);
      } catch {
        alert('下载失败');
        this.wdDownloading = false;
        this.wdDownloadingName = '';
      }
    },

    addNas() {
      if (!this.settings.nas_list) this.settings.nas_list = [];
      this.settings.nas_list.push({ name: '', url: '', username: '', password: '', root: '/' });
      this.editingNasIdx = this.settings.nas_list.length - 1;
    },

    removeNas(i) {
      this.settings.nas_list.splice(i, 1);
      this.editingNasIdx = Math.min(this.editingNasIdx, this.settings.nas_list.length - 1);
    },

    async testNas(i) {
      const nas = this.settings.nas_list[i];
      this.nasTestingIdx = i;
      this.nasTestMsg = { ...this.nasTestMsg, [i]: '' };
      try {
        const r = await fetch('/api/webdav/test', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url: nas.url, username: nas.username, password: nas.password, root: nas.root }),
        });
        if (r.ok) {
          const d = await r.json();
          this.nasTestOk = { ...this.nasTestOk, [i]: true };
          this.nasTestMsg = { ...this.nasTestMsg, [i]: `连接成功 ✓（${d.items_count} 个文件）` };
        } else {
          const e = await r.json();
          this.nasTestOk = { ...this.nasTestOk, [i]: false };
          this.nasTestMsg = { ...this.nasTestMsg, [i]: e.detail || '连接失败' };
        }
      } catch {
        this.nasTestOk = { ...this.nasTestOk, [i]: false };
        this.nasTestMsg = { ...this.nasTestMsg, [i]: '网络错误' };
      }
      this.nasTestingIdx = -1;
      setTimeout(() => { this.nasTestMsg = { ...this.nasTestMsg, [i]: '' }; }, 5000);
    },

    async addNasToLibrary(nasIdx, remotePath) {
      this.wdError = '';
      if (this.nasIsArchived(nasIdx, remotePath)) {
        this.wdError = '该文件已归档，请在归档库恢复；试听不会改变归档状态。';
        return false;
      }
      const nasName = this.settings.nas_list?.[nasIdx]?.name || '';
      const name = remotePath.split('/').pop();
      try {
        const response = await fetch('/api/library/nas', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ nas_idx: Number(nasIdx), nas_name: nasName, path: remotePath, name }),
        });
        if (!response.ok) throw new Error(await response.text());
        await this.loadLibrary();
        return true;
      } catch (error) {
        this.wdError = '加入文件库失败：' + error.message;
        return false;
      }
    },

    nasIsInLibrary(nasIdx, path) {
      return this.libraryItems.some(f => f.type === 'nas' && !f.archived
        && Number(f.nas_idx) === Number(nasIdx) && f.path === path);
    },

    nasIsArchived(nasIdx, path) {
      return this.archiveItems.some(f => f.type === 'nas'
        && Number(f.nas_idx) === Number(nasIdx) && f.path === path);
    },

    nasIsTranscribed(nasIdx, path) {
      const entry = this.libraryItems.find(f => f.type === 'nas' && !f.archived
        && Number(f.nas_idx) === Number(nasIdx) && f.path === path);
      return entry ? entry.transcribed : false;
    },

    isAudio(name) {
      return /\.(mp3|wav|m4a|mp4|flac|ogg|aac|mkv|avi|mov|webm)$/i.test(name);
    },

    isPdf(name) {
      return /\.pdf$/i.test(name);
    },

    openPdf(nasIdx, path) {
      const url = `/api/webdav/pdf?nas_idx=${nasIdx}&path=${encodeURIComponent(path)}`;
      window.open(url, '_blank');
    },


    // ── 工具函数 ──────────────────────────────────────────
    get filteredLibraryItems() {
      const query = this.librarySearch.trim().toLocaleLowerCase();
      const items = this.libraryItems.filter(f => (this.libraryFilter === 'all'
        || this.libraryFilter === 'transcribed' && f.transcribed
        || this.libraryFilter === 'untranscribed' && !f.transcribed)
        && (!query || [f.name, f.nas_name, f.library_folder].filter(Boolean).join(' ').toLocaleLowerCase().includes(query)));
      return this.sortLibraryItems(items);
    },

    async cleanupCache() {
      const r = await fetch('/api/files/cache/cleanup', { method: 'POST' });
      this.cleanupResult = await r.json();
      await this.loadLibrary();
      setTimeout(() => this.cleanupResult = null, 5000);
    },

    formatTime(seconds) {
      if (!seconds || isNaN(seconds)) return '0:00';
      const m = Math.floor(seconds / 60);
      const s = Math.floor(seconds % 60).toString().padStart(2, '0');
      return `${m}:${s}`;
    },

    formatBytes(bytes) {
      if (bytes < 1024) return bytes + ' B';
      if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
      return (bytes / 1024 / 1024).toFixed(1) + ' MB';
    },
  };
  Object.defineProperties(state, Object.getOwnPropertyDescriptors(libraryUI()));
  Object.defineProperties(state, Object.getOwnPropertyDescriptors(executionUI()));
  Object.defineProperties(state, Object.getOwnPropertyDescriptors(jobsUI()));
  Object.defineProperties(state, Object.getOwnPropertyDescriptors(normalProgressUI()));
  Object.defineProperties(state, Object.getOwnPropertyDescriptors(textEditorUI()));
  Object.defineProperties(state, Object.getOwnPropertyDescriptors(aiReviewUI()));
  Object.defineProperties(state, Object.getOwnPropertyDescriptors(translationUI()));
  return Object.defineProperties(state, Object.getOwnPropertyDescriptors(intensiveUI()));
}
