let suggestions  = [];
let editingJobId = null;
let pollTimer    = null;
let pollBusy     = false;
let lastNetToast = 0;
let jobViews     = new Map();
let jobOrder     = null;
let renderQueued = false;
let pendingJobs  = null;
let pathTimer    = null;
let pathFetch    = null;
let lastJobs     = [];
let lastFocus    = null;

const destInput     = document.getElementById('dest_folder');
const suggBox       = document.getElementById('suggestion-box');
const pathStatus    = document.getElementById('path-status');
const formCard      = document.getElementById('form-card');
const formTitle     = document.getElementById('form-title');
const btnsNormal    = document.getElementById('btns-normal');
const btnsEdit      = document.getElementById('btns-edit');
const timeGroup     = document.getElementById('time-group');
const btnSchedule   = document.getElementById('btn-schedule');
const btnSaveLinked = document.getElementById('btn-save');
const urlsTextarea  = document.getElementById('urls');
const urlGutter     = document.getElementById('url-gutter');
const urlCountEl    = document.getElementById('url-count');
const pathHistDrop  = document.getElementById('path-history-drop');
const settingsModal = document.getElementById('settings-modal');
const queueNotice = document.getElementById('queue-notice');

const BASE_TITLE = 'Aria2 Scheduler';

const HTML_ESCAPES = {'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'};
function escapeHtml(str) {
    return String(str ?? '').replace(/[&<>"']/g, c => HTML_ESCAPES[c]);
}

function iconSvg(name, className) {
    return '<svg class="' + (className || 'icon') + '" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#i-' + name + '"></use></svg>';
}

// ── Path history ──────────────────────────────────────

function getPathHistory() {
    try { return JSON.parse(localStorage.getItem('pathHistory') || '[]'); }
    catch { return []; }
}

function savePathHistory(path) {
    let hist = getPathHistory().filter(p => p !== path);
    hist.unshift(path);
    if (hist.length > 8) hist = hist.slice(0, 8);
    localStorage.setItem('pathHistory', JSON.stringify(hist));
}

function recordPathUsed(path) {
    lastUsedPath = path;
    localStorage.setItem('lastUsedPath', lastUsedPath);
    savePathHistory(path);
    updateReuseButton();
}

let lastUsedPath = localStorage.getItem('lastUsedPath') || '';

function updateReuseButton() {
    const btn = document.getElementById('btn-reuse');
    const histBtn = document.getElementById('btn-history');
    btn.hidden = !lastUsedPath;
    btn.title = lastUsedPath ? 'Reuse: ' + lastUsedPath : '';
    histBtn.style.borderRadius = lastUsedPath ? '0' : 'var(--radius-sm)';
}

function reuseLastPath() {
    if (!lastUsedPath) return;
    destInput.value = lastUsedPath;
    destInput.focus();
    destInput.setSelectionRange(destInput.value.length, destInput.value.length);
    checkPath(lastUsedPath);
}

function togglePathHistory() {
    const hist = getPathHistory();
    if (!hist.length) return;
    if (pathHistDrop.classList.contains('show')) {
        pathHistDrop.classList.remove('show');
        return;
    }
    pathHistDrop.innerHTML =
        hist.map(p => '<div class="path-history-item" data-path="' + escapeHtml(p) + '">' + escapeHtml(p) + '</div>').join('') +
        '<div class="path-history-clear">Clear history</div>';
    pathHistDrop.classList.add('show');
}

document.addEventListener('click', e => {
    if (!e.target.closest('.path-input-group')) pathHistDrop.classList.remove('show');
});

pathHistDrop.addEventListener('click', e => {
    const item = e.target.closest('.path-history-item');
    if (item && item.dataset.path) {
        destInput.value = item.dataset.path;
        pathHistDrop.classList.remove('show');
        checkPath(item.dataset.path);
    }
    if (e.target.closest('.path-history-clear')) {
        localStorage.removeItem('pathHistory');
        pathHistDrop.classList.remove('show');
    }
});

updateReuseButton();

// ── Path autocomplete ────────────────────────────────

destInput.addEventListener('keydown', e => {
    if (e.key !== 'Tab') return;
    e.preventDefault();
    if (suggestions.length === 1) {
        destInput.value = suggestions[0];
        checkPath(destInput.value);
    } else if (suggestions.length > 1) {
        destInput.value = suggestions.reduce((a, b) => {
            let i = 0;
            while (a[i] && a[i] === b[i]) i++;
            return a.slice(0, i);
        });
    }
});

destInput.addEventListener('input', e => checkPath(e.target.value));

function checkPath(val) {
    clearTimeout(pathTimer);
    if (pathFetch) pathFetch.abort();
    if (!val) {
        suggBox.innerHTML = '';
        pathStatus.classList.remove('show');
        return;
    }
    // Debounce + abort: typing stays snappy and stale results can't
    // overwrite the suggestions for the current value.
    pathTimer = setTimeout(async () => {
        pathFetch = new AbortController();
        try {
            const res  = await fetch('/autocomplete?term=' + encodeURIComponent(val), {signal: pathFetch.signal});
            const data = await res.json();
            if (destInput.value !== val) return;
            suggestions = data.paths;

            suggBox.innerHTML = suggestions.map(s => {
                const label = s.split('/').filter(x => x).pop() || s;
                return '<button type="button" class="sugg-item" data-path="' + escapeHtml(s) + '">' + escapeHtml(label) + '</button>';
            }).join('');

            suggBox.querySelectorAll('.sugg-item').forEach(el => {
                el.addEventListener('mousedown', e => {
                    e.preventDefault();
                    destInput.value = el.dataset.path;
                    checkPath(el.dataset.path);
                });
            });

            pathStatus.classList.toggle('show', !data.exists && suggestions.length === 0);
        } catch (e) {
            if (e.name !== 'AbortError') pathStatus.classList.remove('show');
        }
    }, 130);
}

// ── Toasts ───────────────────────────────────────────

function showToast(msg, type) {
    type = type || 'error';
    const icons = {error:'circle-close', warning:'circle-alert', success:'circle-check'};
    const container = document.getElementById('toast-container');
    const toast = document.createElement('div');
    toast.className = 'toast ' + type;
    toast.innerHTML =
        '<span class="toast-icon" aria-hidden="true">' + iconSvg(icons[type]) + '</span>' +
        '<span class="toast-msg">' + escapeHtml(msg) + '</span>' +
        '<button type="button" class="toast-close" aria-label="Dismiss notification">' + iconSvg('close') + '</button>';
    toast.querySelector('.toast-close').addEventListener('click', () => toast.remove());
    container.appendChild(toast);
    setTimeout(() => toast.remove(), 3900);
}

async function safeFetch(url, opts) {
    try {
        const res = await fetch(url, opts);
        if (!res.ok) {
            const data = await res.json().catch(() => ({}));
            throw new Error(data.message || 'Server error (' + res.status + ')');
        }
        return res;
    } catch (e) {
        // Polling can fail repeatedly when the server restarts; don't
        // stack a toast on every attempt.
        const now = Date.now();
        const background = url === '/jobs';
        if (!background || now - lastNetToast > 20000) {
            if (background) lastNetToast = now;
            if (e.name === 'TypeError' && e.message.includes('fetch')) {
                showToast('Cannot reach server. Is the app running?', 'error');
            } else {
                showToast(e.message, 'error');
            }
        }
        throw e;
    }
}

async function createPath() {
    try {
        await safeFetch('/create_path', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({path: destInput.value})
        });
    } catch { return; }
    checkPath(destInput.value);
}

// ── URL parsing ──────────────────────────────────────

function getUrls() {
    return urlsTextarea.value.split(/[\n\r]+/).map(u => u.trim()).filter(u => u);
}

const URL_RE = /^https?:\/\//i;
function isValidUrl(u) { return URL_RE.test(u); }

function updateUrlCount() {
    const urls = getUrls();
    const total = urls.length;
    const invalid = urls.filter(u => !isValidUrl(u)).length;
    if (!total) { urlCountEl.innerHTML = ''; return; }
    let html = '<span class="total">' + total + ' link' + (total !== 1 ? 's' : '') + '</span>';
    if (invalid) html += '<span class="bad">' + invalid + ' invalid</span>';
    urlCountEl.innerHTML = html;
}

let gutterLineCount = 0;

function updateActiveLine() {
    const value = urlsTextarea.value;
    const line = value.slice(0, urlsTextarea.selectionStart).split('\n').length;
    const rows = urlGutter.children;
    for (let i = 0; i < rows.length; i++)
        rows[i].classList.toggle('active', value !== '' && i + 1 === line);
}

function updateGutter() {
    const lines = urlsTextarea.value.split('\n');
    const count = Math.max(1, lines.length);
    if (count !== gutterLineCount) {
        let html = '';
        for (let i = 1; i <= count; i++)
            html += '<span class="gutter-row"><span class="mark"></span><span class="num">' + i + '</span></span>';
        urlGutter.innerHTML = html;
        urlGutter.style.flexBasis = Math.max(26, String(count).length * 8 + 18) + 'px';
        gutterLineCount = count;
    }
    const rows = urlGutter.children;
    for (let i = 0; i < rows.length; i++) {
        const raw = (lines[i] || '').trim();
        rows[i].classList.toggle('invalid', raw !== '' && !isValidUrl(raw));
    }
    updateActiveLine();
    urlGutter.scrollTop = urlsTextarea.scrollTop;
}

urlsTextarea.addEventListener('input', () => { updateGutter(); updateUrlCount(); });
urlsTextarea.addEventListener('scroll', () => { urlGutter.scrollTop = urlsTextarea.scrollTop; });
['click', 'keyup', 'select', 'focus'].forEach(evt =>
    urlsTextarea.addEventListener(evt, updateActiveLine));
urlsTextarea.addEventListener('paste', () => setTimeout(() => {
    // Browsers scroll long lines to reveal the caret after a paste —
    // snap back so the start of the links stays visible next to the
    // line numbers.
    urlsTextarea.scrollLeft = 0;
    updateGutter();
    updateUrlCount();
}, 50));
urlsTextarea.addEventListener('keydown', e => {
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
        e.preventDefault();
        submitTask(document.getElementById('start_time').value ? 'schedule' : 'now');
    }
});

// ── Edit mode ────────────────────────────────────────

function enterEditMode(job) {
    editingJobId = job.id;
    destInput.value = job.folder;
    urlsTextarea.value = job.urls.join('\n');
    document.getElementById('start_time').value = (job.time === 'NOW' ? '' : job.time);

    formCard.classList.add('editing');
    formTitle.textContent = 'Editing task';
    btnsNormal.hidden = true;
    btnsEdit.hidden = false;
    btnSchedule.hidden = true;
    btnSaveLinked.hidden = false;
    timeGroup.classList.add('editing');
    window.scrollTo({top: 0, behavior: 'smooth'});
    checkPath(job.folder);
    updateGutter();
    updateUrlCount();
    refreshJobs();
}

function cancelEdit() {
    editingJobId = null;
    clearForm();
    formCard.classList.remove('editing');
    formTitle.textContent = 'New task';
    btnsNormal.hidden = false;
    btnsEdit.hidden = true;
    btnSchedule.hidden = false;
    btnSaveLinked.hidden = true;
    timeGroup.classList.remove('editing');
    refreshJobs();
}

function clearForm() {
    destInput.value = '';
    urlsTextarea.value = '';
    document.getElementById('start_time').value = '';
    suggBox.innerHTML = '';
    pathStatus.classList.remove('show');
    gutterLineCount = 0;
    urlGutter.innerHTML = '';
    urlCountEl.innerHTML = '';
}

async function saveEdit() {
    const folder = destInput.value.trim();
    const urls   = urlsTextarea.value.trim();
    if (!folder) { showToast('Please enter a destination path.', 'warning'); return; }
    if (!urls)   { showToast('Please enter at least one link.', 'warning'); return; }

    try {
        await safeFetch('/edit/' + encodeURIComponent(editingJobId), {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({dest_folder: folder, urls: urls, start_time: document.getElementById('start_time').value})
        });
    } catch { return; }
    recordPathUsed(folder);
    cancelEdit();
}

// ── Form submission ──────────────────────────────────

async function submitTask(mode) {
    const folder = destInput.value.trim();
    const urls   = urlsTextarea.value.trim();
    const t      = document.getElementById('start_time').value;
    if (!folder) { showToast('Please enter a destination path.', 'warning'); return; }
    if (!urls)   { showToast('Please enter at least one link.', 'warning'); return; }
    if (mode === 'schedule' && !t) { showToast('Please select a time.', 'warning'); return; }

    try {
        await safeFetch('/schedule', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({dest_folder: folder, urls, start_time: t, start_now: mode === 'now'})
        });
    } catch { return; }
    recordPathUsed(folder);
    clearForm();
    refreshJobs();
}

// ── Time helpers ─────────────────────────────────────

const BYTE_UNITS = {B:1, KB:1024, MB:1024**2, GB:1024**3, TB:1024**4};

function parseBytes(text) {
    const m = String(text || '').trim().match(/^([\d.,]+)\s*(B|KB|MB|GB|TB)$/i);
    if (!m) return 0;
    return parseFloat(m[1].replace(/,/g, '')) * BYTE_UNITS[m[2].toUpperCase()];
}

function parseSpeed(text) {
    const m = String(text || '').trim().match(/^([\d.,]+)\s*(B|KB|MB|GB|TB)\/s$/i);
    return m ? parseFloat(m[1].replace(/,/g, '')) * BYTE_UNITS[m[2].toUpperCase()] : 0;
}

function durationWords(seconds, maxUnits) {
    seconds = Math.max(0, Math.round(seconds));
    const days = Math.floor(seconds / 86400); seconds %= 86400;
    const hours = Math.floor(seconds / 3600); seconds %= 3600;
    const mins = Math.floor(seconds / 60);
    const parts = [];
    if (days) parts.push(days + 'd');
    if (hours) parts.push(hours + 'h');
    if (mins) parts.push(mins + 'm');
    if (!parts.length) parts.push(Math.max(1, seconds) + 's');
    return parts.slice(0, maxUnits || 2).join(' ');
}

function etaOf(j) {
    if (j.status !== 'running') return '';
    const speed = parseSpeed(j.speed);
    if (!speed) return '';
    const parts = String(j.size || '').split('/');
    const done  = parseBytes(parts[0]);
    const total = parseBytes(parts[1] || parts[0]);
    let remaining = total > done ? total - done : 0;
    const pct = parseFloat(j.progress);
    if (!remaining && pct > 0 && pct < 100 && total > 0) remaining = total * (100 - pct) / 100;
    if (!remaining) return '';
    return '~' + durationWords(remaining / speed);
}

function countdownText(j) {
    if (j.pending_action === 'delete') return 'Waiting to confirm deletion';
    if (j.pending_action === 'dl_pause') return 'Waiting to confirm pause';
    if (j.pending_action === 'dl_resume') return 'Waiting to confirm resume';
    if (j.status === 'finishing') return 'Saving to completion history';
    if (j.status === 'recovering') return 'Waiting for download status';
    if (j.status === 'queued') return 'Waiting for a download slot';
    if (j.status !== 'waiting' && j.status !== 'failed') return '';
    if (j.sched_paused) return 'Schedule paused';
    const target = Date.parse(j.next_run_at);
    if (!Number.isFinite(target)) return '';
    const seconds = (target - Date.now()) / 1000;
    const label = j.status === 'failed' ? 'Next retry' : 'Starts';
    return seconds > 0 ? label + ' in ' + durationWords(seconds) : label + ' shortly';
}

// ── Job list ─────────────────────────────────────────

const ICONS = {
    start_now:'play', pause:'pause', resume:'play', dl_pause:'pause', dl_resume:'play',
    edit:'edit', del:'trash', retry:'refresh', retry_failed:'refresh'
};

function actionBtn(id, action, label, cls) {
    return '<button type="button" class="btn ' + cls + '" ' +
           'aria-label="' + escapeHtml(label + ' (' + id + ')') + '" ' +
           'onclick="control(\'' + escapeHtml(id) + '\',\'' + action + '\')">' +
           iconSvg(ICONS[action], 'ico icon') + escapeHtml(label) + '</button>';
}

function jobSignature(j) {
    const errors = j.failed_urls.map(u => (j.failed_errors || {})[u] || '').join('|');
    return [j.time, j.folder, j.status, j.url_total, j.done_count,
            j.sched_paused, j.has_active_download, j.pending_action, j.failed_urls.join('|'), errors,
            j.id === editingJobId].join('\u0001');
}

function jobCardClass(j) {
    const left = j.status === 'waiting' || j.status === 'queued' || j.status === 'failed';
    return 'job-card status-' + j.status +
           (left ? ' align-actions-left' : '') +
           (j.id === editingJobId ? ' being-edited' : '');
}

function jobButtons(j) {
    const isRunning = j.status === 'running';
    const isPaused  = j.status === 'paused' || j.status === 'dl_paused';
    const isFailed  = j.status === 'failed';
    const isWaiting = j.status === 'waiting';
    const isActive  = isRunning || isPaused || j.status === 'recovering';
    if (j.id === editingJobId || j.pending_action || j.status === 'finishing') return '';

    const editBtn = '<button type="button" class="btn btn--edit" aria-label="Edit task ' + escapeHtml(j.id) + '" ' +
                    'onclick="editJob(\'' + escapeHtml(j.id) + '\')">' + iconSvg('edit', 'ico icon') + 'Edit</button>';
    const deleteBtn = '<button type="button" class="btn btn--danger" data-armed="0" aria-label="Delete task ' + escapeHtml(j.id) + '" ' +
                      'onclick="armDelete(\'' + escapeHtml(j.id) + '\',this)">' + iconSvg('trash', 'ico icon') + 'Delete</button>';

    let btns = '';
    if (isFailed) {
        if (j.failed_urls.length) {
            btns += actionBtn(j.id, 'retry_failed', 'Retry failed links', 'btn--retry');
        }
        if (j.time !== 'NOW') btns += actionBtn(j.id, 'pause', j.sched_paused ? 'Resume schedule' : 'Pause schedule', 'btn--warn');
        if (!j.has_active_download) btns += editBtn;
        btns += deleteBtn;
        return btns;
    }
    if (isWaiting) {
        btns += actionBtn(j.id, 'start_now', 'Start now', 'btn--start');
        btns += actionBtn(j.id, 'pause', j.sched_paused ? 'Resume schedule' : 'Pause schedule', 'btn--warn');
    }
    if (isRunning) btns += actionBtn(j.id, 'dl_pause', 'Pause', 'btn--warn');
    if (isPaused)  btns += actionBtn(j.id, 'dl_resume', 'Resume', 'btn--start');
    if (!isActive && !j.has_active_download) btns += editBtn;
    btns += deleteBtn;
    return btns;
}

function failedHTML(j) {
    if (j.status !== 'failed' || !j.failed_urls.length) {
        return '<div class="failed-box" data-role="failed" hidden></div>';
    }
    const errors = j.failed_errors || {};
    return `<details class="failed-box" data-role="failed">
        <summary>${iconSvg('chevron-right', 'icon icon--small disclosure-icon')}${j.failed_urls.length} failed link${j.failed_urls.length !== 1 ? 's' : ''} — click to expand</summary>
        <div class="failed-progress">${j.done_count} / ${j.url_total} files done</div>
        <ul class="failed-list">
            ${j.failed_urls.map(u => {
                const err = errors[u];
                return '<li><span class="entry"><span class="url">' + escapeHtml(u) + '</span>' +
                    (err ? '<span class="err">' + escapeHtml(err) + '</span>' : '') + '</span>' +
                    (j.pending_action ? '' : '<button type="button" class="mini-btn" aria-label="Retry link ' + escapeHtml(u) + '" ' +
                    'onclick="retryUrl(\'' + escapeHtml(j.id) + '\',this.dataset.u)" data-u="' + escapeHtml(u) + '">Retry</button>') + '</li>';
            }).join('')}
        </ul>
    </details>`;
}

function cardHTML(j) {
    const isRunning  = j.status === 'running';
    const isPaused   = j.status === 'paused' || j.status === 'dl_paused';
    const isFailed   = j.status === 'failed';
    const isActive   = isRunning || isPaused;
    const isEditing  = j.id === editingJobId;
    const showFailed = Boolean(isFailed && j.failed_urls.length);
    const statusLabel = isEditing ? 'editing' : j.status;
    const pct = parseFloat(j.progress) || 0;

    return `
    <article class="${jobCardClass(j)}" data-job-id="${escapeHtml(j.id)}">
        <div class="job-top">
            <div class="job-heading">
                <span class="job-time mono" data-role="time">[${escapeHtml(j.time)}]</span>
                <span class="badge" data-role="badge" data-status="${escapeHtml(statusLabel)}">${escapeHtml(statusLabel.replace('_', ' '))}</span>
                <span class="job-folder mono" data-role="folder" title="${escapeHtml(j.folder)}">${escapeHtml(j.folder)}</span>
            </div>
            <div class="job-actions" data-role="actions">${jobButtons(j)}</div>
        </div>
        <div class="job-sub" data-role="header-sub" ${countdownText(j) ? '' : 'hidden'}>
            <span class="eta" data-role="countdown"></span>
        </div>
        <div class="job-progress" data-role="progress-block" ${isActive || showFailed ? '' : 'hidden'}>
            <div class="download-stats" data-role="stats" ${isActive ? '' : 'hidden'}>
                <div class="current-file mono ${isPaused ? 'is-paused' : ''}" data-role="file">
                    <span class="file-ico" aria-hidden="true">${iconSvg(isPaused ? 'pause' : 'file', 'icon icon--small')}</span>
                    <span>${escapeHtml(j.current_file || j.current_url || 'Waiting for file…')}</span>
                </div>
                <div class="progress-track" role="progressbar" aria-label="Download progress"
                     aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}" data-role="bar-wrap">
                    <div class="progress-fill ${isPaused ? 'is-paused' : ''}" style="width:${pct}%" data-role="bar"></div>
                </div>
                <div class="progress-meta">
                    <span><span data-role="pct">${pct}%</span> <span class="dot">·</span> <span data-role="size">${escapeHtml(j.size || '—')}</span></span>
                    <span class="speed" data-role="speed">${isPaused ? 'Paused' : escapeHtml(j.speed || '0 B/s')}</span>
                </div>
                <div class="job-sub" data-role="detail"></div>
            </div>
            ${failedHTML(j)}
        </div>
    </article>`;
}

// Index a card's data-role nodes once so polling never runs a selector
// query per field. Only the rare failed-box replacement needs a re-query.
function indexRoles(el) {
    const map = new Map();
    el.querySelectorAll('[data-role]').forEach(n => map.set(n.dataset.role, n));
    return map;
}

function setText(view, name, text) {
    const node = view.roles.get(name);
    if (node) node.textContent = text;
}

function updateJobDynamic(view, j) {
    const q = name => view.roles.get(name);
    const isPaused = j.status === 'paused' || j.status === 'dl_paused';
    const active = j.status === 'running' || isPaused;

    const block = q('progress-block');
    if (block) block.hidden = !(active || (j.status === 'failed' && j.failed_urls.length));
    const stats = q('stats');
    if (stats) stats.hidden = !active;
    const countdown = countdownText(j);
    setText(view, 'countdown', countdown);
    const headerSub = q('header-sub');
    if (headerSub) headerSub.hidden = !countdown;

    if (!active) return;
    const pct = parseFloat(j.progress) || 0;
    const bar = q('bar');
    if (bar) {
        bar.style.width = pct + '%';
        bar.classList.toggle('is-paused', isPaused);
    }
    const wrap = q('bar-wrap');
    if (wrap) wrap.setAttribute('aria-valuenow', String(Math.round(pct)));
    const file = q('file');
    if (file) {
        file.classList.toggle('is-paused', isPaused);
        const ico = file.querySelector('.file-ico');
        if (ico) ico.innerHTML = iconSvg(isPaused ? 'pause' : 'file', 'icon icon--small');
        file.lastElementChild.textContent = ' ' + (j.current_file || j.current_url || 'Waiting for file…');
    }
    setText(view, 'pct', pct + '%');
    setText(view, 'size', j.size || '—');
    setText(view, 'speed', isPaused ? 'Paused' : (j.speed || '0 B/s'));
    const eta = etaOf(j);
    setText(view, 'detail', (j.done_count || 0) + ' / ' + j.url_total + ' files done' + (eta ? ' · ETA ' + eta : ''));
}

// Patch a card in place — never replace the whole node, so focus,
// scroll position and open <details> survive a refresh.
function patchJob(view, j) {
    const el = view.el;
    const q = name => view.roles.get(name);
    const sig = jobSignature(j);
    if (sig !== view.sig) {
        const isEditing = j.id === editingJobId;
        const status = isEditing ? 'editing' : j.status;
        el.className = jobCardClass(j);
        setText(view, 'time', '[' + j.time + ']');
        const b = q('badge');
        if (b) { b.dataset.status = status; b.textContent = status.replace('_', ' '); }
        const folder = q('folder');
        if (folder) { folder.textContent = j.folder; folder.title = j.folder; }
        const actions = q('actions');
        if (actions) actions.innerHTML = jobButtons(j);
        const failed = q('failed');
        if (failed) {
            const wasOpen = failed.open;
            failed.outerHTML = failedHTML(j);
            const fresh = el.querySelector('[data-role="failed"]');
            if (fresh) {
                if (wasOpen && fresh.tagName === 'DETAILS') fresh.open = true;
                view.roles.set('failed', fresh);
            }
        }
        view.sig = sig;
    }
    updateJobDynamic(view, j);
}

function renderJobsNow(jobs) {
    const list = document.getElementById('job-list');
    const timezone = jobs.find(j => j.schedule_timezone)?.schedule_timezone;
    if (timezone) document.getElementById('schedule-zone').textContent = timezone + ' · daily until complete';
    document.getElementById('empty-state').hidden = jobs.length > 0;
    const ids = jobs.map(j => j.id).join('|');

    if (ids !== jobOrder) {
        const present = new Set(jobs.map(j => j.id));
        for (const [id, view] of jobViews) {
            if (!present.has(id)) { view.el.remove(); jobViews.delete(id); }
        }
        if (completedHistory.open) refreshCompleted();
        jobs.forEach((j, index) => {
            let view = jobViews.get(j.id);
            if (!view) {
                const holder = document.createElement('div');
                holder.innerHTML = cardHTML(j);
                const node = holder.firstElementChild;
                view = {el: node, sig: jobSignature(j), roles: indexRoles(node)};
                jobViews.set(j.id, view);
            }
            const ref = list.children[index + 1] || null; // empty-state is child 0
            if (view.el !== ref) list.insertBefore(view.el, ref);
        });
        jobOrder = ids;
    }

    jobs.forEach(j => {
        const view = jobViews.get(j.id);
        if (view) patchJob(view, j);
    });
}

// Coalesce renders triggered by multiple responses in the same frame.
function refreshJobsInner(jobs) {
    pendingJobs = jobs;
    if (renderQueued) return;
    renderQueued = true;
    requestAnimationFrame(() => {
        renderQueued = false;
        renderJobsNow(pendingJobs);
    });
    // rAF can be suspended for occluded windows — don't let updates stall.
    setTimeout(() => {
        if (renderQueued) {
            renderQueued = false;
            renderJobsNow(pendingJobs);
        }
    }, 120);
}

function disarm(btn) {
    if (!btn.dataset.armed) return;
    delete btn.dataset.armed;
    btn.classList.remove('is-armed');
    if (btn.dataset.prevHTML) btn.innerHTML = btn.dataset.prevHTML;
    delete btn.dataset.prevHTML;
}

function disarmAll() {
    document.querySelectorAll('.btn[data-armed]').forEach(disarm);
}

function armDelete(id, btn) {
    if (btn.dataset.armed === '1') {
        control(id, 'delete');
        return;
    }
    disarmAll();
    btn.dataset.armed = '1';
    btn.dataset.prevHTML = btn.innerHTML;
    btn.classList.add('is-armed');
    btn.textContent = 'Confirm delete?';
    btn.setAttribute('aria-label', 'Click again to confirm delete of ' + id);
    setTimeout(() => { if (btn.isConnected) disarm(btn); }, 4000);
}

function retryUrl(id, url) {
    control(id, 'retry_url', {url: url});
}

async function editJob(id) {
    let job = lastJobs.find(j => j.id === id);
    if (!job) {
        try {
            const res = await safeFetch('/jobs');
            job = (await res.json()).find(j => j.id === id);
        } catch { return; }
    }
    if (job) enterEditMode(job);
}

async function control(id, action, payload) {
    disarmAll();
    const opts = {method: 'POST'};
    if (payload) {
        opts.headers = {'Content-Type': 'application/json'};
        opts.body = JSON.stringify(payload);
    }
    try {
        const res = await safeFetch('/control/' + action + '/' + encodeURIComponent(id), opts);
        if (res.status === 202) {
            const {message} = await res.json();
            showToast(message, 'warning');
        }
    } catch {}
    refreshJobs();
}

function updateTabTitle(jobs) {
    let running = 0, paused = 0, failed = 0;
    for (const j of jobs) {
        if (j.status === 'running') running++;
        else if (j.status === 'paused' || j.status === 'dl_paused') paused++;
        else if (j.status === 'failed') failed++;
    }
    let prefix = '';
    if (running)     prefix = 'Downloading · ';
    else if (paused) prefix = 'Paused · ';
    else if (failed) prefix = 'Failed · ';
    const title = prefix + BASE_TITLE;
    if (document.title !== title) document.title = title;
}

// ── Polling (one chain, never overlapping requests) ───

function showQueueNotice(message) {
    if (queueNotice.textContent !== message) queueNotice.textContent = message;
    queueNotice.hidden = !message;
}

function updateQueueNotice(jobs, headers) {
    const messages = [];
    if (headers.get('X-Task-Save-Failed') === 'true') {
        messages.push('Could not save task changes. Check that the task file is writable.');
    }
    if (jobs.some(job => job.status === 'paused' && !job.pending_action)) {
        messages.push('A paused download is holding the queue. Resume or delete it to continue.');
    }
    showQueueNotice(messages.join(' '));
}

async function loadJobs() {
    if (pollBusy) return null;
    pollBusy = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    try {
        const res = await safeFetch('/jobs', {signal: controller.signal});
        const jobs = await res.json();
        lastJobs = jobs;
        updateQueueNotice(jobs, res.headers);
        refreshJobsInner(jobs);
        updateTabTitle(jobs);
        return jobs;
    } catch {
        showQueueNotice('Cannot reach the web UI. Waiting to reconnect.');
        return null;
    } finally {
        clearTimeout(timeout);
        pollBusy = false;
    }
}

function scheduleNext(ms) {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(poll, ms);
}

function reschedule(jobs) {
    const busy = !queueNotice.hidden || jobs?.some(j => j.pending_action ||
        ['running', 'queued', 'recovering', 'finishing'].includes(j.status));
    scheduleNext(document.hidden ? 15000 : busy ? 1500 : 5000);
}

function poll() {
    clearTimeout(pollTimer);
    loadJobs().then(jobs => {
        if (jobs === null && pollBusy) scheduleNext(600); // another refresh owns the request
        else reschedule(jobs);
    });
}

function refreshJobs() { poll(); }

document.addEventListener('visibilitychange', () => {
    if (document.hidden) scheduleNext(15000);
    else poll();
});

const completedHistory = document.getElementById('completed-history');
let historyRequest = 0;
async function refreshCompleted() {
    const requestId = ++historyRequest;
    try {
        const entries = await (await safeFetch('/completed')).json();
        if (requestId !== historyRequest) return;
        const items = entries.map(entry => {
            const item = document.createElement('li');
            const date = new Date(entry.finished_at * 1000).toLocaleString();
            item.textContent = `${entry.folder} · ${entry.files} ${entry.files === 1 ? 'file' : 'files'} · ${date}`;
            return item;
        });
        if (!items.length) {
            const item = document.createElement('li');
            item.textContent = 'No completed tasks yet.';
            items.push(item);
        }
        document.getElementById('completed-list').replaceChildren(...items);
    } catch {}
}
completedHistory.addEventListener('toggle', () => {
    if (completedHistory.open) refreshCompleted();
});

// ── Settings ────────────────────────────────────────

const focusableSelector = 'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])';

function openSettings() {
    lastFocus = document.activeElement;
    settingsModal.classList.add('show');
    loadSettings();
    document.getElementById('set_conns').focus();
    document.getElementById('set_conns').select();
}

function closeSettings() {
    settingsModal.classList.remove('show');
    if (lastFocus && lastFocus.focus) lastFocus.focus();
}

const settingInputs = [...settingsModal.querySelectorAll('[data-setting]')];

async function loadSettings() {
    try {
        const res = await safeFetch('/settings');
        const s = (await res.json()).settings || {};
        for (const el of settingInputs) {
            const key = el.dataset.setting;
            if (!(key in s)) continue;
            if (el.type === 'checkbox') el.checked = Boolean(s[key]);
            else el.value = s[key];
        }
    } catch {}
}

async function saveSettings() {
    const payload = {};
    for (const el of settingInputs) {
        const key = el.dataset.setting;
        if (el.type === 'checkbox') payload[key] = el.checked;
        else if (el.dataset.type === 'int') payload[key] = parseInt(el.value, 10);
        else payload[key] = el.value.trim();
    }
    const bad = msg => { showToast(msg, 'warning'); };
    if (!Number.isInteger(payload.connections_per_server) || payload.connections_per_server < 1 || payload.connections_per_server > 16)
        return bad('Connections must be between 1 and 16.');
    if (!/^\d+[MKG]$/i.test(payload.min_split_size))
        return bad('Segment size must look like 4M, 8M, 16M…');
    if (!['none', 'prealloc', 'falloc', 'trunc'].includes(payload.file_allocation))
        return bad('Choose a valid file allocation method.');
    if (!/^(0|\d+[KMG])$/i.test(payload.max_download_limit))
        return bad('Speed limit must be 0 or a value like 10M.');
    for (const [key, lo, hi] of [['max_tries', 0, 64], ['retry_wait', 0, 600],
                                 ['connect_timeout', 1, 600], ['timeout', 1, 600]]) {
        const n = payload[key];
        if (!Number.isInteger(n) || n < lo || n > hi)
            return bad(key.replace(/_/g, ' ') + ' must be between ' + lo + ' and ' + hi + '.');
    }
    try {
        await safeFetch('/settings', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(payload)
        });
        showToast('Settings saved — applies to new downloads.', 'success');
        closeSettings();
    } catch {}
}

settingsModal.addEventListener('click', e => {
    if (e.target === settingsModal) closeSettings();
});
settingsModal.addEventListener('keydown', e => {
    if (e.key !== 'Tab') return;
    const items = [...settingsModal.querySelectorAll(focusableSelector)].filter(el =>
        !el.hidden && el.offsetParent !== null && !el.closest('details:not([open])'));
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
});
document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && settingsModal.classList.contains('show')) closeSettings();
});

updateGutter();
poll();
