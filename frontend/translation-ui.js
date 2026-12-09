// Translation is generated only on explicit paid action. Toggles never call AI.
function translationUI() {
  return {
    showChinese:false, clozeShowChinese:false, translationRows:[], translationSource:[],
    translationBusy:false, translationError:'', translationMessage:'', translationRequest:null,
    _translationToken:0, _translationTimer:null,

    initTranslations() {
      try {
        this.showChinese=localStorage.getItem('listener.chinese.normal.v1')==='true';
        this.clozeShowChinese=localStorage.getItem('listener.chinese.cloze.v1')==='true';
      } catch { /* Default off when storage blocked. */ }
      if(this.$watch)this.$watch('segments',()=>this.loadTranslations());
    },
    toggleChinese(cloze=false) {
      if(cloze)this.clozeShowChinese=!this.clozeShowChinese;
      else this.showChinese=!this.showChinese;
      try {localStorage.setItem(cloze?'listener.chinese.cloze.v1':'listener.chinese.normal.v1',
                                String(cloze?this.clozeShowChinese:this.showChinese));}catch{}
    },
    segmentChinese(index) {
      return this.translationSource[index]===this.segments[index]?.text?this.translationRows[index]||'':'';
    },
    translationUsage() {
      const d=this.translationRequest?.diagnostics;
      if(!d)return '';
      return [['elapsed_seconds','耗时（秒）'],['prompt_tokens','输入token'],['completion_tokens','输出token'],['finish_reason','结束原因']]
        .filter(([k])=>d[k]!==undefined).map(([k,label])=>`${label}：${d[k]}`).join('；');
    },
    clearTranslationSession() {
      this._translationToken++;
      if(this._translationTimer)clearTimeout(this._translationTimer);
      this._translationTimer=null;this.translationRows=[];this.translationSource=[];
      this.translationRequest=null;this.translationBusy=false;this.translationError='';this.translationMessage='';
    },
    async loadTranslations() {
      if(!this.currentFile||!this.segments.length){this.clearTranslationSession();return;}
      const key=this.normalFileKey(), token=++this._translationToken;
      if(this._translationTimer)clearTimeout(this._translationTimer);
      this._translationTimer=null;
      const source=this.segments.map(s=>s.text);
      try {
        const r=await fetch('/api/ai/translations/status',{method:'POST',headers:{'Content-Type':'application/json'},
                           body:JSON.stringify(this.aiIdentity())});
        const d=await r.json();
        if(token!==this._translationToken||key!==this.normalFileKey())return;
        if(!r.ok){this.translationRows=[];this.translationSource=[];return;}
        if(!Array.isArray(d.translations)||d.translations.length!==source.length
           ||!d.translations.every(t=>typeof t==='string')||JSON.stringify(d.source_texts)!==JSON.stringify(source)
           ||JSON.stringify(source)!==JSON.stringify(this.segments.map(s=>s.text)))return;
        this.translationSource=d.source_texts;this.translationRows=d.translations;
        this.translationRequest=d.request||null;this.translationBusy=d.request?.status==='processing';
        this.translationError='';
        if(this.translationBusy)this.pollTranslation(d.request.id,token,key);
        else if(d.request?.status==='error')this.translationError=d.request.error;
      }catch(error){if(token===this._translationToken)this.translationError='无法读取译文：'+error.message;}
    },
    async startTranslation(force=false) {
      if(!this.currentFile||!this.segments.length||this.translationBusy)return;
      if(!confirm(`将「${this.currentFile}」的英文全文发送给DeepSeek翻译${force?'（重新生成所有行）':'（已有有效译文不重复生成）'}？可能产生费用，不发送媒体或词时间、不改变英文分句。`))return;
      const key=this.normalFileKey(),token=++this._translationToken;
      this.translationBusy=true;this.translationError='';this.translationMessage='';
      try {
        const r=await fetch('/api/ai/translations',{method:'POST',headers:{'Content-Type':'application/json'},
                     body:JSON.stringify({...this.aiIdentity(),force})});const d=await r.json();
        if(token!==this._translationToken||key!==this.normalFileKey())return;
        if(!r.ok)throw new Error(typeof d.detail==='string'?d.detail:'翻译请求失败');
        if(d.status==='cached'){
          this.translationSource=d.source_texts;this.translationRows=d.translations;this.translationBusy=false;
          this.translationMessage='已有译文已读取，没有再次调用API。';return;
        }
        this.translationRequest=d;await this.pollTranslation(d.id,token,key);
      }catch(error){if(token===this._translationToken){this.translationBusy=false;this.translationError=error.message;}}
    },
    async pollTranslation(id,token,key) {
      try {
        const r=await fetch('/api/ai/translations/'+encodeURIComponent(id));const d=await r.json();
        if(token!==this._translationToken||key!==this.normalFileKey())return;
        if(!r.ok)throw new Error(typeof d.detail==='string'?d.detail:'读取翻译状态失败');
        this.translationRequest=d;
        if(d.status==='processing'){
          this._translationTimer=setTimeout(()=>this.pollTranslation(id,token,key),1500);return;
        }
        this.translationBusy=false;
        if(d.status==='error'){this.translationError=d.error;return;}
        this.translationMessage=`译文已保存（本次 ${d.translated_count} 行）；可自行开启中文显示。`;
        await this.loadTranslations();
      }catch(error){if(token===this._translationToken){this.translationBusy=false;this.translationError=error.message;}}
    },
  };
}