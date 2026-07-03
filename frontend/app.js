// === Cron Job Manager - SPA ===

const $ = (sel, ctx = document) => ctx.querySelector(sel);
const $$ = (sel, ctx = document) => [...ctx.querySelectorAll(sel)];
const app = () => $('#app');

// === API Helpers ===

async function api(path, opts = {}) {
    const res = await fetch(`/api${path}`, {
        headers: { 'Content-Type': 'application/json', ...opts.headers },
        ...opts,
        body: opts.body ? JSON.stringify(opts.body) : undefined,
    });
    if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: res.statusText }));
        throw new Error(err.detail || 'Request failed');
    }
    if (res.headers.get('content-type')?.includes('application/json')) {
        return res.json();
    }
    return res;
}

const API = {
    jobs: {
        list: () => api('/jobs'),
        get: (id) => api(`/jobs/${id}`),
        create: (data) => api('/jobs', { method: 'POST', body: data }),
        update: (id, data) => api(`/jobs/${id}`, { method: 'PUT', body: data }),
        delete: (id) => api(`/jobs/${id}`, { method: 'DELETE' }),
        run: (id) => api(`/jobs/${id}/run`, { method: 'POST' }),
    },
    steps: {
        list: (jobId) => api(`/jobs/${jobId}/steps`),
        create: (jobId, data) => api(`/jobs/${jobId}/steps`, { method: 'POST', body: data }),
        update: (jobId, id, data) => api(`/jobs/${jobId}/steps/${id}`, { method: 'PUT', body: data }),
        delete: (jobId, id) => api(`/jobs/${jobId}/steps/${id}`, { method: 'DELETE' }),
        reorder: (jobId, ids) => api(`/jobs/${jobId}/steps/reorder`, { method: 'PUT', body: { step_ids: ids } }),
    },
    executions: {
        list: (jobId) => api(`/jobs/${jobId}/executions`),
        get: (id) => api(`/executions/${id}`),
        results: (id) => api(`/executions/${id}/results`),
        active: () => api('/executions/active'),
        recent: (limit = 30) => api(`/executions/recent?limit=${limit}`),
    },
    versions: {
        list: (jobId) => api(`/jobs/${jobId}/versions`),
        get: (id) => api(`/versions/${id}`),
        run: (id) => api(`/versions/${id}/run`, { method: 'POST' }),
        restore: (id) => api(`/versions/${id}/restore`, { method: 'POST' }),
    },
    outputs: {
        list: () => api('/outputs'),
        get: (filename) => `/api/outputs/${filename}`,
    },
    scheduler: {
        status: () => api('/scheduler/status'),
    },
    testRun: (data) => api('/test-run', { method: 'POST', body: data }),
};


// === Cron Expression Parser ===

function cronToHuman(expr) {
    if (!expr) return '';
    const parts = expr.trim().split(/\s+/);
    if (parts.length !== 5) return 'Invalid cron expression';

    const [minute, hour, dom, month, dow] = parts;

    const monthNames = ['', 'January', 'February', 'March', 'April', 'May', 'June',
        'July', 'August', 'September', 'October', 'November', 'December'];
    const dayNames = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];

    function formatTime(h, m) {
        const hr = parseInt(h);
        const mn = parseInt(m);
        if (isNaN(hr)) return '';
        const ampm = hr >= 12 ? 'PM' : 'AM';
        const h12 = hr === 0 ? 12 : hr > 12 ? hr - 12 : hr;
        return `${h12}:${String(mn || 0).padStart(2, '0')} ${ampm}`;
    }

    // Every minute
    if (minute === '*' && hour === '*' && dom === '*' && month === '*' && dow === '*') {
        return 'Every minute';
    }

    // Interval patterns */N
    if (minute.startsWith('*/') && hour === '*' && dom === '*' && month === '*' && dow === '*') {
        const n = minute.slice(2);
        return `Every ${n} minute${n === '1' ? '' : 's'}`;
    }
    if (hour.startsWith('*/') && dom === '*' && month === '*' && dow === '*') {
        const n = hour.slice(2);
        return `Every ${n} hour${n === '1' ? '' : 's'}`;
    }

    let timeStr = '';
    if (minute !== '*' && hour !== '*') {
        timeStr = `At ${formatTime(hour, minute)}`;
    } else if (minute !== '*' && hour === '*') {
        timeStr = `At minute ${minute} of every hour`;
    } else if (minute === '*' && hour !== '*') {
        timeStr = `Every minute during hour ${hour}`;
    }

    // Specific day of week
    if (dow !== '*' && dom === '*' && month === '*') {
        const days = dow.split(',').map(d => dayNames[parseInt(d)] || d).join(', ');
        return `${timeStr || 'Every minute'} on ${days}`;
    }

    // Specific day of month
    if (dom !== '*' && dow === '*' && month === '*') {
        return `${timeStr || 'Every minute'} on day ${dom} of every month`;
    }

    // Specific month
    if (month !== '*' && dom === '*' && dow === '*') {
        const m = monthNames[parseInt(month)] || month;
        return `${timeStr || 'Every minute'} in ${m}`;
    }

    // Daily with specific time
    if (dom === '*' && month === '*' && dow === '*' && timeStr) {
        return `${timeStr} every day`;
    }

    // Fallback
    if (timeStr) return timeStr;
    return expr;
}

function validateCron(expr) {
    if (!expr) return 'Cron expression is required';
    const parts = expr.trim().split(/\s+/);
    if (parts.length !== 5) return 'Must have exactly 5 fields (min hour dom month dow)';

    const ranges = [
        { name: 'minute', min: 0, max: 59 },
        { name: 'hour', min: 0, max: 23 },
        { name: 'day of month', min: 1, max: 31 },
        { name: 'month', min: 1, max: 12 },
        { name: 'day of week', min: 0, max: 7 },
    ];

    for (let i = 0; i < 5; i++) {
        const p = parts[i];
        const r = ranges[i];
        if (p === '*') continue;
        if (/^\*\/\d+$/.test(p)) {
            const n = parseInt(p.slice(2));
            if (n < 1 || n > r.max) return `Invalid step value for ${r.name}`;
            continue;
        }
        // Handle ranges and lists
        const segments = p.split(',');
        for (const seg of segments) {
            if (seg.includes('-')) {
                const [a, b] = seg.split('-').map(Number);
                if (isNaN(a) || isNaN(b) || a < r.min || b > r.max || a > b) {
                    return `Invalid range for ${r.name}`;
                }
            } else {
                const n = parseInt(seg);
                if (isNaN(n) || n < r.min || n > r.max) {
                    return `Invalid value "${seg}" for ${r.name} (${r.min}-${r.max})`;
                }
            }
        }
    }
    return null;
}


// === Time Formatting ===

function formatDateTime(iso) {
    if (!iso) return '-';
    const d = new Date(iso);
    return d.toLocaleString();
}

function formatDate(iso) {
    if (!iso) return '-';
    const d = new Date(iso);
    return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
}

function formatTime(iso) {
    if (!iso) return '-';
    const d = new Date(iso);
    return d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

function formatDuration(start, end) {
    if (!start || !end) return '-';
    const ms = new Date(end) - new Date(start);
    if (ms < 1000) return `${ms}ms`;
    if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
    return `${(ms / 60000).toFixed(1)}m`;
}

function formatSize(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function statusDotClass(status) {
    if (!status) return 'gray';
    if (status === 'completed') return 'green';
    if (status === 'failed') return 'red';
    if (status === 'running' || status === 'pending') return 'yellow';
    return 'gray';
}

function escapeHtml(str) {
    if (!str) return '';
    return str.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
              .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}


// === Modal ===

function openModal(title, body) {
    $('#modal-title').textContent = title;
    $('#modal-body').innerHTML = body;
    $('#modal-overlay').classList.add('open');
}

function closeModal() {
    $('#modal-overlay').classList.remove('open');
}

$('#modal-overlay').addEventListener('click', (e) => {
    if (e.target === $('#modal-overlay')) closeModal();
});


// === Router ===

function getRoute() {
    const hash = location.hash || '#/dashboard';
    const [path, ...rest] = hash.slice(1).split('?');
    return path;
}

function navigate(path) {
    location.hash = path;
}

async function router() {
    const path = getRoute();
    updateNav(path);
    destroyCMInstances();

    if (path === '/' || path === '/dashboard') {
        await renderDashboard();
    } else if (path === '/jobs') {
        await renderJobsList();
    } else if (path === '/jobs/new') {
        await renderJobEditor(null);
    } else if (path.match(/^\/jobs\/(\d+)$/)) {
        const id = path.match(/^\/jobs\/(\d+)$/)[1];
        await renderJobEditor(id);
    } else if (path.match(/^\/jobs\/(\d+)\/history$/)) {
        const id = path.match(/^\/jobs\/(\d+)\/history$/)[1];
        await renderExecutionHistory(id);
    } else if (path.match(/^\/executions\/(\d+)$/)) {
        const id = path.match(/^\/executions\/(\d+)$/)[1];
        await renderExecutionDetail(id);
    } else if (path === '/history') {
        await renderGlobalHistory();
    } else if (path === '/outputs') {
        await renderOutputs();
    } else {
        app().innerHTML = '<div class="empty-state"><h3>Page Not Found</h3></div>';
    }
}

function updateNav(path) {
    $$('.sidebar-link').forEach(a => {
        const nav = a.dataset.nav;
        const isActive =
            (nav === 'dashboard' && (path === '/' || path === '/dashboard')) ||
            (nav === 'jobs' && (path === '/jobs' || path === '/jobs/new' || /^\/jobs\/\d+/.test(path))) ||
            (nav === 'history' && (path === '/history' || /^\/executions\//.test(path))) ||
            (nav === 'outputs' && path === '/outputs');
        a.classList.toggle('active', isActive);
    });
}

window.addEventListener('hashchange', router);


// === Scheduler Status Polling ===

async function updateSchedulerStatus() {
    try {
        const status = await API.scheduler.status();
        const el = $('#scheduler-status');
        const dot = el.querySelector('.status-dot');
        dot.className = `status-dot ${status.running ? 'green' : 'red'}`;
        el.querySelector('span:last-child').textContent =
            `Scheduler (${status.job_count} job${status.job_count !== 1 ? 's' : ''})`;
    } catch (e) {
        // ignore
    }
}


// === Dashboard View ===

let dashboardPollInterval = null;
let dashboardTab = 'history'; // 'running' or 'history'

function switchDashboardTab(tab) {
    dashboardTab = tab;
    document.querySelectorAll('.dash-tab').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.tab === tab);
    });
    document.querySelectorAll('.dash-tab-panel').forEach(panel => {
        panel.classList.toggle('active', panel.id === `dash-panel-${tab}`);
    });
}

async function renderDashboard() {
    app().innerHTML = '<div class="loading-container"><span class="spinner"></span> Loading dashboard...</div>';

    try {
        const [jobs, active, recent] = await Promise.all([
            API.jobs.list(),
            API.executions.active(),
            API.executions.recent(20),
        ]);

        // -- Summary stats --
        const totalJobs = jobs.length;
        const enabledJobs = jobs.filter(j => j.enabled).length;
        const totalRuns = recent.length;
        const failedRuns = recent.filter(e => e.status === 'failed').length;

        const statsHtml = `
            <div class="dashboard-stats">
                <div class="stat-card" onclick="navigate('/jobs')">
                    <div class="stat-value">${totalJobs}</div>
                    <div class="stat-label">Total Jobs</div>
                </div>
                <div class="stat-card">
                    <div class="stat-value">${enabledJobs}</div>
                    <div class="stat-label">Active Jobs</div>
                </div>
                <div class="stat-card">
                    <div class="stat-value">${active.length}</div>
                    <div class="stat-label">Running Now</div>
                </div>
                <div class="stat-card" onclick="navigate('/history')">
                    <div class="stat-value">${totalRuns}</div>
                    <div class="stat-label">Recent Runs</div>
                </div>
                <div class="stat-card" onclick="navigate('/history')">
                    <div class="stat-value" style="color:${failedRuns > 0 ? 'var(--danger)' : 'var(--success)'}">${failedRuns}</div>
                    <div class="stat-label">Failed</div>
                </div>
            </div>`;

        // -- Currently Running content --
        let runningContent = '';
        if (active.length > 0) {
            const activeCards = active.map(e => {
                const progress = e.total_steps > 0
                    ? Math.round((e.completed_steps / e.total_steps) * 100)
                    : 0;
                const elapsed = formatDuration(e.started_at, new Date().toISOString());
                return `
                    <div class="card active-exec-card" onclick="navigate('/executions/${e.id}')">
                        <div class="active-exec-header">
                            <span class="active-exec-dot"></span>
                            <span class="active-exec-name">${escapeHtml(e.job_name)}</span>
                            <span class="badge badge-${e.trigger}">${e.trigger}</span>
                        </div>
                        <div class="active-exec-progress">
                            <div class="progress-bar-track">
                                <div class="progress-bar-fill" style="width:${progress}%"></div>
                            </div>
                            <span class="progress-label">${e.completed_steps}/${e.total_steps} steps</span>
                        </div>
                        <div class="active-exec-meta">
                            ${e.current_step ? `<span>Running: <strong>${escapeHtml(e.current_step)}</strong></span>` : '<span>Starting...</span>'}
                            <span>${elapsed} elapsed</span>
                        </div>
                    </div>`;
            }).join('');
            runningContent = `<div class="active-grid">${activeCards}</div>`;
        } else {
            runningContent = `
                <div class="empty-state" style="padding:40px">
                    <div class="icon">&#9889;</div>
                    <h3>No jobs running</h3>
                    <p>When a job is executing, it will appear here with live progress.</p>
                </div>`;
        }

        // -- History content --
        let historyContent = '';
        if (recent.length > 0) {
            const rows = recent.map(e => `
                <tr class="clickable" onclick="navigate('/executions/${e.id}')">
                    <td>
                        <span class="status-dot ${statusDotClass(e.status)}"></span>
                        ${escapeHtml(e.job_name)}
                    </td>
                    <td><span class="badge badge-${e.trigger}">${e.trigger}</span></td>
                    <td>${e.version_number ? `<span class="badge badge-version">v${e.version_number}</span>` : '<span style="color:var(--text-muted)">-</span>'}</td>
                    <td>${formatDate(e.started_at)}</td>
                    <td>${formatTime(e.started_at)}</td>
                    <td>${formatTime(e.finished_at)}</td>
                    <td>${formatDuration(e.started_at, e.finished_at)}</td>
                    <td><span class="badge badge-${e.status}">${e.status}</span></td>
                    <td onclick="event.stopPropagation()">
                        <div class="row-actions">
                            <button class="play-btn" onclick="rerunJob(${e.job_id})" title="Run again">&#9654;</button>
                            <div class="dropdown">
                                <button class="more-btn" onclick="toggleDropdown(this)" title="More actions">&#8943;</button>
                                <div class="dropdown-menu">
                                    <button onclick="navigate('/jobs/${e.job_id}'); closeAllDropdowns()">Edit Job</button>
                                    <button onclick="openScheduleModal(${e.job_id}, '${escapeHtml(e.job_name)}'); closeAllDropdowns()">Change Schedule</button>
                                    <button class="dropdown-danger" onclick="deleteJobFromDashboard(${e.job_id}, '${escapeHtml(e.job_name)}'); closeAllDropdowns()">Delete Job</button>
                                </div>
                            </div>
                        </div>
                    </td>
                </tr>
            `).join('');
            historyContent = `
                <table class="data-table">
                    <thead>
                        <tr>
                            <th>Job</th>
                            <th>Trigger</th>
                            <th>Version</th>
                            <th>Date</th>
                            <th>Started</th>
                            <th>Ended</th>
                            <th>Duration</th>
                            <th>Status</th>
                            <th></th>
                        </tr>
                    </thead>
                    <tbody>${rows}</tbody>
                </table>`;
        } else {
            historyContent = `
                <div class="empty-state" style="padding:40px">
                    <div class="icon">&#128203;</div>
                    <h3>No history yet</h3>
                    <p>Run a job to see execution results here.</p>
                </div>`;
        }

        const runningTabActive = dashboardTab === 'running' ? 'active' : '';
        const historyTabActive = dashboardTab === 'history' ? 'active' : '';

        app().innerHTML = `
            <div class="page-header">
                <div><h2>Dashboard</h2></div>
                <div class="actions">
                    <button class="btn btn-primary" onclick="navigate('/jobs/new')">+ Create Job</button>
                </div>
            </div>
            ${statsHtml}
            <div class="card dash-tabs-card">
                <div class="dash-tabs-bar">
                    <button class="dash-tab ${runningTabActive}" data-tab="running" onclick="switchDashboardTab('running')">
                        <span class="pulse-dot-sm ${active.length > 0 ? '' : 'inactive'}"></span>
                        Running
                        ${active.length > 0 ? `<span class="tab-count">${active.length}</span>` : ''}
                    </button>
                    <button class="dash-tab ${historyTabActive}" data-tab="history" onclick="switchDashboardTab('history')">
                        History
                        ${recent.length > 0 ? `<span class="tab-count">${recent.length}</span>` : ''}
                    </button>
                </div>
                <div class="dash-tab-panel ${runningTabActive}" id="dash-panel-running">
                    ${runningContent}
                </div>
                <div class="dash-tab-panel ${historyTabActive}" id="dash-panel-history">
                    ${historyContent}
                </div>
            </div>`;

        // Auto-refresh if there are active executions
        clearInterval(dashboardPollInterval);
        if (active.length > 0) {
            dashboardPollInterval = setInterval(() => {
                if (getRoute() === '/' || getRoute() === '/dashboard') {
                    renderDashboard();
                } else {
                    clearInterval(dashboardPollInterval);
                }
            }, 3000);
        }
    } catch (e) {
        app().innerHTML = `<div class="empty-state"><h3>Error loading dashboard</h3><p>${escapeHtml(e.message)}</p></div>`;
    }
}

// === Dropdown & Schedule Modal ===

function toggleDropdown(btn) {
    const menu = btn.nextElementSibling;
    const wasOpen = menu.classList.contains('open');
    closeAllDropdowns();
    if (!wasOpen) menu.classList.add('open');
}

function closeAllDropdowns() {
    document.querySelectorAll('.dropdown-menu.open').forEach(m => m.classList.remove('open'));
}

document.addEventListener('click', (e) => {
    if (!e.target.closest('.dropdown')) closeAllDropdowns();
});

async function openScheduleModal(jobId, jobName) {
    let job;
    try {
        job = await API.jobs.get(jobId);
    } catch (e) {
        alert('Failed to load job: ' + e.message);
        return;
    }

    const cronVal = job.cron_expression || '';
    const isEnabled = job.enabled;
    const human = cronToHuman(cronVal);

    openModal(`Schedule: ${jobName}`, `
        <div class="schedule-modal">
            <div class="form-group">
                <label class="toggle-row">
                    <span>Enable Schedule</span>
                    <label class="toggle">
                        <input type="checkbox" id="sched-enabled" ${isEnabled ? 'checked' : ''}
                               onchange="onSchedToggle()">
                        <span class="toggle-slider"></span>
                    </label>
                </label>
            </div>
            <div id="sched-fields" style="${isEnabled ? '' : 'opacity:0.4;pointer-events:none'}">
                <div class="form-group">
                    <label>Cron Expression</label>
                    <input class="form-input" id="sched-cron" value="${escapeHtml(cronVal)}"
                           placeholder="* * * * *" oninput="onSchedCronInput()">
                    <div class="form-hint" id="sched-preview">${escapeHtml(human)}</div>
                    <div class="form-error" id="sched-error" style="display:none"></div>
                </div>
                <div class="cron-presets">
                    <button class="preset-btn" onclick="setSchedCron('* * * * *')">Every min</button>
                    <button class="preset-btn" onclick="setSchedCron('*/5 * * * *')">Every 5 min</button>
                    <button class="preset-btn" onclick="setSchedCron('0 * * * *')">Hourly</button>
                    <button class="preset-btn" onclick="setSchedCron('0 0 * * *')">Daily</button>
                    <button class="preset-btn" onclick="setSchedCron('0 0 * * 1')">Weekly</button>
                    <button class="preset-btn" onclick="setSchedCron('0 0 1 * *')">Monthly</button>
                </div>
            </div>
            <div class="modal-actions">
                <button class="btn" onclick="closeModal()">Cancel</button>
                <button class="btn btn-primary" onclick="saveSchedule(${jobId})">Save Schedule</button>
            </div>
        </div>
    `);
}

function onSchedToggle() {
    const enabled = document.getElementById('sched-enabled').checked;
    const fields = document.getElementById('sched-fields');
    fields.style.opacity = enabled ? '1' : '0.4';
    fields.style.pointerEvents = enabled ? 'auto' : 'none';
}

function onSchedCronInput() {
    const val = document.getElementById('sched-cron').value;
    const preview = document.getElementById('sched-preview');
    const errorEl = document.getElementById('sched-error');
    const error = validateCron(val);
    preview.textContent = cronToHuman(val);
    if (error) {
        errorEl.textContent = error;
        errorEl.style.display = 'block';
    } else {
        errorEl.style.display = 'none';
    }
}

function setSchedCron(val) {
    document.getElementById('sched-cron').value = val;
    onSchedCronInput();
}

async function saveSchedule(jobId) {
    const enabled = document.getElementById('sched-enabled').checked;
    const cron = document.getElementById('sched-cron').value;

    if (enabled) {
        const error = validateCron(cron);
        if (error) {
            alert('Invalid cron expression: ' + error);
            return;
        }
    }

    try {
        await API.jobs.update(jobId, {
            enabled,
            cron_expression: cron,
        });
        closeModal();
        updateSchedulerStatus();
        renderDashboard();
    } catch (e) {
        alert('Failed to save: ' + e.message);
    }
}

async function deleteJobFromDashboard(jobId, jobName) {
    if (!confirm(`Delete "${jobName}" and all its steps and history?`)) return;
    try {
        await API.jobs.delete(jobId);
        updateSchedulerStatus();
        renderDashboard();
    } catch (e) {
        alert('Failed to delete job: ' + e.message);
    }
}

async function rerunJob(jobId) {
    try {
        const result = await API.jobs.run(jobId);
        dashboardTab = 'running';
        renderDashboard();
    } catch (e) {
        alert('Failed to run job: ' + e.message);
    }
}

async function toggleJobEnabled(jobId, enabled) {
    try {
        await API.jobs.update(jobId, { enabled });
        updateSchedulerStatus();
    } catch (e) {
        alert('Failed to update job: ' + e.message);
        renderDashboard();
    }
}


// === Jobs List View ===

async function renderJobsList() {
    app().innerHTML = '<div class="loading-container"><span class="spinner"></span> Loading jobs...</div>';

    try {
        const jobs = await API.jobs.list();

        if (jobs.length === 0) {
            app().innerHTML = `
                <div class="page-header">
                    <div><h2>Jobs</h2></div>
                    <div class="actions">
                        <button class="btn btn-primary" onclick="navigate('/jobs/new')">+ Create Job</button>
                    </div>
                </div>
                <div class="empty-state">
                    <div class="icon">&#128197;</div>
                    <h3>No jobs yet</h3>
                    <p>Create your first cron job to get started.</p>
                    <button class="btn btn-primary" onclick="navigate('/jobs/new')">+ Create Job</button>
                </div>`;
            return;
        }

        const cards = jobs.map(j => {
            const lastStatus = j.last_execution?.status;
            const dotClass = statusDotClass(lastStatus);
            const cronHuman = cronToHuman(j.cron_expression);
            const nextRun = j.next_run ? formatDateTime(j.next_run) : 'Not scheduled';

            return `
                <div class="card job-card" onclick="navigate('/jobs/${j.id}')">
                    <div class="job-card-title">${escapeHtml(j.name)}</div>
                    <div class="job-card-cron" title="${escapeHtml(j.cron_expression)}">${escapeHtml(cronHuman)}</div>
                    <div class="job-card-meta">
                        <div class="left">
                            <span class="job-card-status">
                                <span class="status-dot ${dotClass}"></span>
                                ${lastStatus ? lastStatus : 'Never run'}
                            </span>
                            <span>${j.step_count} step${j.step_count !== 1 ? 's' : ''}</span>
                        </div>
                        <span title="Next run">${j.enabled ? nextRun : 'Disabled'}</span>
                    </div>
                    <label class="toggle" onclick="event.stopPropagation()">
                        <input type="checkbox" ${j.enabled ? 'checked' : ''}
                               onchange="toggleJobEnabled(${j.id}, this.checked)">
                        <span class="toggle-slider"></span>
                    </label>
                </div>`;
        }).join('');

        app().innerHTML = `
            <div class="page-header">
                <div><h2>Jobs</h2></div>
                <div class="actions">
                    <button class="btn btn-primary" onclick="navigate('/jobs/new')">+ Create Job</button>
                </div>
            </div>
            <div class="jobs-grid">${cards}</div>`;
    } catch (e) {
        app().innerHTML = `<div class="empty-state"><h3>Error loading jobs</h3><p>${escapeHtml(e.message)}</p></div>`;
    }
}


// === Global History View ===

async function renderGlobalHistory() {
    app().innerHTML = '<div class="loading-container"><span class="spinner"></span> Loading history...</div>';

    try {
        const recent = await API.executions.recent(50);

        if (recent.length === 0) {
            app().innerHTML = `
                <div class="page-header">
                    <div><h2>Execution History</h2></div>
                </div>
                <div class="empty-state">
                    <div class="icon">&#128203;</div>
                    <h3>No execution history</h3>
                    <p>Run a job to see results here.</p>
                </div>`;
            return;
        }

        const rows = recent.map(e => `
            <tr class="clickable" onclick="navigate('/executions/${e.id}')">
                <td>
                    <span class="status-dot ${statusDotClass(e.status)}"></span>
                    ${escapeHtml(e.job_name)}
                </td>
                <td><span class="badge badge-${e.trigger}">${e.trigger}</span></td>
                <td>${e.version_number ? `<span class="badge badge-version">v${e.version_number}</span>` : '<span style="color:var(--text-muted)">-</span>'}</td>
                <td>${formatDateTime(e.started_at)}</td>
                <td>${formatDuration(e.started_at, e.finished_at)}</td>
                <td><span class="badge badge-${e.status}">${e.status}</span></td>
            </tr>
        `).join('');

        app().innerHTML = `
            <div class="page-header">
                <div><h2>Execution History</h2></div>
            </div>
            <div class="card">
                <table class="data-table">
                    <thead>
                        <tr>
                            <th>Job</th>
                            <th>Trigger</th>
                            <th>Version</th>
                            <th>Started</th>
                            <th>Duration</th>
                            <th>Status</th>
                        </tr>
                    </thead>
                    <tbody>${rows}</tbody>
                </table>
            </div>`;
    } catch (e) {
        app().innerHTML = `<div class="empty-state"><h3>Error</h3><p>${escapeHtml(e.message)}</p></div>`;
    }
}


// === Job Editor View ===

let currentSteps = [];

async function renderJobEditor(jobId) {
    app().innerHTML = '<div class="loading-container"><span class="spinner"></span> Loading...</div>';

    let job = null;
    let steps = [];
    let versions = [];

    if (jobId) {
        try {
            [job, steps, versions] = await Promise.all([
                API.jobs.get(jobId),
                API.steps.list(jobId),
                API.versions.list(jobId),
            ]);
        } catch (e) {
            app().innerHTML = `<div class="empty-state"><h3>Job not found</h3></div>`;
            return;
        }
    }

    currentSteps = steps;

    const isNew = !job;
    const title = isNew ? 'Create Job' : `Edit: ${escapeHtml(job.name)}`;
    const cronVal = job ? job.cron_expression : '0 * * * *';
    const cronError = validateCron(cronVal);
    const cronHuman = cronToHuman(cronVal);

    const versionBadge = (!isNew && job.current_version_number)
        ? `<span class="badge badge-version">v${job.current_version_number}</span>`
        : '';

    // Build versions section
    let versionsHtml = '';
    if (!isNew && versions.length > 0) {
        const versionRows = versions.map(v => `
            <tr>
                <td>
                    <span class="badge badge-version">v${v.version_number}</span>
                    ${v.is_current ? '<span class="badge badge-completed" style="margin-left:4px;font-size:9px">CURRENT</span>' : ''}
                </td>
                <td style="color:var(--text-secondary)">${escapeHtml(v.description || '-')}</td>
                <td>${formatDateTime(v.created_at)}</td>
                <td>${v.step_count} step${v.step_count !== 1 ? 's' : ''}</td>
                <td onclick="event.stopPropagation()">
                    <div class="row-actions">
                        <button class="btn btn-sm" onclick="viewVersion(${v.id})" title="View steps">View</button>
                        <button class="btn btn-sm btn-success" onclick="runVersion(${v.id}, ${v.version_number})" title="Run this version">Run</button>
                        ${!v.is_current ? `<button class="btn btn-sm" onclick="restoreVersion(${v.id}, ${v.version_number}, ${jobId})" title="Restore this version">Restore</button>` : ''}
                    </div>
                </td>
            </tr>
        `).join('');

        versionsHtml = `
        <div class="card mt-4">
            <div class="card-header">
                <h2>Versions (${versions.length})</h2>
            </div>
            <table class="data-table">
                <thead>
                    <tr>
                        <th>Version</th>
                        <th>Description</th>
                        <th>Created</th>
                        <th>Steps</th>
                        <th></th>
                    </tr>
                </thead>
                <tbody>${versionRows}</tbody>
            </table>
        </div>`;
    }

    // Build versions sidebar content
    let versionsSidebar = '';
    if (!isNew) {
        let versionItems = '';
        if (versions.length > 0) {
            versionItems = versions.map(v => `
                <div class="version-item ${v.is_current ? 'current' : ''}">
                    <div class="version-item-header">
                        <span class="badge badge-version">v${v.version_number}</span>
                        ${v.is_current ? '<span class="version-current-tag">current</span>' : ''}
                        <span class="version-date">${formatDateTime(v.created_at)}</span>
                    </div>
                    <div class="version-item-desc">${escapeHtml(v.description || 'No description')}</div>
                    <div class="version-item-meta">
                        <span>${v.step_count} step${v.step_count !== 1 ? 's' : ''}</span>
                        <div class="version-item-actions">
                            <button class="version-action-btn" onclick="viewVersion(${v.id})" title="View">View</button>
                            <button class="version-action-btn" onclick="runVersion(${v.id}, ${v.version_number})" title="Run">Run</button>
                            ${!v.is_current ? `<button class="version-action-btn" onclick="restoreVersion(${v.id}, ${v.version_number}, ${jobId})" title="Restore">Restore</button>` : ''}
                        </div>
                    </div>
                </div>
            `).join('');
        } else {
            versionItems = '<div class="version-empty">No versions yet. Modify steps to create one.</div>';
        }

        versionsSidebar = `
            <div class="card job-versions-card">
                <div class="card-header">
                    <h2>Versions</h2>
                    <span class="section-count">${versions.length}</span>
                </div>
                <div class="versions-list">
                    ${versionItems}
                </div>
            </div>`;
    }

    destroyCMInstances();
    app().innerHTML = `
        <div class="page-header">
            <div>
                <div class="breadcrumb"><a href="#/dashboard">Dashboard</a> / ${title}</div>
                <h2>${title} ${versionBadge}</h2>
            </div>
            <div class="actions">
                ${!isNew ? `
                    <button class="btn" onclick="navigate('/jobs/${jobId}/history')">History</button>
                    <button class="btn btn-success" onclick="runJobNow(${jobId})">Run Now</button>
                    <button class="btn btn-danger" onclick="deleteJob(${jobId})">Delete Job</button>
                ` : ''}
            </div>
        </div>

        <div class="job-editor-layout">
            <!-- Left: Config + Steps -->
            <div class="job-editor-main">
                <div class="card mb-3">
                    <div class="card-header"><h2>Job Configuration</h2></div>
                    <form id="job-form" onsubmit="saveJob(event, ${jobId})">
                        <div class="form-row">
                            <div class="form-group form-group-flex">
                                <label>Job Name</label>
                                <input class="form-input" id="job-name" value="${escapeHtml(job?.name || '')}"
                                       placeholder="e.g. Daily Report" required>
                            </div>
                        </div>
                        <div class="form-group">
                            <label>Description</label>
                            <textarea class="form-textarea form-textarea-sm" id="job-description"
                                      placeholder="What does this job do?">${escapeHtml(job?.description || '')}</textarea>
                        </div>
                        <div class="form-group">
                            <label class="toggle-row">
                                <span>Enable Scheduling</span>
                                <label class="toggle">
                                    <input type="checkbox" id="job-enabled" ${job?.enabled !== false ? 'checked' : ''}
                                           onchange="toggleScheduleSection()">
                                    <span class="toggle-slider"></span>
                                </label>
                            </label>
                        </div>
                        <div class="schedule-section" id="schedule-section" style="${job?.enabled !== false ? '' : 'display:none'}">
                            <div class="form-group">
                                <div class="cron-presets">
                                    <button type="button" class="preset-btn" onclick="setJobCron('*/5 * * * *')">5 min</button>
                                    <button type="button" class="preset-btn" onclick="setJobCron('*/15 * * * *')">15 min</button>
                                    <button type="button" class="preset-btn" onclick="setJobCron('0 * * * *')">Hourly</button>
                                    <button type="button" class="preset-btn" onclick="setJobCron('0 0 * * *')">Daily</button>
                                    <button type="button" class="preset-btn" onclick="setJobCron('0 9 * * *')">9 AM</button>
                                    <button type="button" class="preset-btn" onclick="setJobCron('0 0 * * 1')">Weekly</button>
                                    <button type="button" class="preset-btn" onclick="setJobCron('0 0 1 * *')">Monthly</button>
                                </div>
                            </div>
                            <div class="form-group">
                                <input class="form-input" id="job-cron" value="${escapeHtml(cronVal)}"
                                       placeholder="* * * * *"
                                       oninput="updateCronPreview()">
                                <div class="form-hint" id="cron-preview">${escapeHtml(cronHuman)}</div>
                                <div class="form-error" id="cron-error" style="display:${cronError ? 'block' : 'none'}">${cronError || ''}</div>
                            </div>
                        </div>
                        <div class="form-footer">
                            <div class="checkbox-group">
                                <input type="checkbox" id="job-store-outputs" ${job?.store_outputs ? 'checked' : ''}>
                                <label for="job-store-outputs">Store Outputs</label>
                            </div>
                            <button type="submit" class="btn btn-primary">Save Job</button>
                        </div>
                    </form>
                </div>

                ${!isNew ? `
                <div class="card">
                    <div class="card-header">
                        <h2>Steps (${steps.length})</h2>
                        <button class="btn btn-sm" onclick="addStep(${jobId})">+ Add Step</button>
                    </div>
                    <div id="steps-container">
                        ${renderStepsList(steps, jobId)}
                    </div>
                </div>
                ` : ''}
            </div>

            <!-- Right: Versions -->
            ${versionsSidebar ? `<div class="job-editor-side">${versionsSidebar}</div>` : ''}
        </div>
    `;

    // Initialize CodeMirror on any visible editors (steps that start expanded)
    setTimeout(() => initCodeMirrors(), 0);
}


// === Version Actions ===

async function viewVersion(versionId) {
    try {
        const version = await API.versions.get(versionId);
        const stepsHtml = version.steps.map((s, idx) => `
            <div class="version-step-item">
                <div class="version-step-header">
                    <span class="step-order">${idx + 1}</span>
                    <strong>${escapeHtml(s.name)}</strong>
                    <span class="badge badge-${s.mode}">${s.mode}</span>
                    <span style="color:var(--text-muted);font-size:12px;margin-left:auto">timeout: ${s.timeout}s</span>
                </div>
                <div class="output-block stdout" style="margin-top:8px;max-height:200px">${escapeHtml(s.script || '(empty script)')}</div>
            </div>
        `).join('');

        openModal(`Version ${version.version_number} - ${escapeHtml(version.job_name)}`, `
            <div style="margin-bottom:12px;color:var(--text-secondary);font-size:13px">
                ${escapeHtml(version.description || '')}
                <br><small style="color:var(--text-muted)">${formatDateTime(version.created_at)}</small>
            </div>
            <div class="version-steps-list">${stepsHtml}</div>
        `);
    } catch (e) {
        alert('Failed to load version: ' + e.message);
    }
}

async function runVersion(versionId, versionNumber) {
    if (!confirm(`Run version ${versionNumber}?`)) return;
    try {
        const result = await API.versions.run(versionId);
        alert(result.message);
    } catch (e) {
        alert('Failed to run version: ' + e.message);
    }
}

async function runVersionFromExec(versionId, versionNumber) {
    try {
        const result = await API.versions.run(versionId);
        alert(result.message);
        navigate('/dashboard');
    } catch (e) {
        alert('Failed to run version: ' + e.message);
    }
}

async function restoreVersion(versionId, versionNumber, jobId) {
    if (!confirm(`Restore version ${versionNumber}? This will replace the current steps with the steps from that version.`)) return;
    try {
        await API.versions.restore(versionId);
        renderJobEditor(jobId);
    } catch (e) {
        alert('Failed to restore version: ' + e.message);
    }
}

function renderStepsList(steps, jobId) {
    if (steps.length === 0) {
        return `<div class="empty-state" style="padding: 30px">
            <p>No steps yet. Add a step to define what this job does.</p>
        </div>`;
    }

    return `<div class="steps-list">${steps.map((step, idx) => {
        const showConnector = idx > 0;
        const connectorClass = step.mode === 'chained' ? 'chained' : '';
        const connectorLabel = step.mode === 'chained' ? 'chained' : 'independent';

        return `
            ${showConnector ? `
                <div class="step-connector ${connectorClass}">
                    <div class="connector-line"></div>
                    <span class="connector-label">${connectorLabel}</span>
                </div>
            ` : ''}
            <div class="step-item" data-step-id="${step.id}">
                <div class="step-header" onclick="toggleStepBody(${step.id})">
                    <span class="step-order">${idx + 1}</span>
                    <span class="step-name">${escapeHtml(step.name)}</span>
                    <span class="badge badge-${step.mode}">${step.mode}</span>
                    <div class="step-actions" onclick="event.stopPropagation()">
                        ${idx > 0 ? `<button class="move-btn" onclick="moveStep(${jobId}, ${step.id}, 'up')" title="Move up">&#9650;</button>` : ''}
                        ${idx < steps.length - 1 ? `<button class="move-btn" onclick="moveStep(${jobId}, ${step.id}, 'down')" title="Move down">&#9660;</button>` : ''}
                        <button class="btn btn-sm btn-danger" onclick="deleteStep(${jobId}, ${step.id})">Delete</button>
                    </div>
                    <span class="step-chevron" id="chevron-${step.id}">&#9654;</span>
                </div>
                <div class="step-body" id="step-body-${step.id}">
                    <div class="form-group">
                        <label>Step Name</label>
                        <input class="form-input" id="step-name-${step.id}" value="${escapeHtml(step.name)}"
                               onchange="updateStep(${jobId}, ${step.id})">
                    </div>
                    <div class="form-group">
                        <label>Mode</label>
                        <select class="form-select" id="step-mode-${step.id}" onchange="updateStep(${jobId}, ${step.id})">
                            <option value="independent" ${step.mode === 'independent' ? 'selected' : ''}>Independent</option>
                            <option value="chained" ${step.mode === 'chained' ? 'selected' : ''}>Chained to previous</option>
                        </select>
                        ${step.mode === 'chained' ? '<div class="form-hint">This step receives the previous step\'s output as INPUT_DATA</div>' : ''}
                    </div>
                    <div class="form-group">
                        <label>Timeout (seconds)</label>
                        <input class="form-input" type="number" id="step-timeout-${step.id}" value="${step.timeout || 300}"
                               min="1" max="3600" onchange="updateStep(${jobId}, ${step.id})">
                    </div>
                    <div class="form-group">
                        <label>Script (Python)</label>
                        <div class="code-editor-wrapper">
                            <div class="code-editor-container" id="editor-container-${step.id}">
                                <textarea class="code-editor-cm-init" id="editor-${step.id}" data-step-id="${step.id}">${escapeHtml(step.script || '')}</textarea>
                            </div>
                        </div>
                    </div>
                    <div class="flex gap-2">
                        <button class="btn btn-sm" onclick="saveStepScript(${jobId}, ${step.id})">Save Script</button>
                        <button class="btn btn-sm btn-success" onclick="testRunStep(${step.id})">Test Run</button>
                    </div>
                    <div id="test-result-${step.id}"></div>
                </div>
            </div>`;
    }).join('')}</div>`;
}

// === CodeMirror Instance Management ===
const cmInstances = {};

function getEditorValue(stepId) {
    if (cmInstances[stepId]) {
        return cmInstances[stepId].getValue();
    }
    const ta = $(`#editor-${stepId}`);
    return ta ? ta.value : '';
}

function initCodeMirrors() {
    document.querySelectorAll('textarea.code-editor-cm-init').forEach(textarea => {
        const stepId = textarea.dataset.stepId;
        if (cmInstances[stepId]) return; // already initialized
        const cm = CodeMirror.fromTextArea(textarea, {
            mode: 'python',
            theme: 'cron-dark',
            lineNumbers: true,
            indentUnit: 4,
            tabSize: 4,
            indentWithTabs: false,
            extraKeys: {
                Tab: (cm) => cm.replaceSelection('    ', 'end'),
                'Shift-Tab': (cm) => cm.execCommand('indentLess')
            },
            lineWrapping: false,
            viewportMargin: Infinity,
            placeholder: '# Write your Python code here...'
        });
        cm.setSize(null, null); // auto-size, CSS controls min/max
        cmInstances[stepId] = cm;
    });
}

// Clean up CM instances when navigating away
function destroyCMInstances() {
    for (const id of Object.keys(cmInstances)) {
        delete cmInstances[id];
    }
}

// Legacy stubs (no longer needed but kept in case referenced elsewhere)
function generateLineNumbers() { return ''; }
function onEditorInput() {}
function syncEditorScroll() {}
function handleEditorKeydown() {}

function toggleStepBody(stepId) {
    const body = $(`#step-body-${stepId}`);
    const chevron = $(`#chevron-${stepId}`);
    if (body) {
        body.classList.toggle('open');
        chevron?.classList.toggle('open');
        // Initialize CodeMirror if opening for the first time, then refresh
        if (body.classList.contains('open')) {
            setTimeout(() => {
                initCodeMirrors();
                if (cmInstances[stepId]) {
                    cmInstances[stepId].refresh();
                }
            }, 50);
        }
    }
}

function toggleScheduleSection() {
    const enabled = $('#job-enabled').checked;
    const section = $('#schedule-section');
    if (enabled) {
        section.style.display = '';
    } else {
        section.style.display = 'none';
    }
}

function setJobCron(val) {
    const input = $('#job-cron');
    if (input) {
        input.value = val;
        updateCronPreview();
    }
}

function updateCronPreview() {
    const cronInput = $('#job-cron');
    const preview = $('#cron-preview');
    const errorEl = $('#cron-error');
    if (!cronInput) return;

    const val = cronInput.value;
    const error = validateCron(val);
    const human = cronToHuman(val);

    preview.textContent = human;
    if (error) {
        errorEl.textContent = error;
        errorEl.style.display = 'block';
    } else {
        errorEl.style.display = 'none';
    }
}

async function saveJob(event, jobId) {
    event.preventDefault();

    const enabled = $('#job-enabled').checked;
    const cronInput = $('#job-cron');
    const cronValue = cronInput ? cronInput.value : '0 * * * *';

    if (enabled) {
        const cronError = validateCron(cronValue);
        if (cronError) {
            alert('Invalid cron expression: ' + cronError);
            return;
        }
    }

    const data = {
        name: $('#job-name').value,
        description: $('#job-description').value,
        cron_expression: enabled ? cronValue : '0 * * * *',
        enabled: enabled,
        store_outputs: $('#job-store-outputs').checked,
    };

    try {
        if (jobId) {
            await API.jobs.update(jobId, data);
            updateSchedulerStatus();
            renderJobEditor(jobId);
        } else {
            const newJob = await API.jobs.create(data);
            updateSchedulerStatus();
            navigate(`/jobs/${newJob.id}`);
        }
    } catch (e) {
        alert('Failed to save job: ' + e.message);
    }
}

async function deleteJob(jobId) {
    if (!confirm('Are you sure you want to delete this job? All steps and execution history will be lost.')) return;
    try {
        await API.jobs.delete(jobId);
        updateSchedulerStatus();
        navigate('/dashboard');
    } catch (e) {
        alert('Failed to delete job: ' + e.message);
    }
}

async function runJobNow(jobId) {
    try {
        const result = await API.jobs.run(jobId);
        alert(result.message);
    } catch (e) {
        alert('Failed to run job: ' + e.message);
    }
}

function addStep(jobId) {
    openModal('New Step', `
        <div class="add-step-modal">
            <div class="form-group">
                <label>Step Name</label>
                <input class="form-input" id="new-step-name" placeholder="e.g. Scrape Data, Parse Results..." autofocus
                       onkeydown="if(event.key==='Enter'){event.preventDefault();submitNewStep(${jobId})}">
            </div>
            <div class="modal-actions">
                <button class="btn" onclick="closeModal()">Cancel</button>
                <button class="btn btn-primary" onclick="submitNewStep(${jobId})">Add Step</button>
            </div>
        </div>
    `);
    setTimeout(() => $('#new-step-name')?.focus(), 100);
}

async function submitNewStep(jobId) {
    const input = $('#new-step-name');
    const name = input?.value.trim();
    if (!name) {
        input.style.borderColor = 'var(--danger)';
        return;
    }

    const nextOrder = currentSteps.length;
    try {
        await API.steps.create(jobId, { name, order: nextOrder, script: '', mode: 'independent' });
        closeModal();
        renderJobEditor(jobId);
    } catch (e) {
        closeModal();
        openModal('Error', `<p style="color:var(--danger)">${escapeHtml(e.message)}</p>`);
    }
}

async function updateStep(jobId, stepId) {
    const name = $(`#step-name-${stepId}`)?.value;
    const mode = $(`#step-mode-${stepId}`)?.value;
    const timeout = parseInt($(`#step-timeout-${stepId}`)?.value) || 300;

    try {
        await API.steps.update(jobId, stepId, { name, mode, timeout });
    } catch (e) {
        alert('Failed to update step: ' + e.message);
    }
}

async function saveStepScript(jobId, stepId) {
    const script = getEditorValue(stepId);
    try {
        await API.steps.update(jobId, stepId, { script });
        alert('Script saved!');
    } catch (e) {
        alert('Failed to save script: ' + e.message);
    }
}

async function deleteStep(jobId, stepId) {
    if (!confirm('Delete this step?')) return;
    try {
        await API.steps.delete(jobId, stepId);
        renderJobEditor(jobId);
    } catch (e) {
        alert('Failed to delete step: ' + e.message);
    }
}

async function moveStep(jobId, stepId, direction) {
    const idx = currentSteps.findIndex(s => s.id === stepId);
    if (idx < 0) return;

    const newSteps = [...currentSteps];
    const swapIdx = direction === 'up' ? idx - 1 : idx + 1;
    if (swapIdx < 0 || swapIdx >= newSteps.length) return;

    [newSteps[idx], newSteps[swapIdx]] = [newSteps[swapIdx], newSteps[idx]];
    const ids = newSteps.map(s => s.id);

    try {
        await API.steps.reorder(jobId, ids);
        renderJobEditor(jobId);
    } catch (e) {
        alert('Failed to reorder: ' + e.message);
    }
}

async function testRunStep(stepId) {
    const script = getEditorValue(stepId);
    const resultDiv = $(`#test-result-${stepId}`);
    if (!resultDiv) return;

    resultDiv.innerHTML = '<div class="loading-container"><span class="spinner"></span> Running...</div>';

    try {
        const result = await API.testRun({ script, timeout: 30 });
        const cls = result.success ? 'success' : 'error';
        resultDiv.innerHTML = `
            <div class="test-result ${cls}">
                ${result.stdout ? `<div class="output-label">stdout</div><div class="output-block stdout">${escapeHtml(result.stdout)}</div>` : ''}
                ${result.stderr ? `<div class="output-label">stderr</div><div class="output-block stderr">${escapeHtml(result.stderr)}</div>` : ''}
                ${result.return_value ? `<div class="output-label">Return Value</div><div class="output-block stdout">${escapeHtml(result.return_value)}</div>` : ''}
                ${!result.stdout && !result.stderr && !result.return_value ? '<div style="color: var(--text-muted); font-size: 13px">No output</div>' : ''}
            </div>`;
    } catch (e) {
        resultDiv.innerHTML = `<div class="test-result error"><div class="output-block stderr">${escapeHtml(e.message)}</div></div>`;
    }
}


// === Execution History View ===

async function renderExecutionHistory(jobId) {
    app().innerHTML = '<div class="loading-container"><span class="spinner"></span> Loading history...</div>';

    try {
        const [job, executions] = await Promise.all([API.jobs.get(jobId), API.executions.list(jobId)]);

        if (executions.length === 0) {
            app().innerHTML = `
                <div class="page-header">
                    <div>
                        <div class="breadcrumb"><a href="#/dashboard">Dashboard</a> / <a href="#/jobs/${jobId}">${escapeHtml(job.name)}</a> / History</div>
                        <h2>Execution History</h2>
                    </div>
                    <div class="actions">
                        <button class="btn btn-success" onclick="runJobNow(${jobId})">Run Now</button>
                    </div>
                </div>
                <div class="empty-state">
                    <div class="icon">&#128203;</div>
                    <h3>No executions yet</h3>
                    <p>Run the job manually or wait for the cron schedule.</p>
                </div>`;
            return;
        }

        const rows = executions.map(e => `
            <tr class="clickable" onclick="navigate('/executions/${e.id}')">
                <td>${formatDateTime(e.started_at)}</td>
                <td><span class="badge badge-${e.trigger}">${e.trigger}</span></td>
                <td>${e.version_number ? `<span class="badge badge-version">v${e.version_number}</span>` : '<span style="color:var(--text-muted)">-</span>'}</td>
                <td>${formatDuration(e.started_at, e.finished_at)}</td>
                <td><span class="badge badge-${e.status}">${e.status}</span></td>
            </tr>
        `).join('');

        app().innerHTML = `
            <div class="page-header">
                <div>
                    <div class="breadcrumb"><a href="#/dashboard">Dashboard</a> / <a href="#/jobs/${jobId}">${escapeHtml(job.name)}</a> / History</div>
                    <h2>Execution History</h2>
                </div>
                <div class="actions">
                    <button class="btn btn-success" onclick="runJobNow(${jobId})">Run Now</button>
                </div>
            </div>
            <div class="card">
                <table class="data-table">
                    <thead>
                        <tr>
                            <th>Started</th>
                            <th>Trigger</th>
                            <th>Version</th>
                            <th>Duration</th>
                            <th>Status</th>
                        </tr>
                    </thead>
                    <tbody>${rows}</tbody>
                </table>
            </div>`;
    } catch (e) {
        app().innerHTML = `<div class="empty-state"><h3>Error</h3><p>${escapeHtml(e.message)}</p></div>`;
    }
}


// === Execution Detail View ===

async function renderExecutionDetail(executionId) {
    app().innerHTML = '<div class="loading-container"><span class="spinner"></span> Loading execution...</div>';

    try {
        const execution = await API.executions.get(executionId);

        const stepTimeline = execution.step_results.map((sr, idx) => `
            <div class="timeline-step">
                <div class="timeline-dot ${sr.status}"></div>
                <div class="timeline-content">
                    <div class="timeline-content-header" onclick="toggleTimelineBody('timeline-body-${sr.id}')">
                        <div class="flex items-center gap-3">
                            <strong>${escapeHtml(sr.step_name)}</strong>
                            <span class="badge badge-${sr.status}">${sr.status}</span>
                        </div>
                        <span style="color: var(--text-muted); font-size: 12px">
                            ${formatDuration(sr.started_at, sr.finished_at)}
                        </span>
                    </div>
                    <div class="timeline-content-body" id="timeline-body-${sr.id}">
                        ${sr.input_data ? `
                            <div class="output-label">Input Data (from previous step)</div>
                            <div class="output-block stdout">${escapeHtml(sr.input_data)}</div>
                        ` : ''}
                        ${sr.stdout ? `
                            <div class="output-label">stdout</div>
                            <div class="output-block stdout">${escapeHtml(sr.stdout)}</div>
                        ` : ''}
                        ${sr.stderr ? `
                            <div class="output-label">stderr</div>
                            <div class="output-block stderr">${escapeHtml(sr.stderr)}</div>
                        ` : ''}
                        ${sr.return_value ? `
                            <div class="output-label">Return Value</div>
                            <div class="output-block stdout">${escapeHtml(sr.return_value)}</div>
                        ` : ''}
                        ${!sr.stdout && !sr.stderr && !sr.return_value && !sr.input_data ?
                            '<div style="color: var(--text-muted); font-size: 13px; padding: 8px 0">No output captured</div>' : ''}
                    </div>
                </div>
            </div>
        `).join('');

        const versionLabel = execution.version_number
            ? `<span class="badge badge-version">v${execution.version_number}</span>`
            : '';

        // Build run buttons based on version info
        let runButtons = '';
        if (execution.version_id) {
            runButtons = `
                <button class="btn btn-success" onclick="runVersionFromExec(${execution.version_id}, ${execution.version_number})">Run This Version</button>
                <button class="btn" onclick="rerunJob(${execution.job_id})">Run Latest</button>
            `;
        } else {
            runButtons = `<button class="btn btn-success" onclick="rerunJob(${execution.job_id})">Run Again</button>`;
        }

        app().innerHTML = `
            <div class="page-header">
                <div>
                    <div class="breadcrumb">
                        <a href="#/dashboard">Dashboard</a> /
                        <a href="#/jobs/${execution.job_id}">${escapeHtml(execution.job_name)}</a> /
                        <a href="#/jobs/${execution.job_id}/history">History</a> /
                        Execution #${execution.id}
                    </div>
                    <h2>Execution #${execution.id} ${versionLabel}</h2>
                </div>
                <div class="actions">
                    <button class="btn" onclick="navigate('/jobs/${execution.job_id}')">Edit Job</button>
                    ${runButtons}
                </div>
            </div>

            <div class="card mb-3">
                <div class="flex gap-4 items-center" style="flex-wrap: wrap">
                    <div>
                        <span style="color: var(--text-muted); font-size: 12px">Status</span><br>
                        <span class="badge badge-${execution.status}">${execution.status}</span>
                    </div>
                    <div>
                        <span style="color: var(--text-muted); font-size: 12px">Trigger</span><br>
                        <span class="badge badge-${execution.trigger}">${execution.trigger}</span>
                    </div>
                    ${execution.version_number ? `
                    <div>
                        <span style="color: var(--text-muted); font-size: 12px">Version</span><br>
                        <span class="badge badge-version">v${execution.version_number}</span>
                    </div>
                    ` : ''}
                    <div>
                        <span style="color: var(--text-muted); font-size: 12px">Started</span><br>
                        ${formatDateTime(execution.started_at)}
                    </div>
                    <div>
                        <span style="color: var(--text-muted); font-size: 12px">Duration</span><br>
                        ${formatDuration(execution.started_at, execution.finished_at)}
                    </div>
                    <div>
                        <span style="color: var(--text-muted); font-size: 12px">Steps</span><br>
                        ${execution.step_results.length}
                    </div>
                </div>
            </div>

            <div class="card">
                <div class="card-header"><h2>Step Results</h2></div>
                <div class="timeline">${stepTimeline}</div>
            </div>`;
    } catch (e) {
        app().innerHTML = `<div class="empty-state"><h3>Error</h3><p>${escapeHtml(e.message)}</p></div>`;
    }
}

function toggleTimelineBody(id) {
    const el = $(`#${id}`);
    if (el) el.classList.toggle('open');
}


// === Outputs View ===

async function renderOutputs() {
    app().innerHTML = '<div class="loading-container"><span class="spinner"></span> Loading outputs...</div>';

    try {
        const outputs = await API.outputs.list();

        if (outputs.length === 0) {
            app().innerHTML = `
                <div class="page-header">
                    <div><h2>Stored Outputs</h2></div>
                </div>
                <div class="empty-state">
                    <div class="icon">&#128230;</div>
                    <h3>No stored outputs</h3>
                    <p>Enable "Store Outputs" on a job to save execution results to disk.</p>
                </div>`;
            return;
        }

        const items = outputs.map(o => `
            <div class="output-item">
                <div class="output-info">
                    <span class="output-name">${escapeHtml(o.filename)}</span>
                    <span class="output-meta">${formatDateTime(o.modified_at)} &middot; ${formatSize(o.size)}</span>
                </div>
                <div class="output-actions">
                    <button class="btn btn-sm" onclick="previewOutput('${escapeHtml(o.filename)}')">Preview</button>
                    <a class="btn btn-sm" href="${API.outputs.get(o.filename)}" download>Download</a>
                </div>
            </div>
        `).join('');

        app().innerHTML = `
            <div class="page-header">
                <div><h2>Stored Outputs</h2></div>
            </div>
            <div class="outputs-list">${items}</div>`;
    } catch (e) {
        app().innerHTML = `<div class="empty-state"><h3>Error</h3><p>${escapeHtml(e.message)}</p></div>`;
    }
}

async function previewOutput(filename) {
    try {
        const res = await fetch(API.outputs.get(filename));
        const data = await res.json();
        const formatted = JSON.stringify(data, null, 2);
        openModal(filename, `<div class="output-block stdout" style="max-height: 60vh">${escapeHtml(formatted)}</div>`);
    } catch (e) {
        alert('Failed to load output: ' + e.message);
    }
}


// === Init ===

document.addEventListener('DOMContentLoaded', () => {
    router();
    updateSchedulerStatus();
    setInterval(updateSchedulerStatus, 15000);
});
