(() => {
  'use strict';

  const state = {
    selectedFiles: [], // { file: File, relativePath: string }
    ignoredCount: 0,
    config: {
      max_files_per_batch: 10,
      max_file_size_mb: 50,
      default_target_kb: 65,
      ttl_minutes: 15,
    },
    jobId: null,
    isRunning: false,
    finalizing: false,
    cancelled: false,
    eventSource: null,
    activeXhrs: new Set(),
    zipBlobUrl: null,
    zipFilename: 'compressed-pdfs.zip',
    filesById: new Map(),
    fileOrder: [],
  };

  // DOM elements
  const el = {
    themeToggle: document.getElementById('themeToggle'),
    themeIcon: document.getElementById('themeIcon'),
    themeLabel: document.getElementById('themeLabel'),
    dropZone: document.getElementById('dropZone'),
    folderInput: document.getElementById('folderInput'),
    filesInput: document.getElementById('filesInput'),
    selectFolderBtn: document.getElementById('selectFolderBtn'),
    selectFilesBtn: document.getElementById('selectFilesBtn'),
    clearSelectionBtn: document.getElementById('clearSelectionBtn'),
    selectionSummary: document.getElementById('selectionSummary'),
    selectedCount: document.getElementById('selectedCount'),
    selectedSize: document.getElementById('selectedSize'),
    ignoredNotice: document.getElementById('ignoredNotice'),
    limitWarning: document.getElementById('limitWarning'),
    startBtn: document.getElementById('startBtn'),
    cancelBtn: document.getElementById('cancelBtn'),
    statusMessage: document.getElementById('statusMessage'),
    progressSection: document.getElementById('progressSection'),
    progressHeading: document.getElementById('progressHeading'),
    progressCounter: document.getElementById('progressCounter'),
    progressBar: document.getElementById('progressBar'),
    summaryBanner: document.getElementById('summaryBanner'),
    summaryOriginal: document.getElementById('summaryOriginal'),
    summaryCompressed: document.getElementById('summaryCompressed'),
    summarySaved: document.getElementById('summarySaved'),
    downloadZipBtn: document.getElementById('downloadZipBtn'),
    fileListSection: document.getElementById('fileListSection'),
    fileTableBody: document.getElementById('fileTableBody'),
    ttlMinutes: document.getElementById('ttlMinutes'),
    limitsFooter: document.getElementById('limitsFooter'),
  };

  function formatBytes(bytes) {
    if (bytes === null || bytes === undefined) return '-';
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  function escapeHtml(str) {
    return str
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function formatDisplayName(fullPath) {
    const idx = fullPath.lastIndexOf('/');
    if (idx <= 0) {
      return `<span class="font-medium text-slate-800 dark:text-slate-200">${escapeHtml(fullPath)}</span>`;
    }
    const dir = fullPath.slice(0, idx);
    const file = fullPath.slice(idx + 1);
    return `<span class="block text-xs text-slate-400 dark:text-slate-500">${escapeHtml(dir)}/</span><span class="font-medium text-slate-800 dark:text-slate-200">${escapeHtml(file)}</span>`;
  }

  // Theme toggle
  function syncThemeUI() {
    const isDark = document.documentElement.classList.contains('dark');
    el.themeIcon.textContent = isDark ? '☀️' : '🌙';
    el.themeLabel.textContent = isDark ? 'Light' : 'Dark';
  }

  el.themeToggle.addEventListener('click', () => {
    document.documentElement.classList.toggle('dark');
    const isDark = document.documentElement.classList.contains('dark');
    localStorage.setItem('theme', isDark ? 'dark' : 'light');
    syncThemeUI();
  });
  syncThemeUI();

  // Load server config
  fetch('/api/config')
    .then((r) => (r.ok ? r.json() : null))
    .then((cfg) => {
      if (!cfg) return;
      state.config = cfg;
      el.ttlMinutes.textContent = cfg.ttl_minutes || 15;
      el.limitsFooter.textContent = `Limits: max ${cfg.max_files_per_batch} files per batch, max ${cfg.max_file_size_mb} MB per file.`;
    })
    .catch(() => {});

  // File selection helpers
  function setSelectedFiles(entries, ignoredCount = 0) {
    // Deduplicate by relativePath
    const seen = new Set();
    const pdfs = [];
    let nonPdf = ignoredCount;

    for (const item of entries) {
      if (!item.file.name.toLowerCase().endsWith('.pdf')) {
        nonPdf += 1;
        continue;
      }
      const rel = item.relativePath || item.file.name;
      if (seen.has(rel)) continue;
      seen.add(rel);
      pdfs.push({ file: item.file, relativePath: rel });
    }

    state.selectedFiles = pdfs;
    state.ignoredCount = nonPdf;

    // Derive ZIP filename from the original root folder name if all files share one
    const rootFolders = new Set(
      pdfs
        .map((p) => {
          const idx = p.relativePath.indexOf('/');
          return idx > 0 ? p.relativePath.slice(0, idx) : '';
        })
        .filter(Boolean)
    );
    if (rootFolders.size === 1 && pdfs.every((p) => p.relativePath.includes('/'))) {
      const folderName = Array.from(rootFolders)[0];
      state.zipFilename = `${folderName}.zip`;
    } else {
      state.zipFilename = 'compressed-pdfs.zip';
    }

    renderSelectionSummary();
    renderPreStartTable();
  }

  function renderSelectionSummary() {
    const count = state.selectedFiles.length;
    if (count === 0) {
      el.selectionSummary.classList.add('hidden');
      el.clearSelectionBtn.classList.add('hidden');
      el.startBtn.disabled = true;
      return;
    }

    const totalSize = state.selectedFiles.reduce((acc, item) => acc + item.file.size, 0);
    el.selectedCount.textContent = String(count);
    el.selectedSize.textContent = formatBytes(totalSize);
    el.selectionSummary.classList.remove('hidden');
    el.clearSelectionBtn.classList.remove('hidden');

    if (state.ignoredCount > 0) {
      el.ignoredNotice.textContent = `(${state.ignoredCount} non-PDF file(s) ignored)`;
      el.ignoredNotice.classList.remove('hidden');
    } else {
      el.ignoredNotice.classList.add('hidden');
    }

    const maxFiles = state.config.max_files_per_batch;
    const maxBytes = state.config.max_file_size_mb * 1024 * 1024;
    const oversized = state.selectedFiles.filter((i) => i.file.size > maxBytes);

    let warning = '';
    if (count > maxFiles) {
      warning = `Exceeds max ${maxFiles} files per batch.`;
    } else if (oversized.length > 0) {
      warning = `${oversized.length} file(s) exceed ${state.config.max_file_size_mb} MB limit.`;
    }

    if (warning) {
      el.limitWarning.textContent = warning;
      el.limitWarning.classList.remove('hidden');
      el.startBtn.disabled = true;
    } else {
      el.limitWarning.classList.add('hidden');
      el.startBtn.disabled = state.isRunning;
    }
  }

  function renderPreStartTable() {
    if (state.selectedFiles.length === 0) {
      el.fileListSection.classList.add('hidden');
      el.fileTableBody.innerHTML = '';
      return;
    }

    el.fileListSection.classList.remove('hidden');
    el.fileTableBody.innerHTML = state.selectedFiles
      .map(
        (item, idx) => `
        <tr id="row-pre-${idx}">
          <td class="py-2.5 px-4 break-all">${formatDisplayName(item.relativePath)}</td>
          <td class="py-2.5 px-4 text-right text-slate-600 dark:text-slate-400 whitespace-nowrap">${formatBytes(item.file.size)}</td>
          <td class="py-2.5 px-4 text-right text-slate-500 whitespace-nowrap">-</td>
          <td class="py-2.5 px-4 text-right text-slate-500 whitespace-nowrap">-</td>
          <td class="py-2.5 px-4 whitespace-nowrap">${statusBadge('Waiting')}</td>
        </tr>`
      )
      .join('');
  }

  function statusBadge(status, error = null) {
    const styles = {
      Waiting: 'bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300',
      Compressing: 'bg-indigo-100 text-indigo-700 dark:bg-indigo-950 dark:text-indigo-300 animate-pulse',
      Done: 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-300',
      'Target not reached': 'bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300',
      Failed: 'bg-rose-100 text-rose-700 dark:bg-rose-950 dark:text-rose-300',
      Cancelled: 'bg-slate-200 text-slate-600 dark:bg-slate-800 dark:text-slate-400',
    };
    const cls = styles[status] || styles.Waiting;
    const titleAttr = error ? ` title="${escapeHtml(error)}"` : '';
    return `<span${titleAttr} class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium ${cls}">${escapeHtml(status)}</span>`;
  }

  // Folder & file inputs
  el.selectFolderBtn.addEventListener('click', () => el.folderInput.click());
  el.selectFilesBtn.addEventListener('click', () => el.filesInput.click());
  el.clearSelectionBtn.addEventListener('click', () => {
    if (state.isRunning) return;
    el.folderInput.value = '';
    el.filesInput.value = '';
    state.selectedFiles = [];
    state.ignoredCount = 0;
    el.progressSection.classList.add('hidden');
    el.summaryBanner.classList.add('hidden');
    el.statusMessage.textContent = '';
    renderSelectionSummary();
    renderPreStartTable();
  });

  el.folderInput.addEventListener('change', (e) => {
    const files = Array.from(e.target.files || []);
    const entries = files.map((file) => ({
      file,
      relativePath: file.webkitRelativePath || file.name,
    }));
    setSelectedFiles(entries);
  });

  el.filesInput.addEventListener('change', (e) => {
    const files = Array.from(e.target.files || []);
    const entries = files.map((file) => ({ file, relativePath: file.name }));
    setSelectedFiles(entries);
  });

  // Drag & drop (supports folders via webkitGetAsEntry)
  async function traverseEntry(entry, prefix = '') {
    if (entry.isFile) {
      return new Promise((resolve) => {
        entry.file(
          (file) => resolve([{ file, relativePath: prefix ? `${prefix}/${file.name}` : file.name }]),
          () => resolve([])
        );
      });
    }
    if (entry.isDirectory) {
      const reader = entry.createReader();
      const allEntries = [];
      const readBatch = () =>
        new Promise((resolve) => {
          reader.readEntries(
            async (batch) => {
              if (!batch.length) {
                resolve();
                return;
              }
              for (const child of batch) {
                const subPrefix = prefix ? `${prefix}/${entry.name}` : entry.name;
                const nested = await traverseEntry(child, subPrefix);
                allEntries.push(...nested);
              }
              await readBatch();
              resolve();
            },
            () => resolve()
          );
        });
      await readBatch();
      return allEntries;
    }
    return [];
  }

  el.dropZone.addEventListener('dragover', (e) => {
    e.preventDefault();
    el.dropZone.classList.add('border-indigo-500', 'bg-indigo-50/40', 'dark:bg-indigo-950/20');
  });

  el.dropZone.addEventListener('dragleave', () => {
    el.dropZone.classList.remove('border-indigo-500', 'bg-indigo-50/40', 'dark:bg-indigo-950/20');
  });

  el.dropZone.addEventListener('drop', async (e) => {
    e.preventDefault();
    el.dropZone.classList.remove('border-indigo-500', 'bg-indigo-50/40', 'dark:bg-indigo-950/20');
    if (state.isRunning) return;

    const items = Array.from(e.dataTransfer.items || []);
    const entries = [];
    let usedWebkitEntries = false;

    for (const item of items) {
      const webkitEntry = item.webkitGetAsEntry && item.webkitGetAsEntry();
      if (webkitEntry) {
        usedWebkitEntries = true;
        const traversed = await traverseEntry(webkitEntry);
        entries.push(...traversed);
      }
    }

    if (!usedWebkitEntries) {
      const files = Array.from(e.dataTransfer.files || []);
      for (const file of files) {
        entries.push({ file, relativePath: file.name });
      }
    }

    setSelectedFiles(entries);
  });

  // Upload in small batches via XHR with progress
  function uploadBatchXHR(jobId, batch, onBatchProgress) {
    return new Promise((resolve, reject) => {
      const formData = new FormData();
      for (const item of batch) {
        formData.append('files', item.file, item.file.name);
        formData.append('relative_paths', item.relativePath);
      }

      const xhr = new XMLHttpRequest();
      state.activeXhrs.add(xhr);
      xhr.open('POST', `/api/jobs/${jobId}/upload`);

      xhr.upload.onprogress = (evt) => {
        if (evt.lengthComputable) {
          onBatchProgress(evt.loaded);
        }
      };

      xhr.onload = () => {
        state.activeXhrs.delete(xhr);
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve(JSON.parse(xhr.responseText));
        } else {
          let detail = `Upload failed (${xhr.status})`;
          try {
            detail = JSON.parse(xhr.responseText).detail || detail;
          } catch (_) {}
          reject(new Error(detail));
        }
      };

      xhr.onerror = () => {
        state.activeXhrs.delete(xhr);
        reject(new Error('Network error during upload.'));
      };

      xhr.onabort = () => {
        state.activeXhrs.delete(xhr);
        reject(new Error('Upload cancelled.'));
      };

      xhr.send(formData);
    });
  }

  function renderJobTable() {
    el.fileListSection.classList.remove('hidden');
    const rows = state.fileOrder.map((id) => state.filesById.get(id)).filter(Boolean);
    el.fileTableBody.innerHTML = rows
      .map((f) => {
        const newSize = f.compressed_size !== null ? formatBytes(f.compressed_size) : '-';
        const saved = f.compressed_size !== null ? `${f.saved_pct.toFixed(1)}%` : '-';
        return `
          <tr id="row-${f.file_id}">
            <td class="py-2.5 px-4 break-all">${formatDisplayName(f.name)}</td>
            <td class="py-2.5 px-4 text-right text-slate-600 dark:text-slate-400 whitespace-nowrap">${formatBytes(f.original_size)}</td>
            <td class="py-2.5 px-4 text-right font-medium whitespace-nowrap">${newSize}</td>
            <td class="py-2.5 px-4 text-right text-emerald-600 dark:text-emerald-400 whitespace-nowrap">${saved}</td>
            <td class="py-2.5 px-4 whitespace-nowrap">${statusBadge(f.status, f.error)}</td>
          </tr>`;
      })
      .join('');
  }

  function updateRow(fileObj) {
    state.filesById.set(fileObj.file_id, fileObj);
    const tr = document.getElementById(`row-${fileObj.file_id}`);
    if (!tr) {
      if (!state.fileOrder.includes(fileObj.file_id)) {
        state.fileOrder.push(fileObj.file_id);
      }
      renderJobTable();
      return;
    }
    const newSize = fileObj.compressed_size !== null ? formatBytes(fileObj.compressed_size) : '-';
    const saved = fileObj.compressed_size !== null ? `${fileObj.saved_pct.toFixed(1)}%` : '-';
    tr.children[2].textContent = newSize;
    tr.children[3].textContent = saved;
    tr.children[4].innerHTML = statusBadge(fileObj.status, fileObj.error);
  }

  function updateOverallProgress() {
    const all = Array.from(state.filesById.values());
    const total = all.length;
    const completed = all.filter((f) =>
      ['Done', 'Target not reached', 'Failed', 'Cancelled'].includes(f.status)
    ).length;
    const pct = total > 0 ? Math.round((completed / total) * 100) : 0;
    el.progressBar.style.width = `${pct}%`;
    el.progressCounter.textContent = `${completed} of ${total} completed`;
  }

  function triggerBlobDownload(blobUrl) {
    const a = document.createElement('a');
    a.href = blobUrl;
    a.download = state.zipFilename || 'compressed-pdfs.zip';
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  async function finalizeAndDownload(snapshot) {
    if (state.finalizing) return;
    state.finalizing = true;
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }

    const totalOrig = snapshot.total_original || 0;
    const totalComp = snapshot.total_compressed || 0;
    const saved = Math.max(0, totalOrig - totalComp);
    const pct = totalOrig > 0 ? ((saved / totalOrig) * 100).toFixed(1) : '0.0';

    el.summaryOriginal.textContent = formatBytes(totalOrig);
    el.summaryCompressed.textContent = formatBytes(totalComp);
    el.summarySaved.textContent = `${formatBytes(saved)} (${pct}%)`;
    el.progressHeading.textContent = 'Compression complete!';
    el.progressBar.style.width = '100%';
    el.progressCounter.textContent = `${snapshot.completed} of ${snapshot.total} completed`;

    // Fetch ZIP into memory once so server can delete temp files immediately,
    // while keeping manual "Download ZIP" working.
    try {
      const resp = await fetch(`/api/jobs/${state.jobId}/download?inline=true`);
      if (!resp.ok) throw new Error('Failed to fetch ZIP archive.');
      const blob = await resp.blob();
      fetch(`/api/jobs/${state.jobId}/cleanup`, { method: 'POST' }).catch(() => {});
      if (state.zipBlobUrl) URL.revokeObjectURL(state.zipBlobUrl);
      state.zipBlobUrl = URL.createObjectURL(blob);
      el.summaryBanner.classList.remove('hidden');
      triggerBlobDownload(state.zipBlobUrl);
    } catch (err) {
      el.statusMessage.textContent = err.message;
    }

    finishRunState();
  }

  function finishRunState() {
    state.isRunning = false;
    el.startBtn.disabled = state.selectedFiles.length === 0;
    el.cancelBtn.classList.add('hidden');
    el.selectFolderBtn.disabled = false;
    el.selectFilesBtn.disabled = false;
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
  }

  el.downloadZipBtn.addEventListener('click', () => {
    if (state.zipBlobUrl) {
      triggerBlobDownload(state.zipBlobUrl);
    }
  });

  el.cancelBtn.addEventListener('click', async () => {
    state.cancelled = true;
    el.progressHeading.textContent = 'Cancelling...';
    for (const xhr of state.activeXhrs) {
      xhr.abort();
    }
    if (state.jobId) {
      fetch(`/api/jobs/${state.jobId}/cancel`, { method: 'POST' }).catch(() => {});
    }
    finishRunState();
    el.statusMessage.textContent = 'Compression cancelled.';
  });

  el.startBtn.addEventListener('click', async () => {
    if (state.isRunning || state.selectedFiles.length === 0) return;

    state.isRunning = true;
    state.finalizing = false;
    state.cancelled = false;
    state.filesById.clear();
    state.fileOrder = [];
    if (state.zipBlobUrl) {
      URL.revokeObjectURL(state.zipBlobUrl);
      state.zipBlobUrl = null;
    }

    el.startBtn.disabled = true;
    el.selectFolderBtn.disabled = true;
    el.selectFilesBtn.disabled = true;
    el.cancelBtn.classList.remove('hidden');
    el.summaryBanner.classList.add('hidden');
    el.progressSection.classList.remove('hidden');
    el.statusMessage.textContent = '';
    el.progressHeading.textContent = 'Uploading PDFs...';
    el.progressBar.style.width = '0%';
    el.progressCounter.textContent = `0 of ${state.selectedFiles.length} uploaded`;

    try {
      const jobRes = await fetch('/api/jobs', { method: 'POST' });
      if (!jobRes.ok) throw new Error('Could not initialize compression job.');
      const jobData = await jobRes.json();
      state.jobId = jobData.job_id;

      // Upload in small batches of 5 files
      const BATCH_SIZE = 5;
      const totalBytes = state.selectedFiles.reduce((s, i) => s + i.file.size, 0) || 1;
      let uploadedBytesCompleted = 0;

      for (let i = 0; i < state.selectedFiles.length; i += BATCH_SIZE) {
        if (state.cancelled) return;
        const batch = state.selectedFiles.slice(i, i + BATCH_SIZE);
        const batchBytes = batch.reduce((s, item) => s + item.file.size, 0);

        const res = await uploadBatchXHR(state.jobId, batch, (loadedInBatch) => {
          const overallPct = Math.min(
            100,
            Math.round(((uploadedBytesCompleted + loadedInBatch) / totalBytes) * 100)
          );
          el.progressBar.style.width = `${overallPct}%`;
        });

        uploadedBytesCompleted += batchBytes;
        for (const f of res.files) {
          state.filesById.set(f.file_id, f);
          state.fileOrder.push(f.file_id);
        }
        el.progressCounter.textContent = `${Math.min(i + batch.length, state.selectedFiles.length)} of ${state.selectedFiles.length} uploaded`;
      }

      if (state.cancelled) return;
      renderJobTable();

      // Subscribe to SSE before starting compression
      const es = new EventSource(`/api/jobs/${state.jobId}/events`);
      state.eventSource = es;

      es.addEventListener('snapshot', (evt) => {
        const snap = JSON.parse(evt.data);
        for (const f of snap.files) {
          updateRow(f);
        }
        updateOverallProgress();
      });

      es.addEventListener('file_update', (evt) => {
        const fileObj = JSON.parse(evt.data);
        updateRow(fileObj);
        updateOverallProgress();
      });

      es.addEventListener('job_complete', (evt) => {
        const snap = JSON.parse(evt.data);
        for (const f of snap.files) {
          updateRow(f);
        }
        finalizeAndDownload(snap);
      });

      es.addEventListener('job_cancelled', () => {
        el.progressHeading.textContent = 'Cancelled';
        finishRunState();
      });

      es.onerror = () => {
        if (!state.isRunning || state.cancelled || state.finalizing) return;
        // Fallback status check if SSE drops
        fetch(`/api/jobs/${state.jobId}/status`)
          .then((r) => (r.ok ? r.json() : null))
          .then((snap) => {
            if (snap && snap.status === 'completed') {
              finalizeAndDownload(snap);
            }
          })
          .catch(() => {});
      };

      el.progressHeading.textContent = 'Compressing PDFs...';
      el.progressBar.style.width = '0%';
      el.progressCounter.textContent = `0 of ${state.selectedFiles.length} completed`;

      const targetKb = state.config.default_target_kb || 65;
      const compRes = await fetch(`/api/jobs/${state.jobId}/compress`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          target_kb: targetKb,
          quality_mode: 'best',
          include_failed_originals: true,
        }),
      });

      if (!compRes.ok) {
        let detail = 'Failed to start compression.';
        try {
          detail = (await compRes.json()).detail || detail;
        } catch (_) {}
        throw new Error(detail);
      }
    } catch (err) {
      if (!state.cancelled) {
        el.statusMessage.textContent = err.message;
        el.progressHeading.textContent = 'Error';
      }
      finishRunState();
    }
  });
})();
