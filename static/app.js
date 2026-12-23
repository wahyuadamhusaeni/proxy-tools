'use strict';

const byId = id => document.getElementById(id);
const filters = byId('filters');
const formatNumber = new Intl.NumberFormat('id-ID');
const formatDate = new Intl.DateTimeFormat('id-ID', { dateStyle: 'short', timeStyle: 'short' });
const statusNames = { active: 'Aktif', pending: 'Belum diperiksa', failed: 'Gagal' };
let page = 1;
let matches = 0;
let statusFilter = '';
let checkTarget = '';
let busy = false;
let enabledPoolMembers = 0;
let readyPoolMembers = [];
let requestVersion = 0;
let rowSignature = '';
let searchTimer;
let view = 'collection';
let toastTimer;
const regions = new Intl.DisplayNames(['id'], { type: 'region' });
const collectionSubtitle = byId('subtitle').textContent;
let lastJob = '';
let lastRefresh = 0;
let dismissedJob = null;

function filterParams() {
  const params = new URLSearchParams(new FormData(filters));
  if (statusFilter) params.set('status', statusFilter);
  if (view === 'reports') {
    params.set('status', 'reported');
    if (statusFilter) params.set('local', statusFilter);
  }
  if (view === 'favorites') params.set('favorite', '1');
  return params;
}

function notice(message, error = false) {
  const node = byId('notice');
  node.textContent = message;
  node.dataset.error = error;
  node.hidden = !message;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.hidden = true; }, error ? 7500 : 3200);
}

async function api(url, body) {
  const options = body === undefined ? { cache: 'no-store' } : {
    method: 'POST',
    headers: body instanceof FormData ? { 'X-Proxy-Tools': '1' } :
      { 'Content-Type': 'application/json', 'X-Proxy-Tools': '1' },
    body: body instanceof FormData ? body : JSON.stringify(body),
  };
  const response = await fetch(url, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `Permintaan gagal (HTTP ${response.status}).`);
  return data;
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const use = document.createElementNS(svg.namespaceURI, 'use');
  use.setAttribute('href', '/static/icons.svg#' + name);
  svg.classList.add('icon');
  svg.setAttribute('aria-hidden', 'true');
  svg.append(use);
  return svg;
}

function action(label, symbol, onClick) {
  const button = element('button', 'square');
  button.setAttribute('aria-label', label);
  button.title = label;
  button.append(icon(symbol));
  button.addEventListener('click', onClick);
  return button;
}

async function copyUrl(url) {
  try {
    await navigator.clipboard.writeText(url);
    notice('Alamat lengkap disalin.');
  } catch {
    notice('Akses clipboard tidak tersedia.', true);
  }
}

function details(item) {
  byId('detail-url').textContent = item.url;
  const fields = byId('detail-fields');
  fields.replaceChildren();
  const info = [
    ['Hasil lokal', statusNames[item.local_status || item.status]],
    [item.status === 'reported' ? 'Latensi penyedia' : 'Latensi lokal', item.latency_ms == null ? null : formatNumber.format(item.latency_ms) + ' ms'],
    ['Latensi penyedia', item.provider_latency_ms == null ? null : formatNumber.format(item.provider_latency_ms) + ' ms'],
    ['Penyedia', item.provider], ['Laporan cocok', item.reports],
    ['Negara', item.country && regions.of(item.country)], ['IP keluar', item.exit_ip],
    ['Uptime penyedia', item.uptime == null ? null : formatNumber.format(item.uptime) + '%'],
    [item.status === 'reported' ? (item.time_kind === 'publication' ? 'Waktu publikasi' : 'Uji penyedia') : 'Uji lokal', item.checked_at && formatDate.format(new Date(item.checked_at))],
    [item.time_kind === 'publication' ? 'Waktu publikasi' : 'Uji penyedia', item.provider_checked_at && formatDate.format(new Date(item.provider_checked_at))],
    ['Sumber', item.sources], ['Ditambahkan', formatDate.format(new Date(item.added_at))], ['Keterangan', item.error],
  ];
  for (const [label, value] of info) {
    if (value != null) fields.append(element('dt', '', label), element('dd', '', value));
  }
  byId('detail-copy').onclick = async () => {
    await copyUrl(item.url);
    byId('detail-dialog').close();
  };
  byId('detail-check').disabled = busy;
  byId('detail-check').onclick = () => {
    byId('detail-dialog').close();
    openChecker(item.url);
  };
  byId('detail-dialog').showModal();
}

function renderRows(rows, total) {
  const signature = JSON.stringify(rows) + total + view;
  if (signature === rowSignature) return;
  rowSignature = signature;
  const content = document.createDocumentFragment();
  for (const item of rows) {
    const row = document.createElement('tr');
    const star = action(item.favorite ? 'Hapus dari favorit' : 'Simpan ke favorit', 'star', async () => {
      star.disabled = true;
      try {
        await api('/api/favorite', { url: item.url, favorite: !item.favorite });
        await refresh();
      } catch (error) {
        notice(error.message, true);
      } finally {
        star.disabled = false;
      }
    });
    star.classList.toggle('saved', Boolean(item.favorite));
    row.insertCell().append(star);
    const address = element('div', 'address');
    address.append(element('span', 'mono', item.url.split('://')[1]), action('Salin ' + item.url, 'copy', () => copyUrl(item.url)));
    row.insertCell().append(address);
    row.insertCell().append(element('span', 'protocol ' + item.protocol, item.protocol.toUpperCase()));
    const state = row.insertCell();
    if (item.provider) {
      state.textContent = item.country ? regions.of(item.country) : '—';
      if (item.local_status !== 'pending') {
        const label = statusNames[item.local_status] + ' lokal';
        const result = element('button', 'badge local-result ' + item.local_status, label);
        result.title = 'Buka hasil pengujian lokal terakhir';
        result.onclick = async () => {
          if (item.provider_checked_at) return details(item);
          try {
            const data = await api('/api/proxies?url=' + encodeURIComponent(item.url));
            details(data.rows[0]);
          } catch (error) {
            notice(error.message, true);
          }
        };
        state.append(result);
      }
    } else {
      const badge = element('button', 'badge ' + item.status, statusNames[item.status]);
      badge.title = item.error || 'Detail proxy';
      badge.onclick = () => details(item);
      state.append(badge);
    }
    const speed = row.insertCell();
    if (item.latency_ms == null) speed.textContent = '—';
    else {
      const ms = item.latency_ms;
      const grade = ms < 500 ? 'high' : ms < 2000 ? 'medium' : 'low';
      const latency = element('span', 'latency ' + grade);
      latency.append(icon('signal-' + grade), formatNumber.format(ms) + ' ms');
      speed.append(latency);
    }
    row.insertCell().textContent = item.provider ? (item.uptime == null ? '—' : formatNumber.format(item.uptime) + '%') : item.exit_ip || '—';
    const origins = item.sources.split(', ');
    const source = row.insertCell();
    source.textContent = item.provider || origins[0];
    if (!item.provider && origins.length > 1) source.append(element('small', '', '+' + (origins.length - 1)));
    source.title = item.provider || item.sources;
    const time = row.insertCell();
    time.textContent = item.checked_at ? formatDate.format(new Date(item.checked_at)) : '—';
    if (item.status === 'reported' && item.time_kind === 'publication') time.append(element('small', '', 'Terbit'));
    const check = action('Periksa ' + item.url, 'activity', () => openChecker(item.url));
    check.dataset.check = item.url;
    row.insertCell().append(check, action('Detail ' + item.url, 'ellipsis', () => details(item)));
    content.append(row);
  }
  if (!rows.length) {
    const row = document.createElement('tr');
    const cell = row.insertCell();
    cell.colSpan = 9;
    cell.className = 'empty';
    if (!total) cell.textContent = 'Ambil dari sumber atau impor daftar untuk memulai.';
    else if (view === 'favorites' && byId('fav-count').textContent === '0') cell.textContent = 'Klik bintang di samping alamat untuk menyimpannya di sini.';
    else if (view === 'reports' && statusFilter === 'active') cell.textContent = 'Tidak ada hasil aktif dari uji lokal 24 jam terakhir yang cocok dengan filter.';
    else if (view === 'reports') cell.textContent = 'Belum ada laporan yang cocok. Perbarui laporan atau ubah filter.';
    else cell.textContent = 'Tidak ada proxy yang cocok dengan filter ini.';
    content.append(row);
  }
  byId('results').replaceChildren(content);
}

function renderJob(job) {
  lastJob = JSON.stringify(job);
  byId('job').dataset.jobId = job.id;
  busy = ['running', 'stopping'].includes(job.status);
  byId('pool-check').disabled = busy || !enabledPoolMembers;
  byId('job').hidden = job.status === 'idle' || dismissedJob === job.id;
  byId('job-dismiss').hidden = busy;
  byId('job-progress').hidden = !busy;
  byId('sync').disabled = busy;
  byId('detail-check').disabled = busy;
  byId('job-stop').hidden = !busy;
  byId('job-stop').disabled = job.status === 'stopping';
  byId('check-filtered').disabled = busy || !matches || ['active', 'failed'].includes(statusFilter);
  document.querySelectorAll('[data-check], [data-dialog="source-dialog"]').forEach(button => {
    button.disabled = busy;
  });
  const labels = {
    running: job.kind === 'check' ? 'Memeriksa proxy' : 'Mengambil daftar proxy',
    stopping: 'Menghentikan proses', stopped: 'Proses dihentikan', error: 'Proses gagal',
    finished: job.kind === 'check' ? 'Pemeriksaan selesai' : 'Pengambilan selesai',
  };
  if (job.kind === 'reports') {
    labels.running = 'Mencocokkan laporan';
    labels.finished = 'Pencocokan selesai';
  }
  if (job.kind === 'pool-check') {
    labels.running = 'Memeriksa proxy pool';
    labels.finished = 'Pemeriksaan pool selesai';
    labels.stopped = 'Pemeriksaan pool dihentikan';
  }
  byId('job-title').textContent = (job.automatic ? 'Otomatis · ' : '') + (labels[job.status] || '');
  const checking = ['check', 'pool-check'].includes(job.kind);
  const summary = checking ? `${formatNumber.format(job.active)} aktif` : `${formatNumber.format(job.added)} baru`;
  const unit = checking ? 'proxy' : 'daftar';
  byId('job-count').textContent = `${formatNumber.format(job.done)} / ${formatNumber.format(job.total)} ${unit} · ${summary}`;
  if (job.kind === 'reports') byId('job-count').textContent = job.done + ' / ' + job.total + ' penyedia';
  const progress = byId('job-progress');
  progress.max = job.total || 1;
  progress.value = job.done;
  const errors = byId('job-errors');
  errors.hidden = !job.errors.length;
  errors.replaceChildren(...job.errors.map(message => {
    const item = document.createElement('li');
    item.textContent = message;
    return item;
  }));
}

async function refresh() {
  const version = ++requestVersion;
  const params = filterParams();
  byId('clear-filters').hidden = !statusFilter && !['q', 'source', 'protocol', 'max_latency', 'hours', 'country', 'provider'].some(key => params.get(key));
  params.set('page', page);
  params.set('size', byId('page-size').value);
  try {
    const data = await api(`/api/proxies?${params}`);
    if (version !== requestVersion) return;
    lastRefresh = Date.now();
    byId('local').classList.remove('offline');
    byId('local').lastChild.textContent = ' Lokal';
    byId('report-count').textContent = formatNumber.format(data.matched);
    byId('fav-count').textContent = formatNumber.format(data.favorites);
    if (view === 'reports') {
      const country = filters.elements.country;
      const current = country.value;
      const options = Object.keys(data.countries).map(code => new Option(regions.of(code) + ' (' + formatNumber.format(data.countries[code]) + ')', code));
      options.sort((a,b) => a.text.localeCompare(b.text, 'id'));
      country.replaceChildren(new Option('Semua negara', ''), ...options);
      if (current && !data.countries[current]) country.add(new Option(regions.of(current) + ' (0)', current));
      country.value = current;
      byId('subtitle').textContent = 'Laporan dan hasil uji lokal dalam 24 jam terakhir' + (data.synced ? ' · Sinkronisasi ' + formatDate.format(new Date(data.synced)) : '');
    }
    page = data.page;
    matches = data.total;
    const counts = view === 'reports' ? data.report_counts : data.counts;
    const total = Object.values(counts).reduce((sum, count) => sum + count, 0);
    byId('stat-total').textContent = formatNumber.format(total);
    for (const status of Object.keys(statusNames)) {
      byId(`stat-${status}`).textContent = formatNumber.format(counts[status] || 0);
    }
    byId('match-count').textContent = formatNumber.format(matches);
    byId('page').textContent = `${formatNumber.format(page)} / ${formatNumber.format(data.pages)}`;
    byId('prev').disabled = page <= 1;
    byId('next').disabled = page >= data.pages;
    renderRows(data.rows, Object.values(data.counts).reduce((sum, count) => sum + count, 0));
    renderJob(data.job);
  } catch (error) {
    if (version === requestVersion) {
      byId('local').classList.add('offline');
      byId('local').lastChild.textContent = ' Terputus';
      notice(error.message, true);
    }
  }
}

function resetPage() {
  page = 1;
  refresh();
}

filters.addEventListener('submit', event => { event.preventDefault(); resetPage(); });
byId('clear-filters').addEventListener('click', () => {
  filters.reset();
  setStatus('');
});
filters.addEventListener('input', event => {
  clearTimeout(searchTimer);
  if (event.target.type === 'search') searchTimer = setTimeout(resetPage, 220);
  else resetPage();
});
byId('page-size').addEventListener('change', resetPage);
byId('prev').addEventListener('click', () => { page--; refresh(); });
byId('next').addEventListener('click', () => { page++; refresh(); });
function setStatus(status) {
  statusFilter = status;
  const reports = view === 'reports';
  const localSpeed = reports && status === 'active';
  const target = view === 'collection' ? status : reports && status ? 'reports-' + status : view;
  history.replaceState(null, '', target ? '#' + target : location.pathname);
  if (status === 'active') filters.elements.sort.value = 'fastest';
  document.querySelectorAll('[data-status]').forEach(button => {
    button.setAttribute('aria-pressed', button.dataset.status === status);
  });
  byId('date-head').textContent = localSpeed ? 'Uji lokal' : reports ? 'Waktu laporan' : 'Diperiksa';
  byId('speed-label').textContent = localSpeed ? 'Latensi lokal' : reports ? 'Latensi penyedia' : 'Latensi';
  byId('inventory-title').textContent = reports
    ? ({active:'Aktif dari laporan', failed:'Gagal uji lokal', pending:'Belum diuji lokal'}[status] || 'Hasil penyedia')
    : statusNames[status] || 'Daftar proxy';
  resetPage();
}

function setView(nextView, status = '') {
  view = nextView;
  filters.reset();
  const reports = view === 'reports';
  const inPool = view === 'pool';
  byId('pool').hidden = !inPool;
  document.querySelector('.hero .actions').hidden = inPool;
  document.querySelector('section.inventory').hidden = inPool;
  document.querySelector('footer').hidden = inPool;
  if (inPool) loadPool();
  byId('title').textContent = {collection:'Koleksi proxy', reports:'Laporan penyedia', favorites:'Proxy favorit', pool:'Pool & API'}[view];
  byId('subtitle').textContent = view === 'favorites' ? 'Alamat yang kamu simpan di perangkat ini.' : collectionSubtitle;
  if (inPool) byId('subtitle').textContent = 'Rotasi round-robin untuk proxy privat dan integrasi AI.';
  byId('metrics').hidden = view !== 'collection' && !reports;
  byId('label-total').textContent = reports ? 'Semua laporan' : 'Semua proxy';
  byId('label-failed').textContent = reports ? 'Gagal lokal' : 'Gagal';
  byId('label-pending').textContent = reports ? 'Belum diuji lokal' : 'Belum diperiksa';
  byId('sync').hidden = !reports;
  byId('check-filtered').hidden = reports;
  byId('state-head').textContent = reports ? 'Negara' : 'Status lokal';
  byId('meta-head').textContent = reports ? 'Uptime' : 'IP keluar';
  byId('source-head').textContent = reports ? 'Penyedia' : 'Sumber';
  for (const id of ['origin-filter', 'provider-filter', 'country-filter']) {
    const label = byId(id);
    label.hidden = id === 'origin-filter' ? reports : !reports;
    label.querySelector('select').disabled = label.hidden;
  }
  document.querySelectorAll('[data-view]').forEach(button => button.setAttribute('aria-pressed', button.dataset.view === view));
  setStatus(status);
}

document.querySelectorAll('[data-view]').forEach(button => button.onclick = () => setView(button.dataset.view));
document.querySelectorAll('[data-status]').forEach(button => button.onclick = () => setStatus(button.dataset.status));
byId('reload').onclick = () => view === 'pool' ? loadPool() : refresh();
byId('job-dismiss').onclick = () => {
  dismissedJob = Number(byId('job').dataset.jobId);
  byId('job').hidden = true;
};
byId('sync').onclick = async () => {
  try { await startJob('/api/reports', {}); }
  catch (error) { notice(error.message, true); }
};
byId('more').onclick = () => {
  const panel = byId('more-filters');
  panel.hidden = !panel.hidden;
  byId('more').setAttribute('aria-expanded', !panel.hidden);
};
byId('speed-sort').onclick = () => {
  filters.elements.sort.value = 'fastest';
  resetPage();
};
function filterSources(category) {
  const query = byId('source-search').value.toLowerCase().trim();
  for (const box of sourceBoxes) {
    const row = box.closest('div');
    const matchesType = category === 'all' || category === box.dataset.kind;
    const searchText = box.value + ' ' + row.querySelector('a').href;
    row.hidden = !matchesType || !searchText.toLowerCase().includes(query);
    box.disabled = row.hidden;
  }
  for (const button of document.querySelectorAll('[data-category]')) {
    button.setAttribute('aria-pressed', button.dataset.category === category);
  }
  document.querySelector('.source-list').scrollTop = 0;
  countSources();
}
byId('source-search').oninput = () => filterSources(document.querySelector('[data-category][aria-pressed=true]').dataset.category);
for (const button of document.querySelectorAll('[data-category]')) {
  button.onclick = () => filterSources(button.dataset.category);
}
document.addEventListener('keydown', event => {
  if (event.key === '/' && !document.querySelector('dialog[open]') && !event.target.matches('input, textarea, select')) {
    event.preventDefault();
    filters.elements.q.focus();
  }
});
document.addEventListener('click', event => {
  document.querySelectorAll('.export[open]').forEach(menu => {
    if (!menu.contains(event.target)) menu.open = false;
  });
});

const sourceBoxes = [...document.querySelectorAll('[name="sources"]')];

function countSources() {
  const visible = sourceBoxes.filter(box => !box.disabled);
  const checked = visible.filter(box => box.checked);
  const selected = checked.length;
  const feeds = checked.reduce((sum, box) => sum + Number(box.dataset.feeds), 0);
  byId('select-all').disabled = visible.length === 0;
  byId('no-source').hidden = visible.length > 0;
  byId('select-all').checked = selected > 0 && selected === visible.length;
  byId('select-all').indeterminate = selected > 0 && selected < visible.length;
  byId('select-all').parentElement.lastChild.textContent = visible.length === sourceBoxes.length ? ' Pilih semua' : ' Pilih hasil';
  byId('source-count').textContent = `${checked.length} sumber · ${feeds} daftar`;
  byId('source-form').querySelector('[type="submit"]').disabled = !checked.length;
}

byId('select-all').addEventListener('change', event => {
  for (const box of sourceBoxes) {
    if (!box.disabled) box.checked = event.target.checked;
  }
  countSources();
});
byId('retry').addEventListener('click', () => {
  for (const box of sourceBoxes) box.checked = box.dataset.failed === 'true';
  byId('source-search').value = '';
  filterSources('all');
});
for (const box of sourceBoxes) box.addEventListener('change', countSources);

async function loadSources() {
  countSources();
  try {
    const reports = await api('/api/sources');
    for (const box of sourceBoxes) {
      const report = reports[box.value];
      const label = box.closest('label').querySelector('small');
      box.dataset.failed = String(report.errors.length > 0);
      label.classList.toggle('warning', report.errors.length > 0);
      label.title = report.errors.join('\n');
      if (report.last) {
        const stamp = formatDate.format(new Date(report.last));
        label.textContent = `${report.success}/${box.dataset.feeds} daftar · ${formatNumber.format(report.valid)} entri · ${stamp}`;
      }
    }
    byId('retry').hidden = !sourceBoxes.some(box => box.dataset.failed === 'true');
  } catch (error) {
    formError(byId('source-form'), error.message);
  }
}

function openDialog(id) {
  const dialog = byId(id);
  dialog.querySelector('.form-error').hidden = true;
  dialog.showModal();
  if (id === 'source-dialog') loadSources();
}

document.querySelectorAll('[data-dialog]').forEach(button => button.addEventListener('click', () => openDialog(button.dataset.dialog)));
document.querySelectorAll('[data-close]').forEach(button => button.addEventListener('click', () => button.closest('dialog').close()));

function openChecker(url = '') {
  checkTarget = url;
  byId('check-scope').textContent = url || 'Hanya proxy yang belum diuji dan punya laporan penyedia dalam 24 jam terakhir yang masuk antrean. Laporan terbaru didahulukan.';
  byId('limit-field').hidden = Boolean(url);
  openDialog('check-dialog');
}

byId('check-filtered').addEventListener('click', () => openChecker());
for (const id of ['export-menu', 'pool-export']) {
  const menu = byId(id);
  const scope = byId(id + '-scope');
  const poolExport = id === 'pool-export';
  function updateLinks() {
    const params = poolExport ? new URLSearchParams({scope: scope.value}) : filterParams();
    if (!poolExport && scope.value === 'active') {
      params.set(view === 'reports' ? 'local' : 'status', 'active');
    }
    for (const link of menu.querySelectorAll('[data-export]')) {
      link.href = `/api/export/${poolExport ? 'pool/' : ''}${link.dataset.export}?${params}`;
    }
  }
  scope.addEventListener('change', updateLinks);
  menu.addEventListener('toggle', () => { if (menu.open) updateLinks(); });
  menu.addEventListener('click', event => {
    if (event.target.closest('[data-export]')) {
      updateLinks();
      menu.open = false;
    }
  });
}

function formError(form, message) {
  const error = form.querySelector('.form-error');
  error.textContent = message;
  error.hidden = !message;
}

function updateFile() {
  const control = byId('import-file');
  const form = byId('import-form');
  const oversized = control.files[0]?.size > 512 * 1024 * 1024;
  if (oversized) control.value = '';
  formError(form, oversized ? 'Ukuran berkas maksimum 512 MiB.' : '');
  const selected = Boolean(control.files.length);
  form.elements.text.disabled = selected;
  form.elements.text.closest('label').hidden = selected;
  byId('remove-file').hidden = !selected;
}

byId('import-file').onchange = updateFile;
byId('remove-file').onclick = () => {
  byId('import-file').value = '';
  updateFile();
};

function bindForm(id, submit) {
  const form = byId(id);
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const button = form.querySelector('[type="submit"]');
    button.disabled = true;
    formError(form, '');
    try {
      const message = await submit(new FormData(form));
      form.closest('dialog').close();
      notice(message || '');
      await refresh();
    } catch (error) {
      formError(form, error.message);
    } finally {
      button.disabled = false;
    }
  });
}

async function startJob(path, params) {
  const job = await api(path, params);
  requestVersion++;
  renderJob(job);
}

bindForm('source-form', data => startJob('/api/collect', { sources: data.getAll('sources') }));

byId('schedule').onclick = async () => {
  const button = byId('schedule');
  button.disabled = true;
  try {
    const settings = await api('/api/schedule');
    const labels = {running:'Berjalan', stopped:'Dihentikan', finished:'Selesai', partial:'Sebagian gagal', error:'Gagal'};
    for (const kind of ['collect', 'reports']) {
      const entry = settings[kind];
      const select = byId('interval-' + kind);
      select.value = entry.minutes;
      select.onchange = () => {
        const minutes = Number(select.value);
        const next = minutes === entry.minutes ? entry.next_run : Date.now() + minutes * 60000;
        byId('next-' + kind).textContent = !minutes ? 'Jadwal nonaktif' :
          (new Date(next) <= new Date() ? 'Menunggu giliran' : 'Berikutnya · ' + formatDate.format(new Date(next)));
      };
      select.onchange();
      byId('last-' + kind).textContent = entry.last_run
        ? 'Terakhir · ' + formatDate.format(new Date(entry.last_run)) + ' · ' + labels[entry.result]
        : 'Belum pernah dijalankan otomatis';
    }
    openDialog('schedule-dialog');
  } catch (error) {
    notice(error.message, true);
  } finally {
    button.disabled = false;
  }
};
bindForm('schedule-form', async data => {
  await api('/api/schedule', {collect: Number(data.get('collect')), reports: Number(data.get('reports'))});
  return 'Jadwal pembaruan tersimpan.';
});
bindForm('import-form', async data => {
  const body = data.get('file')?.name ? data : {text: data.get('text'), protocol: data.get('protocol')};
  const result = await api('/api/import', body);
  byId('import-form').reset();
  updateFile();
  return `${formatNumber.format(result.added)} proxy baru · ${formatNumber.format(result.valid - result.added)} sudah ada · ${formatNumber.format(result.duplicates)} duplikat · ${formatNumber.format(result.skipped)} baris dilewati.`;
});
bindForm('check-form', async data => {
  const scope = checkTarget ? { url: checkTarget, limit: 1 } : Object.fromEntries(filterParams());
  await startJob('/api/check', { ...Object.fromEntries(data), ...scope });
});

byId('job-stop').addEventListener('click', async () => {
  try {
    await api('/api/stop', {});
    await refresh();
  } catch (error) {
    notice(error.message, true);
  }
});

async function poll() {
  try {
    const job = await api('/api/job');
    if (view === 'pool' && JSON.stringify(job) !== lastJob) {
      renderJob(job);
      if (job.kind === 'pool-check') await loadPool();
    } else if (JSON.stringify(job) !== lastJob || (view === 'reports' && Date.now() - lastRefresh >= 60000)) {
      await refresh();
    }
  } catch (error) {
    notice(error.message, true);
  }
  setTimeout(poll, busy ? 950 : 3000);
}

function poolAction(fn) {
  return async event => {
    event.preventDefault();
    const button = event.submitter || event.currentTarget;
    button.disabled = true;
    try {
      await fn();
    } catch (error) {
      notice(error.message, true);
    } finally {
      button.disabled = false;
    }
  };
}

async function setMember(member, change) {
  if (change.remove && !confirm('Hapus ' + member.url + ' dari pool privat?')) return;
  await api('/api/pool/' + member.id, change);
  byId('assignment').hidden = true;
  await loadPool();
}

let poolVersion = 0;
async function loadPool() {
  const version = ++poolVersion;
  try {
    const [pool, key] = await Promise.all([api('/api/pool/list', {}), api('/api/pool/key', {})]);
    if (version !== poolVersion) return;
    byId('copy-key').disabled = !key.configured;
    byId('renew-key').lastChild.textContent = key.configured ? ' Ganti kunci' : ' Buat kunci';
    const list = byId('member-list');
    list.replaceChildren();
    const enabled = pool.members.filter(member => member.enabled);
    enabledPoolMembers = enabled.length;
    readyPoolMembers = enabled.filter(member => member.check_status === 'active');
    const assignment = byId('assignment');
    if (!readyPoolMembers.some(member => String(member.id) === assignment.dataset.memberId)) {
      assignment.hidden = true;
    }
    byId('pool-check').disabled = busy || !enabledPoolMembers;
    byId('pool-count').textContent = formatNumber.format(readyPoolMembers.length) + ' / ' +
      formatNumber.format(pool.members.length) + ' siap rotasi';
    updatePoolNext();
    if (!pool.members.length) list.append(element('p', 'pool-empty', 'Tambahkan alamat privat pertama untuk memulai rotasi.'));
    for (const member of pool.members) {
      const line = element('div', 'member');
      const info = element('div', 'member-info');
      const last = member.last_used ? ' · ' + formatDate.format(new Date(member.last_used)) : '';
      info.append(element('code', '', member.url), element('p', '', member.uses + ' kali dipilih' + last));
      const check = element('p', 'member-check');
      const label = member.check_status
        ? statusNames[member.check_status] : 'Belum diperiksa';
      check.append(element('span', 'badge ' + (member.check_status || 'pending'), label));
      if (member.latency_ms != null) check.append(' · ' + formatNumber.format(member.latency_ms) + ' ms');
      if (member.exit_ip) check.append(' · IP keluar ' + member.exit_ip);
      if (member.checked_at) check.append(' · ' + formatDate.format(new Date(member.checked_at)));
      info.append(check);
      if (member.check_error) info.append(element('p', 'member-check-error', member.check_error));
      const toggle = element('button', '', member.enabled ? 'Jeda' : 'Lanjutkan');
      toggle.prepend(icon(member.enabled ? 'square' : 'play'));
      toggle.onclick = poolAction(() => setMember(member, {enabled: !member.enabled}));
      const remove = action('Hapus ' + member.url, 'x', poolAction(() => setMember(member, {remove: true})));
      line.append(info, toggle, remove);
      list.append(line);
    }
  } catch (error) {
    notice(error.message, true);
  }
}

function updatePoolNext() {
  const protocol = byId('pool-protocol').value;
  byId('pool-next').disabled = !readyPoolMembers.some(member => !protocol || member.protocol === protocol);
}

byId('pool-protocol').onchange = () => {
  byId('assignment').hidden = true;
  updatePoolNext();
};

byId('pool-check').onclick = async () => {
  const button = byId('pool-check');
  button.disabled = true;
  try {
    await startJob('/api/pool/check', {});
    await loadPool();
  } catch (error) {
    notice(error.message, true);
  } finally {
    button.disabled = busy || !enabledPoolMembers;
  }
};

byId('add-member').onsubmit = poolAction(async () => {
  const input = byId('add-member').elements.url;
  await api('/api/pool/add', {url: input.value.trim()});
  input.value = '';
  await loadPool();
});

byId('pool-next').onclick = async () => {
  byId('pool-next').disabled = true;
  try {
    const output = byId('assignment');
    output.hidden = true;
    const item = await api('/api/pool/next', {protocol: byId('pool-protocol').value});
    output.dataset.memberId = item.id;
    output.replaceChildren(element('code', '', item.url), action('Salin URL', 'copy', () => copyUrl(item.url)));
    output.hidden = false;
    await loadPool();
  } catch (error) {
    notice(error.message, true);
    await loadPool();
  } finally {
    updatePoolNext();
  }
};

byId('renew-key').onclick = poolAction(async () => {
  if (!byId('copy-key').disabled && !confirm('Ganti kunci API? Kunci sebelumnya akan berhenti berfungsi.')) return;
  await api('/api/pool/key', {renew: true});
  await loadPool();
  notice('Kunci baru tersedia. Klik Salin kunci untuk menggunakannya.');
});

byId('copy-key').onclick = poolAction(async () => {
  const key = await api('/api/pool/key', {copy: true});
  if (!key.token) throw new Error('Buat kunci terlebih dahulu.');
  await navigator.clipboard.writeText(key.token);
  notice('Kunci API disalin.');
});

for (const [id, target] of [['copy-mcp', 'mcp-config'], ['copy-api', 'api-example']]) {
  byId(id).onclick = poolAction(async () => {
    await navigator.clipboard.writeText(byId(target).textContent);
    notice('Teks disalin.');
  });
}

function viewFromHash() {
  const key = location.hash.slice(1);
  if (key.startsWith('reports-') && Object.hasOwn(statusNames, key.slice(8))) return setView('reports', key.slice(8));
  const section = ['reports', 'favorites', 'pool'].includes(key) ? key : 'collection';
  setView(section, Object.hasOwn(statusNames, key) ? key : '');
}
window.addEventListener('hashchange', viewFromHash);
viewFromHash();
setTimeout(poll, 1500);
