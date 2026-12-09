function executionUI() {
  return {
    executionConfig: {node_name:'Listener',receive_enabled:false,remote_name:'R720',remote_host:'',remote_port:19080,
      remote_scheme:'http',default_mode:'local',parallel_enabled:false,workers:1,cpu_threads:4,max_pending:128,max_media_mb:1024,retention_hours:24},
    executionBusy:false,executionError:'',executionMessage:'',_executionNodeId:'',
    async loadExecutionConfig() {
      try {
        const r=await fetch('/api/execution/config');
        if(r.ok)this.executionConfig={...this.executionConfig,...await r.json()};
        const info=await fetch('/api/compute/info');
        if(info.ok)this._executionNodeId=(await info.json()).node_id;
      } catch(error) { this.executionError='无法读取执行设置：'+error.message; }
    },
    async saveExecutionConfig(test=false) {
      if(this.executionBusy)return;
      this.executionBusy=true;this.executionError='';this.executionMessage='';
      try {
        const r=await fetch(test?'/api/execution/test':'/api/execution/config',{method:test?'POST':'PUT',
          headers:{'Content-Type':'application/json'},body:JSON.stringify(this.executionConfig)});
        const d=await r.json();if(!r.ok)throw new Error(d.detail||'执行设置无效');
        if(!test)this.executionConfig=d;
        this.executionMessage=test?`远端可连接：${d.node_name}，计算并发 ${d.workers}；NAS配置${d.nas_match?'一致':'不一致，请核对'}；不启动识别。`:'执行设置已保存。';
      } catch(error) { this.executionError=error.message; }
      finally {this.executionBusy=false;}
    },
    executionLabel(job) {
      const mode={local:'本机',remote:'远端',auto:'自动'}[job.execution]||'本机';
      const actual=job.execution_actual==='local'?'本机执行':job.execution_actual==='remote'?'远端执行':'未派发';
      return `${mode} → ${actual}${job.execution_node?' · '+job.execution_node:''}`;
    },
  };
}