// AI adjusts only boundaries; preview/application are separate explicit actions.
function aiReviewUI() {
  return {
    aiConfig: { base_url: 'https://api.deepseek.com', model: 'deepseek-flash', timeout: 300,
      thinking: 'enabled', reasoning_effort: 'low', max_tokens: 32768, has_api_key: false },
    aiKeyDraft: '', aiClearKey: false, aiConfigBusy: false, aiConfigMessage: '', aiConfigError: '',
    aiOpen: false, aiBusy: false, aiError: '', aiMessage: '', aiPreview: null, aiRestoreAvailable: false,
    _aiTarget: null, _aiToken: 0, _aiTimer: null,
    aiOnlyChanges: true, aiLocateNumber: '', aiSelectedRow: -1, aiLocateError: '',
    aiAudioBusy: false, aiAudioSegment: -1, _aiAudioRequest: null, _aiAudioUrl: null,

    get aiPending() {
      return this.aiPreview?.status === 'ready' && this.aiPreview?.save_state !== 'stale';
    },

    get aiSaveLabel() {
      if (this.aiPreview?.save_state === 'stale') return '结果已过期：正式分句或文件配置已变化，不能覆盖';
      if (this.aiPreview?.save_state === 'saved' || this.aiPreview?.status === 'applied') return '已保存：普通播放、复读和挖空已使用当前结果';
      if (this.aiPending) return '待应用：下方是预览，正式分句尚未改变';
      return this.aiPreview?.status === 'processing' ? '正在生成预览，正式分句未改变' : '';
    },

    async loadAIConfig() {
      try {
        const response = await fetch('/api/ai/config');
        if (!response.ok) throw new Error('无法读取 AI 设置');
        this.aiConfig = { ...this.aiConfig, ...await response.json() };
      } catch (error) { this.aiConfigError = error.message; }
    },

    async saveAIConfig() {
      if (this.aiConfigBusy) return;
      this.aiConfigBusy = true; this.aiConfigError = ''; this.aiConfigMessage = '';
      try {
        const response = await fetch('/api/ai/config', { method: 'PUT', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ base_url: this.aiConfig.base_url, model: this.aiConfig.model,
            timeout: Number(this.aiConfig.timeout), thinking: this.aiConfig.thinking,
            reasoning_effort: this.aiConfig.reasoning_effort, max_tokens: Number(this.aiConfig.max_tokens),
            api_key: this.aiKeyDraft || null, clear_api_key: this.aiClearKey }) });
        const result = await response.json();
        if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'AI 设置格式无效');
        this.aiConfig = result;
        this.aiConfigMessage = 'AI 设置已保存。API Key 不会回显，空白表示保留已保存的 Key。';
      } catch (error) { this.aiConfigError = error.message; }
      finally { this.aiKeyDraft = ''; this.aiClearKey = false; this.aiConfigBusy = false; }
    },

    aiDiagnosticSummary() {
      const d = this.aiPreview?.diagnostics;
      if (!d || typeof d !== 'object') return '';
      const parts = [];
      if (d.thinking === 'enabled') parts.push('思考：' + ({ low: '低', high: '高', max: '最高' }[d.reasoning_effort] || '开启'));
      else if (d.thinking === 'disabled') parts.push('思考：关闭');
      if (Number.isFinite(d.max_tokens)) parts.push(`输出上限 ${d.max_tokens} token`);
      if (Number.isFinite(d.elapsed_seconds)) parts.push(`耗时 ${d.elapsed_seconds} 秒`);
      if (d.finish_reason) parts.push(`结束原因：${d.finish_reason}`);
      if (Number.isFinite(d.http_status)) parts.push(`HTTP ${d.http_status}`);
      for (const [field, label] of [['prompt_tokens', '输入'], ['completion_tokens', '输出（含思考）'], ['reasoning_tokens', '其中思考']]) {
        if (Number.isFinite(d[field])) parts.push(`${label} ${d[field]} token`);
      }
      return parts.join('；');
    },

    get aiComparisonRows() {
      const rows = this.aiPreview?.presentation?.rows || [];
      return this.aiOnlyChanges ? rows.filter(row => row.kind !== 'unchanged') : rows;
    },

    aiNumbers(items) {
      const numbers = items.map(item => typeof item === 'number' ? item : item.number);
      if (!numbers.length) return '';
      if (numbers.length === 1) return String(numbers[0]);
      return numbers.every((n, i) => !i || n === numbers[i-1]+1)
        ? `${numbers[0]}–${numbers.at(-1)}` : numbers.join('、');
    },

    aiChangeLabel(row) {
      return { unchanged: '未调整', merge: '合并', split: '拆分', resegment: '移动边界 / 重新组合' }[row.kind] || '调整';
    },

    aiPreciseTime(seconds) {
      if (!Number.isFinite(seconds) || seconds < 0) return '';
      const ticks = Math.round(seconds * 100);
      return `${Math.floor(ticks/6000)}:${String(Math.floor(ticks/100)%60).padStart(2,'0')}.${String(ticks%100).padStart(2,'0')}`;
    },

    focusAIComparison(rowId) {
      const row = this.aiPreview?.presentation?.rows?.find(row => row.id === rowId);
      if (!row) return;
      this.aiSelectedRow = rowId; this.aiLocateError = '';
      if (row.kind === 'unchanged') this.aiOnlyChanges = false;
      this.$nextTick(() => document.getElementById(`ai-comparison-${rowId}`)?.scrollIntoView({ block: 'nearest' }));
    },

    locateAIOriginal() {
      const number = Number(this.aiLocateNumber);
      const row = Number.isInteger(number) && number > 0
        ? this.aiPreview?.presentation?.rows?.find(row => row.before.some(seg => seg.number === number)) : null;
      if (!row) { this.aiLocateError = '请输入有效的原段号。'; return; }
      this.focusAIComparison(row.id);
    },

    async editAIPreview(action, number = 1) {
      const target = this._aiTarget;
      if (!target || this.aiBusy || !this.aiPending || target.key !== this.normalFileKey()) return;
      this.stopAIPreviewAudio();
      const token = this._aiToken;
      this.aiBusy = true; this.aiError = ''; this.aiMessage = '';
      try {
        const response = await fetch('/api/ai/preview/edit', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ ...target.identity, review_id: this.aiPreview.id,
            expected_revision: this.aiPreview.revision ?? 0, action, segment_id: number-1 }) });
        const result = await response.json();
        if (token !== this._aiToken || target.key !== this.normalFileKey()) return;
        if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '预览调整失败');
        this.aiPreview = result; this.aiSelectedRow = -1;
        this.aiMessage = action === 'merge' ? '已合并预览中的相邻段；尚未保存到正式分句。确认后点击应用 AI 分句。'
          : action === 'undo' ? '已撤销上一次预览合并，正式分句未改变。' : '已恢复最初的 AI 建议，正式分句未改变。';
      } catch (error) { if (token === this._aiToken) this.aiError = error.message; }
      finally { if (token === this._aiToken) this.aiBusy = false; }
    },

    stopAIPreviewAudio() {
      if (this._aiAudioRequest) this._aiAudioRequest.abort();
      this._aiAudioRequest = null;
      const audio = document.getElementById('ai-preview-audio');
      if (audio) { audio.pause(); audio.removeAttribute('src'); audio.load(); }
      if (this._aiAudioUrl) URL.revokeObjectURL(this._aiAudioUrl);
      this._aiAudioUrl = null; this.aiAudioBusy = false; this.aiAudioSegment = -1;
    },

    async playAIPreview(number) {
      const target = this._aiTarget;
      if (!target || this.aiBusy || target.key !== this.normalFileKey() || this.aiPreview?.save_state === 'stale') return;
      this._pause(); this.stopAIPreviewAudio(); this.aiError = '';
      const controller = new AbortController(); this._aiAudioRequest = controller;
      this.aiAudioBusy = true; this.aiAudioSegment = number;
      const token = this._aiToken;
      try {
        const response = await fetch('/api/ai/preview/segment', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          signal: controller.signal, body: JSON.stringify({ ...target.identity, review_id: this.aiPreview.id,
            expected_revision: this.aiPreview.revision ?? 0, segment_id: number-1 }) });
        if (!response.ok) {
          const error = await response.json(); throw new Error(typeof error.detail === 'string' ? error.detail : '试听失败');
        }
        const blob = await response.blob();
        if (token !== this._aiToken || controller !== this._aiAudioRequest || target.key !== this.normalFileKey()) return;
        const audio = document.getElementById('ai-preview-audio');
        this._aiAudioUrl = URL.createObjectURL(blob); audio.src = this._aiAudioUrl;
        audio.playbackRate = 1; audio.load(); await audio.play();
      } catch (error) {
        if (token === this._aiToken && controller === this._aiAudioRequest && error.name !== 'AbortError') {
          this.aiError = '建议段试听失败：' + error.message;
        }
      } finally {
        if (token === this._aiToken && controller === this._aiAudioRequest) this.aiAudioBusy = false;
      }
    },

    aiIdentity() {
      return { type: this._currentNasIdx === null ? 'local' : 'nas',
        name: this._currentNasIdx === null ? this.currentFile : '',
        nas_idx: this._currentNasIdx === null ? -1 : Number(this._currentNasIdx),
        path: this._currentNasIdx === null ? '' : this._currentNasPath };
    },

    async openAIReview() {
      if (!this.currentFile || !this.segments.length) return;
      this._pause(); this.closeTextEditor(); this.closeAIReview();
      this.aiOpen = true; this.aiError = ''; this.aiMessage = ''; this.aiPreview = null;
      this.aiOnlyChanges = true; this.aiSelectedRow = -1; this.aiLocateNumber = ''; this.aiLocateError = '';
      this._aiTarget = { key: this.normalFileKey(), identity: this.aiIdentity() };
      const target = this._aiTarget, token = this._aiToken;
      this.aiRestoreAvailable = false;
      try {
        const response = await fetch('/api/ai/history', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(target.identity) });
        const result = await response.json();
        if (token !== this._aiToken) return;
        if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '无法读取分句历史');
        this.aiRestoreAvailable = !!result.available;
        if (result.preview) {
          this.aiPreview = result.preview;
          if (result.preview.save_state === 'saved') this.aiMessage = '此文件的结果已保存，无需再次应用。';
          if (result.preview.status === 'processing') {
            this.aiBusy = true;
            await this.pollAIReview(result.preview.id, token);
          } else if (result.preview.status === 'error') this.aiError = result.preview.error;
        }
      } catch (error) { if (token === this._aiToken) this.aiError = error.message; }
    },

    closeAIReview() {
      this.stopAIPreviewAudio();
      this._aiToken++;
      if (this._aiTimer) clearTimeout(this._aiTimer);
      this._aiTimer = null; this.aiOpen = false; this.aiBusy = false; this._aiTarget = null;
    },

    async startAIReview() {
      const target = this._aiTarget;
      if (!target || this.aiBusy || target.key !== this.normalFileKey()) return;
      if (!confirm('将整篇转录文字和必要时间信息发送给 DeepSeek，可能产生 API 费用；不上传媒体或 NAS 凭据。仅生成预览，不自动覆盖。继续？')) return;
      this.stopAIPreviewAudio();
      const token = this._aiToken;
      this.aiBusy = true; this.aiError = ''; this.aiMessage = ''; this.aiPreview = null;
      this.aiSelectedRow = -1; this.aiLocateError = '';
      try {
        const response = await fetch('/api/ai/reviews', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(target.identity) });
        const result = await response.json();
        if (token !== this._aiToken || target.key !== this.normalFileKey()) return;
        if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'AI 校验请求失败');
        this.aiPreview = result;
        await this.pollAIReview(result.id, token);
      } catch (error) {
        if (token === this._aiToken) { this.aiError = error.message; this.aiBusy = false; }
      }
    },

    async pollAIReview(identifier, token) {
      try {
        const response = await fetch('/api/ai/reviews/' + encodeURIComponent(identifier));
        const result = await response.json();
        if (token !== this._aiToken || !this.aiOpen || this._aiTarget?.key !== this.normalFileKey()) return;
        if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '无法读取 AI 状态');
        this.aiPreview = result;
        if (result.status === 'processing') {
          this._aiTimer = setTimeout(() => this.pollAIReview(identifier, token), 1500); return;
        }
        this.aiBusy = false;
        if (result.status === 'error') this.aiError = result.error;
      } catch (error) { if (token === this._aiToken) { this.aiError = error.message; this.aiBusy = false; } }
    },

    async applyAIReview(restore = false) {
      const target = this._aiTarget;
      if (!target || this.aiBusy || target.key !== this.normalFileKey()) return;
      if (restore ? !this.aiRestoreAvailable : !this.aiPending) return;
      if (!confirm(restore ? `恢复「${this.currentFile}」最近一次 AI 应用前的分句？`
        : `保存「${this.currentFile}」的当前预览（${this.aiPreview.candidate.length} 段，含手工合并）？原结果会保留供恢复，播放及挖空将使用新分段。`)) {
        this.aiMessage = restore ? '已取消恢复，正式分句未改变。' : '已取消保存：预览仍待应用，正式分句未改变。';
        return;
      }
      this.stopAIPreviewAudio();
      const token = this._aiToken;
      this.aiBusy = true; this.aiError = '';
      try {
        const response = await fetch(restore ? '/api/ai/restore' : '/api/ai/apply', { method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(restore ? target.identity : { ...target.identity, review_id: this.aiPreview.id,
            expected_revision: this.aiPreview.revision ?? 0 }) });
        const result = await response.json();
        if (token !== this._aiToken || target.key !== this.normalFileKey()) return;
        if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '保存失败');
        if (!Array.isArray(result.segments) || !result.segments.length) throw new Error('分句响应无效，请重新打开核对');
        // Do not call _stopAll(): it closes the dialog and used to hide success.
        this._pause(); this._seekToken++; this.currentRepeat = 1;
        this._clearClipCache(); this.resetIntensiveSession();
        this.segments = result.segments; this.currentSegIdx = 0; this.transcribeStatus = 'done';
        this.loadTranslations();
        this.highlightNormalPosition();
        if (this.intensiveMode && this.activeListeningRound.mode === 'cloze') this.prepareCloze();
        this.aiPreview = restore ? null : result.review || { ...this.aiPreview, status: 'applied', save_state: 'saved' };
        this.aiRestoreAvailable = !restore && result.status !== 'unchanged';
        this.aiMessage = restore ? `「${this.currentFile}」已恢复 AI 前分句，当前 ${result.segments.length} 段。`
          : result.status === 'unchanged' ? `「${this.currentFile}」已确认保存；边界未变化，原文件保持不变。`
          : `「${this.currentFile}」已保存成功，当前 ${result.segments.length} 段；普通播放、复读及挖空已更新。`;
        await this.loadLibrary();
      } catch (error) { if (token === this._aiToken) this.aiError = error.message; }
      finally { if (token === this._aiToken) this.aiBusy = false; }
    },
  };
}