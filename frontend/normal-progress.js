// Browser-local ordinary playback positions, independent of intensive practice.
function normalProgressUI() {
  return {
    _normalFileKey: '',
    _normalProgressReady: false,
    _normalLastSavedAt: 0,
    _normalRestoreTime: 0,
    _normalRestoreDuration: 0,
    _normalRestoring: false,

    normalFileKey() {
      if (!this.currentFile) return '';
      if (this._currentNasIdx === null) return JSON.stringify(['local', this.currentFile]);
      const nas = this.settings.nas_list?.[Number(this._currentNasIdx)];
      return JSON.stringify(['nas', nas?.url || '', nas?.username || '', Number(this._currentNasIdx), this._currentNasPath]);
    },

    _normalPositions() {
      try {
        const positions = JSON.parse(localStorage.getItem('listener.normal-positions.v1') || '{}');
        return positions && typeof positions === 'object' && !Array.isArray(positions) ? positions : {};
      } catch { return {}; }
    },

    prepareNormalFile() {
      this.saveNormalPosition(true);
      this._normalProgressReady = false;
      this._normalFileKey = '';
      this._normalRestoring = false;
      this._normalRestoreTime = 0;
      this.currentTime = 0;
      this.duration = 0;
    },

    beginNormalFile() {
      this._normalFileKey = this.normalFileKey();
      const saved = this._normalPositions()[this._normalFileKey];
      this._normalRestoreTime = Number.isFinite(saved?.time) && saved.time >= 0 ? saved.time : 0;
      this._normalRestoreDuration = Number.isFinite(saved?.duration) ? saved.duration : 0;
      this._normalLastSavedAt = 0;
      // Audio metadata applies the seek. Showing the pending position allows
      // cached segment loading to highlight the correct sentence immediately.
      this.currentTime = this._normalRestoreTime;
      this._normalRestoring = true;
      this.highlightNormalPosition();
    },

    restoreNormalPosition() {
      if (!this._normalFileKey || this.normalFileKey() !== this._normalFileKey || !this._normalRestoring) return;
      const duration = this._audio.duration;
      if (!Number.isFinite(duration) || duration <= 0) return;
      let time = this._normalRestoreTime;
      // A replacement file with a substantially different duration must not
      // inherit the old file's seek. Positions at EOF reopen at the beginning.
      if (this._normalRestoreDuration > 0 && Math.abs(duration - this._normalRestoreDuration) > Math.max(2, duration * 0.02)) time = 0;
      if (time >= duration - 0.05) time = 0;
      this._normalRestoreTime = Math.min(Math.max(0, time), duration);
      this._normalRestoring = false;
      this._normalProgressReady = !this.intensiveMode;
      this.currentTime = this._normalRestoreTime;
      if (!this.intensiveMode) this._audio.currentTime = this._normalRestoreTime;
      this.highlightNormalPosition();
    },

    highlightNormalPosition() {
      if (this.intensiveMode || !this.segments.length) return;
      const time = this.currentTime;
      let idx = this.segments.findIndex(segment => time < segment.end);
      if (idx < 0) idx = this.segments.length - 1;
      this.currentSegIdx = Math.max(0, idx);
    },

    saveNormalPosition(force = false, finished = false) {
      if (this.intensiveMode || this._normalRestoring || !this._normalProgressReady || !this._normalFileKey) return;
      if (this.normalFileKey() !== this._normalFileKey) return;
      const duration = this._audio.duration;
      if (!Number.isFinite(duration) || duration <= 0) return;
      if (!this._clipActive && this._audio.seeking) return;
      const time = finished ? 0 : this._clipActive ? this.currentTime : this._audio.currentTime;
      if (!Number.isFinite(time) || time < 0) return;
      const timestamp = Date.now();
      if (!force && timestamp - this._normalLastSavedAt < 3000) return;
      this._normalLastSavedAt = timestamp;
      const positions = this._normalPositions();
      positions[this._normalFileKey] = { time: Math.min(time, duration), duration, updated: timestamp };
      const keys = Object.keys(positions).sort((a, b) => (positions[b]?.updated || 0) - (positions[a]?.updated || 0));
      for (const key of keys.slice(500)) delete positions[key];
      try { localStorage.setItem('listener.normal-positions.v1', JSON.stringify(positions)); } catch { /* Playback still works without storage. */ }
    },

    initNormalProgress() {
      if (typeof window !== 'undefined') window.addEventListener('pagehide', () => this.saveNormalPosition(true));
    },

    closePlayer() {
      this._stopAll();
      this._clearClipCache();
      if (this.transcribePoll) { clearInterval(this.transcribePoll); this.transcribePoll = null; }
      this._normalFileKey = '';
      this._normalProgressReady = false;
      this._normalRestoring = false;
      this.currentFile = '';
      this.segments = [];
      this.currentSegIdx = 0;
      this.currentTime = 0;
    },
  };
}