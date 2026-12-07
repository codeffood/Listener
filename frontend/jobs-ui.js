function jobsUI() {
  return {
    jobsReportOpen: false,
    jobsReport: { jobs: [], active: [], counts: {}, total: 0 },
    jobsFilter: 'all',
    jobsPage: 1,
    jobsBusy: false,
    jobsError: '',
    jobsNotice: '',
    batchIncludeChildren: false,
    _jobsPoll: null,
    _jobsLoading: false,
    _jobsSnapshot: '',
    _jobsDisposed: false,
    jobsSelected: [], jobsSelecting: false, jobsBulkResults: [],

    async loadJobs() {
      if (this._jobsLoading) return;
      this._jobsLoading = true;
      try {
        const response = await fetch(`/api/jobs?status=${this.jobsFilter}&offset=${(this.jobsPage - 1) * 25}&limit=25`);
        if (!response.ok) throw new Error(await response.text());
        const report = await response.json();
        if (this._jobsDisposed) return;
        if (!Array.isArray(report.jobs) || !Array.isArray(report.active)) throw new Error('任务报表响应不正确');
        this.jobsReport = report;
        if (this.jobsPage > this.jobsPageCount) {
          this.jobsPage = this.jobsPageCount;
          this._jobsLoading = false;
          await this.loadJobs();
          return;
        }
        const active = {};
        for (const job of report.active) {
          if(job.type==='local'||job.type==='nas')active[job.type === 'local' ? job.name : job.path] = true;
        }
        this.transcribingFiles = active;
        const snapshot = JSON.stringify([report.active.map(j => [j.id, j.status]), report.counts]);
        if (this._jobsSnapshot && snapshot !== this._jobsSnapshot) await this.loadLibrary();
        this._jobsSnapshot = snapshot;
        this.jobsError = '';
      } catch (error) { this.jobsError = '任务报表：' + error.message; }
      finally { this._jobsLoading = false; }
    },

    initJobPolling() {
      this._jobsDisposed = false;
      if (this._jobsPoll) clearInterval(this._jobsPoll);
      this._jobsPoll = setInterval(() => this.loadJobs(), 3000);
      if (typeof window !== 'undefined') window.addEventListener('pagehide', () => {
        this._jobsDisposed = true;
        if (this._jobsPoll) clearInterval(this._jobsPoll);
        this._jobsPoll = null;
      });
      if (typeof window !== 'undefined') window.addEventListener('pageshow', () => {
        if (!this._jobsPoll) this.initJobPolling();
      }, { once: true });
      return this.loadJobs();
    },

    get jobsActiveCount() { return (this.jobsReport.counts.queued || 0) + (this.jobsReport.counts.processing || 0) + (this.jobsReport.counts.remote_wait||0); },
    get jobsPageCount() { return Math.max(1, Math.ceil(this.jobsReport.total / 25)); },
    jobStatusLabel(status) { return { queued: '等待中', processing: '处理中',remote_wait:'远端等待/连接中断', done: '成功', error: '失败', cancelled: '已取消' }[status] || status; },
    fileJobLabel(type, name, path, nasIdx) {
      const job = this.jobsReport.active.find(j => j.type === type && (type === 'local' ? j.name === name : j.path === path && Number(j.nas_idx) === Number(nasIdx)));
      return job?.status === 'queued' ? '排队中…' : job?.status === 'processing' ? '分句中…' : job?.status === 'remote_wait' ? '远端等待…' : '分句';
    },
    jobElapsed(seconds) { return seconds < 60 ? `${Math.max(0, Math.floor(seconds))} 秒` : `${Math.floor(seconds / 60)} 分 ${Math.floor(seconds % 60)} 秒`; },
    jobTime(value) { return value ? new Date(value).toLocaleString() : '—'; },

    async openJobsReport() {
      this.jobsReportOpen = true;
      await this.loadJobs();
    },

    async setJobsFilter(value) { this.jobsFilter = value; this.jobsPage = 1; await this.loadJobs(); },
    async setJobsPage(value) { this.jobsPage = Math.max(1, Math.min(this.jobsPageCount, value)); await this.loadJobs(); },

    async submitFolderTranscription() {
      if (this.jobsBusy) return;
      const folder=this.libraryFolder,includeChildren=this.batchIncludeChildren;
      this.jobsBusy = true;
      this.jobsError = '';
      try {
        const response = await fetch('/api/jobs/folder', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ folder, include_children: includeChildren }) });
        if (!response.ok) throw new Error(await response.text());
        const result = await response.json();
        this.jobsNotice = `已加入 ${result.submitted} 个任务；${result.skipped} 个已有分句，${result.duplicates} 个已在队列。`;
        this.jobsFilter = 'all';
        this.jobsPage = 1;
        await this.openJobsReport();
      } catch (error) { this.jobsError = error.message; }
      finally { this.jobsBusy = false; }
    },

    async submitTranscription(item) {
      const endpoint = item.type === 'local' ? `/api/files/transcribe/${encodeURIComponent(item.name)}` : '/api/webdav/nas/transcribe';
      try {
        const response = await fetch(endpoint, { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(item.type === 'local' ? {} : { nas_idx: Number(item.nas_idx), path: item.path }) });
        if (!response.ok) throw new Error(await response.text());
        const data = await response.json();
        if (data.status === 'processing') {
          this.transcribingFiles = { ...this.transcribingFiles, [item.type === 'local' ? item.name : item.path]: true };
          this.jobsNotice = '已提交服务器后台队列，关闭页面后也会继续处理。';
        }
        await this.loadJobs();
        await this.loadLibrary();
      } catch (error) { this.jobsError = '提交分句失败：' + error.message; }
    },

    async jobAction(job, action) {
      if (this.jobsBusy) return;
      this.jobsBusy = true;
      try {
        const response = await fetch(`/api/jobs/${job.id}/${action}`, { method: 'POST' });
        if (!response.ok) throw new Error(await response.text());
        this.jobsNotice = action === 'cancel' ? '等待任务已取消，音频和分句未删除。' : '已重新加入队列。';
        await this.loadJobs();
      } catch (error) { this.jobsError = error.message; }
      finally { this.jobsBusy = false; }
    },

    toggleJobSelection(id) {
      this.jobsSelected=this.jobsSelected.includes(id)?this.jobsSelected.filter(x=>x!==id):[...this.jobsSelected,id];
    },
    selectJobsPage() {
      this.jobsSelected=[...new Set([...this.jobsSelected,...this.jobsReport.jobs.map(j=>j.id)])];
    },
    async selectAllJobs() {
      if(this.jobsSelecting)return;
      this.jobsSelecting=true;
      try {
        const r=await fetch('/api/jobs/selection?status='+this.jobsFilter);const d=await r.json();
        if(!r.ok)throw new Error(d.detail||'选择失败');
        this.jobsSelected=d.ids;
      }catch(e){this.jobsError=e.message;}finally{this.jobsSelecting=false;}
    },
    async bulkJobAction(action) {
      if(this.jobsBusy||!this.jobsSelected.length)return;
      const ids=[...this.jobsSelected];
      if(!confirm(`对选中 ${ids.length} 项执行批量${{cancel:'取消',delete:'删除',retry:'重试'}[action]}？处理中/远端状态未知的任务会跳过，不删除音频或分句。`))return;
      this.jobsBusy=true;this.jobsError='';this.jobsBulkResults=[];
      try {
        // Limit each HTTP batch; a disconnected worker can require a timeout
        // per task, so never send thousands in one browser request.
        let succeeded=0,skipped=0;
        for(let offset=0;offset<ids.length;offset+=25){
          const r=await fetch('/api/jobs/bulk',{method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({action,ids:ids.slice(offset,offset+25)})});const d=await r.json();
          if(!r.ok)throw new Error(d.detail||'批量操作失败；已完成的操作不会回滚，请查看结果');
          this.jobsBulkResults=[...this.jobsBulkResults,...d.results];succeeded+=d.succeeded;skipped+=d.skipped;
          const success=new Set(d.results.filter(x=>x.success).map(x=>x.id));this.jobsSelected=this.jobsSelected.filter(x=>!success.has(x));
          this.jobsNotice=`已核对 ${Math.min(offset+25,ids.length)}/${ids.length} 项；成功 ${succeeded} 项；跳过/未确认 ${skipped} 项。`;
        }
        await this.loadJobs();
      }catch(e){this.jobsError=e.message;}finally{this.jobsBusy=false;}
    },

    async clearJobHistory() {
      if (this.jobsBusy || !confirm('仅清除已结束的任务记录，不删除分句、音频或等待任务，确定？')) return;
      this.jobsBusy = true;
      try {
        const response = await fetch('/api/jobs/history', { method: 'DELETE' });
        if (!response.ok) throw new Error(await response.text());
        this.jobsPage = 1;
        await this.loadJobs();
      } catch (error) { this.jobsError = error.message; }
      finally { this.jobsBusy = false; }
    },

    async deleteJob(job) {
      if (this.jobsBusy || job.status === 'processing') return;
      const description = job.status === 'queued' ? '删除后该任务不再执行。' : '仅删除任务记录。';
      if (!confirm(`从任务报表删除「${job.name}」？${description}音频、分句和文件库条目不受影响。`)) return;
      this.jobsBusy = true;
      this.jobsError = '';
      try {
        const response = await fetch(`/api/jobs/${job.id}`, { method: 'DELETE' });
        if (!response.ok) throw new Error(await response.text());
        this.jobsNotice = '任务已删除，音频和已有分句未删除。';
        await this.loadJobs();
      } catch (error) { this.jobsError = error.message; }
      finally { this.jobsBusy = false; }
    },
  };
}