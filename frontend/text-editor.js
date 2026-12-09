// One persisted segment.text supplies normal playback, copying, export and cloze.
function textEditorUI() {
  return {
    textEditorOpen: false,
    textEditorBusy: false,
    textEditorError: '',
    textEditorDraft: '',
    textEditorIdx: -1,
    textEditorMessage: '',
    _textEditorTarget: null,
    _textEditorToken: 0,

    openTextEditor(idx) {
      const segment = this.segments[idx];
      if (!segment || this.transcribeStatus === 'processing') return;
      this.closeAIReview();
      this._pause();
      this._textEditorToken++;
      this.textEditorBusy = false;
      this.textEditorMessage = '';
      this.textEditorError = '';
      this.textEditorIdx = idx;
      this.textEditorDraft = segment.text;
      this._textEditorTarget = {
        key: this.normalFileKey(), segment,
        request: { type: this._currentNasIdx === null ? 'local' : 'nas',
          name: this._currentNasIdx === null ? this.currentFile : '',
          nas_idx: this._currentNasIdx === null ? -1 : Number(this._currentNasIdx),
          path: this._currentNasIdx === null ? '' : this._currentNasPath,
          segment_id: idx, expected_text: segment.text, expected_start: segment.start,
          expected_end: segment.end, expected_revision: segment.text_revision || 0 },
      };
      this.textEditorOpen = true;
      this.$nextTick(() => document.getElementById('sentence-text-input')?.focus());
    },

    closeTextEditor() {
      this._textEditorToken++;
      this.textEditorOpen = false;
      this.textEditorBusy = false;
      this.textEditorError = '';
      this._textEditorTarget = null;
    },

    get textEditorOriginal() {
      const segment = this._textEditorTarget?.segment;
      return segment?.original_text ?? segment?.text ?? '';
    },

    get hasManualTextEdits() {
      return this.segments.some(segment => segment.text_edited);
    },

    async saveTextCorrection(restore = false) {
      const target = this._textEditorTarget;
      if (this.textEditorBusy || !target) return;
      if (target.key !== this.normalFileKey() || target.segment !== this.segments[this.textEditorIdx]) {
        this.closeTextEditor(); return;
      }
      if (!restore && !this.textEditorDraft.trim()) {
        this.textEditorError = '句子文本不能为空。'; return;
      }
      if (restore && !confirm('恢复最初的识别原文？本句的手工修改将撤销，时间边界不变。')) return;
      const token = this._textEditorToken;
      this.textEditorBusy = true;
      this.textEditorError = '';
      try {
        const response = await fetch('/api/segments/text', { method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ ...target.request, text: this.textEditorDraft, restore_original: restore }) });
        const result = await response.json();
        if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '保存失败，请检查文本或重新打开文件。');
        if (token !== this._textEditorToken || target.key !== this.normalFileKey()
          || target.segment !== this.segments[target.request.segment_id]) return;
        if (!result.segment || typeof result.segment.text !== 'string') throw new Error('保存响应无效，请重新打开文件核对。');
        this.segments[target.request.segment_id] = result.segment;
        this.loadTranslations();
        // No cloze UI/rules change. Forget pre-generated answers for this sentence
        // so the next practice reads the newly saved shared text.
        if (this.currentSegIdx === target.request.segment_id) {
          this.resetIntensiveSession();
          if (this.intensiveMode && this.activeListeningRound.mode === 'cloze') this.prepareCloze();
        }
        this._copyToken++;
        this.copiedSegmentIdx = -1;
        this.copyMessage = '';
        this.closeTextEditor();
        this.textEditorMessage = restore ? '已恢复识别原文，音频和时间边界不变。' : '文本已保存，复制、导出和下一次挖空使用修正后的文本。';
      } catch (error) {
        if (token === this._textEditorToken) this.textEditorError = error.message;
      } finally {
        if (token === this._textEditorToken) this.textEditorBusy = false;
      }
    },
  };
}