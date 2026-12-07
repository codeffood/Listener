// Library folders are metadata only. Moving files never changes audio/cache paths.
function libraryUI() {
  return {
    libraryFolders: [],
    libraryFolder: '',
    librarySort: 'none',
    librarySearch: '',
    libraryPage: 1,
    libraryPageSize: 25,
    expandedFolders: [],
    selectedFiles: [],
    listScrollPositions: {},
    listPages: {},
    libraryBusy: false,
    libraryError: '',
    dropTarget: null,
    showMoveModal: false,
    moveTargetFolder: '',

    loadViewState() {
      try {
        const saved = JSON.parse(localStorage.getItem('listener.library-view.v1') || '{}');
        for (const key of ['librarySort', 'archiveSort', 'wdSort']) {
          if (['none', 'asc', 'desc'].includes(saved[key])) this[key] = saved[key];
        }
        if (['all', 'transcribed', 'untranscribed'].includes(saved.libraryFilter)) this.libraryFilter = saved.libraryFilter;
        if (typeof saved.libraryFolder === 'string') this.libraryFolder = saved.libraryFolder === '*' ? '' : saved.libraryFolder;
        if (typeof saved.librarySearch === 'string') this.librarySearch = saved.librarySearch.slice(0, 200);
        if ([25, 50, 100].includes(saved.libraryPageSize)) this.libraryPageSize = saved.libraryPageSize;
        if (Array.isArray(saved.expandedFolders)) this.expandedFolders = saved.expandedFolders.filter(f => typeof f === 'string');
        if (saved.listScrollPositions && typeof saved.listScrollPositions === 'object') this.listScrollPositions = saved.listScrollPositions;
        if (saved.listPages && typeof saved.listPages === 'object') this.listPages = saved.listPages;
        if (typeof saved.showArchiveSection === 'boolean') this.showArchiveSection = saved.showArchiveSection;
        if (Number.isInteger(saved.wdSelectedNas) && saved.wdSelectedNas >= 0) this.wdSelectedNas = saved.wdSelectedNas;
        for (const key of ['wdPath', 'archivePath']) {
          if (typeof saved[key] === 'string') this[key] = saved[key];
        }
        for (const key of ['wdPathStack', 'archivePathStack']) {
          if (Array.isArray(saved[key])) this[key] = saved[key].filter(p => typeof p === 'string');
        }
        this.libraryPage = Math.max(1, Number(this.listPages[this.libraryContext]) || 1);
      } catch { /* Storage can be unavailable in private/restricted browsers. */ }
      if (this.$watch) this.$watch('tab', value => this.restoreListScroll(value));
      if (typeof window !== 'undefined') window.addEventListener('pagehide', () => this.captureListScroll());
    },

    saveViewState() {
      const state = {};
      for (const key of ['librarySort', 'archiveSort', 'wdSort', 'libraryFilter', 'libraryFolder',
        'librarySearch', 'libraryPageSize', 'expandedFolders', 'listScrollPositions', 'listPages', 'showArchiveSection',
        'wdPath', 'archivePath', 'wdPathStack', 'archivePathStack']) {
        state[key] = this[key];
      }
      state.wdSelectedNas = this.wdSelectedNas === '' ? '' : Number(this.wdSelectedNas);
      try { localStorage.setItem('listener.library-view.v1', JSON.stringify(state)); } catch { /* Keep session state. */ }
    },

    switchTab(tab) {
      this.captureListScroll();
      this.tab = tab;
      this.restoreListScroll(tab);
    },

    get libraryContext() {
      return JSON.stringify([this.libraryFolder, this.libraryFilter, this.librarySearch, this.librarySort, this.libraryPageSize]);
    },

    listScrollKey(kind) {
      if (kind === 'library') return 'library:' + this.libraryContext + ':' + this.libraryPage;
      if (kind === 'archive') return 'archive:' + this.archivePath;
      return 'webdav:' + this.wdSelectedNas + ':' + this.wdPath;
    },

    rememberListScroll(kind, event) {
      if (this.tab !== (kind === 'webdav' ? 'webdav' : 'files')) return;
      const top = event.target.scrollTop;
      if (!Number.isFinite(top)) return;
      this.listScrollPositions = { ...this.listScrollPositions, [this.listScrollKey(kind)]: top };
      // Bound saved navigation history for very large NAS directory trees.
      const keys = Object.keys(this.listScrollPositions);
      for (const key of keys.slice(0, Math.max(0, keys.length - 300))) delete this.listScrollPositions[key];
      this.saveViewState();
    },

    captureListScroll(tab = this.tab) {
      const kinds = tab === 'files' ? ['library', 'archive'] : tab === 'webdav' ? ['webdav'] : [];
      for (const kind of kinds) {
        const element = document.getElementById(kind + '-scroll');
        if (element && Number.isFinite(element.scrollTop)) {
          this.listScrollPositions = { ...this.listScrollPositions, [this.listScrollKey(kind)]: element.scrollTop };
        }
      }
      this.saveViewState();
    },

    restoreListScroll(tab = this.tab) {
      this.$nextTick(() => {
        const kinds = tab === 'files' ? ['library', 'archive'] : tab === 'webdav' ? ['webdav'] : [];
        for (const kind of kinds) {
          const element = document.getElementById(kind + '-scroll');
          if (element) element.scrollTop = Math.max(0, Number(this.listScrollPositions[this.listScrollKey(kind)]) || 0);
        }
      });
    },

    setLibrarySort(value) {
      this.captureListScroll();
      this.librarySort = value;
      this.resetLibraryPage();
    },

    resetLibraryPage() {
      this.libraryPage = 1;
      this.selectedFiles = [];
      this.listPages = { ...this.listPages, [this.libraryContext]: 1 };
      const keys = Object.keys(this.listPages);
      for (const key of keys.slice(0, Math.max(0, keys.length - 100))) delete this.listPages[key];
      this.saveViewState();
      this.restoreListScroll();
    },

    setLibraryPage(value) {
      this.captureListScroll('files');
      this.libraryPage = Math.max(1, Math.min(this.libraryPageCount, value));
      this.listPages = { ...this.listPages, [this.libraryContext]: this.libraryPage };
      this.saveViewState();
      this.restoreListScroll();
    },

    async loadLibraryFolders() {
      const response = await fetch('/api/library/folders');
      if (!response.ok) { this.libraryError = '无法读取文件夹'; return; }
      this.libraryFolders = await response.json();
      if (this.libraryFolder && !this.libraryFolders.includes(this.libraryFolder)) this.libraryFolder = '';
      this.saveViewState();
    },

    selectLibraryFolder(path) {
      this.captureListScroll('files');
      this.libraryFolder = path === '*' ? '' : path;
      this.selectedFiles = [];
      const parts = path.split('/');
      this.expandedFolders = [...new Set([...this.expandedFolders, ...parts.map((_, i) => parts.slice(0, i).join('/')).filter(Boolean)])];
      this.libraryPage = Math.max(1, Math.min(this.libraryPageCount, Number(this.listPages[this.libraryContext]) || 1));
      this.saveViewState();
      this.restoreListScroll();
    },

    toggleFolder(path) {
      this.expandedFolders = this.expandedFolders.includes(path)
        ? this.expandedFolders.filter(f => f !== path) : [...this.expandedFolders, path];
      this.saveViewState();
    },

    get folderTreeRows() {
      return [...this.libraryFolders].sort((a, b) => a.localeCompare(b, 'zh-CN', { numeric: true })).filter(path => {
        const parts = path.split('/');
        return parts.slice(1).every((_, i) => this.expandedFolders.includes(parts.slice(0, i + 1).join('/')));
      }).map(path => ({ path, name: path.split('/').pop(), depth: path.split('/').length - 1,
        children: this.libraryFolders.some(f => f.startsWith(path + '/')),
        count: this.libraryItems.filter(f => (f.library_folder || '') === path || (f.library_folder || '').startsWith(path + '/')).length }));
    },

    fileKey(item) {
      return JSON.stringify(item.type === 'nas' ? ['nas', Number(item.nas_idx), item.path] : ['local', item.name]);
    },

    sortLibraryItems(items) {
      if (this.librarySort === 'none') return items;
      const direction = this.librarySort === 'desc' ? -1 : 1;
      return [...items].sort((a, b) => direction * a.name.localeCompare(b.name, 'zh-CN', { numeric: true, sensitivity: 'base' }));
    },

    get visibleLibraryItems() {
      return this.filteredLibraryItems.filter(item => (item.library_folder || '') === this.libraryFolder);
    },

    get unfiledLibraryCount() {
      return this.libraryItems.filter(item => !item.library_folder).length;
    },

    get libraryPageCount() {
      return Math.max(1, Math.ceil(this.visibleLibraryItems.length / this.libraryPageSize));
    },

    get pagedLibraryItems() {
      const page = Math.min(this.libraryPage, this.libraryPageCount);
      return this.visibleLibraryItems.slice((page - 1) * this.libraryPageSize, page * this.libraryPageSize);
    },

    get selectedLibraryItems() {
      return this.libraryItems.filter(item => this.selectedFiles.includes(this.fileKey(item)));
    },

    toggleFileSelection(item) {
      const key = this.fileKey(item);
      this.selectedFiles = this.selectedFiles.includes(key) ? this.selectedFiles.filter(k => k !== key) : [...this.selectedFiles, key];
    },

    selectVisibleFiles() {
      const keys = this.pagedLibraryItems.map(item => this.fileKey(item));
      this.selectedFiles = keys.every(key => this.selectedFiles.includes(key))
        ? this.selectedFiles.filter(key => !keys.includes(key)) : [...new Set([...this.selectedFiles, ...keys])];
    },

    get allFolderFilesSelected() {
      const items = this.visibleLibraryItems;
      const selected = new Set(this.selectedFiles);
      return items.length > 0 && items.every(item => selected.has(this.fileKey(item)));
    },

    selectAllFolderFiles() {
      if (this.libraryBusy) return;
      // All matching files in this direct folder, not just its current page.
      // Replace the selection so hidden files from other scopes cannot move.
      this.selectedFiles = [...new Set(this.visibleLibraryItems.map(item => this.fileKey(item)))];
    },

    clearFileSelection() {
      if (this.libraryBusy) return;
      this.selectedFiles = [];
    },

    async libraryRequest(url, method, body) {
      this.libraryError = '';
      const response = await fetch(url, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      if (!response.ok) throw new Error(await response.text());
      return response.json();
    },

    async createLibraryFolder() {
      const parent = this.libraryFolder;
      const path = prompt('新建文件夹路径，支持多层，例如 BBC/2026：', parent ? parent + '/' : '');
      if (!path?.trim() || this.libraryBusy) return;
      this.libraryBusy = true;
      try {
        const result = await this.libraryRequest('/api/library/folders', 'POST', { path });
        await this.loadLibraryFolders();
        this.selectLibraryFolder(result.path);
      } catch (error) { this.libraryError = error.message; }
      finally { this.libraryBusy = false; }
    },

    async renameLibraryFolder(path, destination = null) {
      if (destination === null) destination = prompt('修改文件夹完整路径（子文件夹会一起更新）：', path);
      if (!destination || destination === path || this.libraryBusy) return;
      this.libraryBusy = true;
      try {
        await this.libraryRequest('/api/library/folders', 'PATCH', { path, destination });
        this.expandedFolders = this.expandedFolders.map(f => f === path || f.startsWith(path + '/') ? destination + f.slice(path.length) : f);
        await Promise.all([this.loadLibrary(), this.loadLibraryFolders()]);
        this.selectLibraryFolder(destination);
      } catch (error) { this.libraryError = error.message; }
      finally { this.libraryBusy = false; }
    },

    async deleteLibraryFolder(path) {
      if (!confirm(`删除分类「${path}」及子分类？所有文件会回到「全部文件」，音频和分句不会删除。`) || this.libraryBusy) return;
      this.libraryBusy = true;
      try {
        const result = await this.libraryRequest('/api/library/folders', 'DELETE', { path });
        await Promise.all([this.loadLibrary(), this.loadLibraryFolders()]);
        this.selectLibraryFolder(result.files_returned_to);
      } catch (error) { this.libraryError = error.message; }
      finally { this.libraryBusy = false; }
    },

    openMoveFiles(item = null) {
      if (item) this.selectedFiles = [this.fileKey(item)];
      if (!this.selectedLibraryItems.length) return;
      this.moveTargetFolder = this.libraryFolder;
      this.showMoveModal = true;
    },

    async moveLibraryFiles(folder, items = this.selectedLibraryItems) {
      if (!items.length || this.libraryBusy) return;
      this.libraryBusy = true;
      try {
        // Cap request size without limiting a user's total library.
        for (let i = 0; i < items.length; i += 500) {
          await this.libraryRequest('/api/library/move', 'POST', { folder,
            entries: items.slice(i, i + 500).map(f => ({ type: f.type, name: f.name, path: f.path || '', nas_idx: f.nas_idx ?? -1 })) });
        }
        this.selectedFiles = [];
        this.showMoveModal = false;
        await this.loadLibrary();
        this.saveViewState();
      } catch (error) { this.libraryError = error.message; }
      finally { this.libraryBusy = false; this.dropTarget = null; }
    },

    dragLibraryFile(event, item) {
      const items = this.selectedFiles.includes(this.fileKey(item)) ? this.selectedLibraryItems : [item];
      event.dataTransfer.setData('application/x-listener-library', JSON.stringify({ keys: items.map(f => this.fileKey(f)) }));
      event.dataTransfer.effectAllowed = 'move';
    },

    dragLibraryFolder(event, path) {
      event.dataTransfer.setData('application/x-listener-library', JSON.stringify({ folder: path }));
      event.dataTransfer.effectAllowed = 'move';
    },

    async dropLibraryItems(event, target) {
      this.dropTarget = null;
      if (this.libraryBusy) return;
      if (target === '*') target = '';
      try {
        const content = event.dataTransfer.getData('application/x-listener-library');
        if (!content) return; // Ignore desktop files and unrelated browser drags.
        const payload = JSON.parse(content);
        if (typeof payload.folder === 'string') {
          const destination = target ? target + '/' + payload.folder.split('/').pop() : payload.folder.split('/').pop();
          await this.renameLibraryFolder(payload.folder, destination);
        } else if (Array.isArray(payload.keys)) {
          await this.moveLibraryFiles(target, this.libraryItems.filter(f => payload.keys.includes(this.fileKey(f))));
        }
      } catch (error) { this.libraryError = error.message; }
    },
  };
}