import { createHourlyChart } from './stats-chart.js?v=20261205.2';
import { fetchShabbatSpans } from './stats-shabbat.js?v=20261205.2';
import { localDate, shiftDate, validRange, formatMetric, formatDateTime, hourParts, coverageDetails, floorMetricValue } from './stats-model.js?v=20261205.2';

const $ = (id) => document.getElementById(id);
const METRICS = {
  uniqueVisitors: 'מבקרים שונים בשעה',
  peakConcurrent: 'שיא פעילים במקביל',
  averageConcurrent: 'ממוצע פעילים במקביל',
};
const FLOOR_COLORS = [
  '#86c9f4', '#e5b76f', '#6cd2a1', '#f08c95', '#b4a0fa', '#e4dc82', '#5dc7ca',
  '#e897c0', '#a8cf78', '#829ffa', '#ef9b73', '#7adaca', '#d5a1f4', '#c9cddd',
];
const state = { config: null, data: null, preset: '24h', range: null, metric: 'averageConcurrent', floors: [], selectedFloor: null, request: 0, controller: null, receivedAt: 0, shabbat: null };
const hourlyChart = createHourlyChart($('chart-scroll'), $('hour-chart'), $('chart-detail'));
const login = $('stats-login');
const dashboard = $('stats-dashboard');
let statsPassword = '';

function text(id, value) { $(id).textContent = String(value); }
function connection(kind, message) {
  $('connection').dataset.status = kind;
  text('status-text', message);
}
function invalidateCurrent(message, kind = 'error') {
  text('active-now', '—');
  document.querySelectorAll('.floor-active').forEach((element) => { element.textContent = '— כעת'; });
  text('floor-summary', 'אין נתון עדכני על פעילים לפי קומה.');
  connection(kind, message);
}
function showRangeError(message) {
  text('range-error', message);
  $('range-error').hidden = !message;
}
function chartRange() {
  const hours = state.data?.hours || [];
  const start = hours[0]?.start;
  const end = hours.at(-1)?.end;
  return { start, end, key: `${start}/${end}` };
}
function showShabbatStatus() {
  const { start, end, key } = chartRange();
  const calendar = state.shabbat;
  if (!start || !end) { text('shabbat-status', ''); return; }
  if (calendar?.key !== key || calendar.status === 'loading') {
    text('shabbat-status', 'טוען את זמני השבת…');
  } else if (calendar.status !== 'live') {
    text('shabbat-status', 'זמני השבת אינם זמינים כרגע · נתוני השימוש מוצגים ללא הדגשת שבת.');
  } else {
    const overlaps = calendar.spans.some((span) => Date.parse(span.start) < Date.parse(end) && Date.parse(span.end) > Date.parse(start));
    text('shabbat-status', overlaps ? 'הרקע הכחול מסמן שבת, מזמן הכניסה ועד היציאה.' : 'אין שעות שבת בטווח המוצג.');
  }
}
function refreshShabbat(force = false) {
  const { start, end, key } = chartRange();
  if (!start || !end) { showShabbatStatus(); return; }
  const previous = state.shabbat;
  if (previous?.key === key && (previous.status === 'loading' || previous.status === 'live'
    || !force && Date.now() - previous.attemptedAt < 60_000)) {
    showShabbatStatus();
    return;
  }
  const request = { key, status: 'loading', spans: [], attemptedAt: Date.now() };
  state.shabbat = request;
  showShabbatStatus();
  // Calendar failure must not prevent the usage data or chart from loading.
  fetchShabbatSpans(state.config, start, end).catch(() => ({ status: 'unavailable', spans: [] })).then((result) => {
    if (state.shabbat !== request) return;
    Object.assign(request, result);
    if (chartRange().key !== key || !state.data) return;
    showShabbatStatus();
    renderChart();
  });
}
function floorLabel(floor) {
  if (floor === null) return 'ללא בחירה';
  return floor === 0 ? '0 · כניסה' : `קומה ⁦${floor}⁩`;
}

function setupFloorLegend(floors) {
  state.floors = [...new Set(floors)].filter(Number.isInteger).sort((a, b) => a - b).map((floor, index) => ({
    floor, label: floorLabel(floor), color: FLOOR_COLORS[index % FLOOR_COLORS.length],
  }));
  const legend = $('floor-legend');
  for (const { floor, label, color } of [{ floor: null, label: 'כל הקומות' }, ...state.floors]) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'floor-key';
    button.dataset.floor = floor ?? 'all';
    button.setAttribute('aria-pressed', String(floor === null));
    if (color) {
      button.style.setProperty('--floor-color', color);
      const sample = document.createElement('i');
      sample.setAttribute('aria-hidden', 'true');
      button.append(sample);
    }
    button.append(label);
    button.addEventListener('click', () => {
      state.selectedFloor = floor;
      for (const key of legend.children) key.setAttribute('aria-pressed', String(key === button));
      if (state.data) renderChart();
    });
    legend.append(button);
  }
}

function renderChart() {
  const hours = state.data?.hours || [];
  const spans = state.shabbat?.key === chartRange().key ? state.shabbat.spans : [];
  const series = state.floors.filter(({ floor }) => state.selectedFloor === null || state.selectedFloor === floor)
    .map((entry) => ({ ...entry, values: hours.map((hour) => floorMetricValue(hour, entry.floor, state.metric)) }));
  hourlyChart.render(state.data, state.metric, METRICS[state.metric], spans, series);
  const measured = series[0]?.values.filter(Number.isFinite).length ?? 0;
  let summary = measured ? `${formatMetric(measured)} מתוך ${formatMetric(hours.length)} שעות עם מדידה לפי קומה.` : 'אין נתונים לפי קומה למדד הזה בטווח שנבחר.';
  if (!measured && state.metric !== 'averageConcurrent' && hours.some((hour) => hour.floorMetrics?.coverageSeconds > 0)) {
    summary += ' אפשר לבחור בממוצע הפעילים כדי לראות את המדידות שנשמרו.';
  }
  text('chart-summary', summary);
}

function renderFloors() {
  const usage = state.data?.floorUsage;
  const list = $('floor-list');
  list.replaceChildren();
  if (!usage || !Array.isArray(usage.floors)) {
    text('floor-summary', 'נתוני הקומות יופיעו לאחר הפעלת איסוף הקומות בשרת.');
    return;
  }
  text('floor-summary', usage.unreportedActiveNow > 0
    ? `פעילים ללא דיווח קומה: ${formatMetric(usage.unreportedActiveNow)}` : '');
  const floors = [...usage.floors].sort((a, b) => a.floor === null ? 1 : b.floor === null ? -1 : a.floor - b.floor);
  for (const floor of floors) {
    const row = document.createElement('li');
    row.className = 'floor-row';
    row.dataset.floor = floor.floor === null ? 'unselected' : String(floor.floor);
    const label = document.createElement('span');
    label.className = 'floor-label';
    label.textContent = floorLabel(floor.floor);
    const active = document.createElement('span');
    active.className = 'floor-active';
    active.textContent = `${formatMetric(floor.activeNow)} כעת`;
    row.append(label, active);
    list.append(row);
  }
}

function renderTable() {
  const fragment = document.createDocumentFragment();
  for (const hour of [...state.data.hours].reverse()) {
    const row = document.createElement('tr');
    const parts = hourParts(hour);
    const coverage = coverageDetails(hour, state.data.generatedAt);
    const date = document.createElement('td');
    const time = document.createElement('time');
    time.dateTime = hour.start;
    time.title = parts.range;
    time.textContent = parts.date;
    const clock = document.createElement('span');
    clock.className = 'hour-clock';
    clock.textContent = parts.short;
    time.append(clock);
    const offset = document.createElement('small');
    offset.dir = 'ltr';
    offset.textContent = parts.offset;
    date.append(time, offset);
    row.append(date);
    for (const metric of Object.keys(METRICS)) {
      const cell = document.createElement('td');
      cell.textContent = coverage.kind === 'missing' ? '—' : formatMetric(hour[metric]);
      row.append(cell);
    }
    const status = document.createElement('td');
    status.className = `coverage-${coverage.kind}`;
    status.textContent = coverage.label;
    const detail = document.createElement('small');
    detail.textContent = coverage.detail;
    status.append(detail);
    row.append(status);
    fragment.append(row);
  }
  if (!state.data.hours.length) {
    const row = document.createElement('tr');
    const cell = document.createElement('td');
    cell.colSpan = 5;
    cell.className = 'empty-cell';
    cell.textContent = 'אין נתונים לטווח שנבחר.';
    row.append(cell);
    fragment.append(row);
  }
  $('hours-table').replaceChildren(fragment);
}

function renderData(force = false) {
  const data = state.data;
  text('active-now', formatMetric(data.activeNow));
  connection('live', 'הנתונים מעודכנים');
  text('last-refresh', formatDateTime(data.generatedAt, true));
  $('last-refresh').dateTime = data.generatedAt;
  text('collection-start', formatDateTime(data.collectionStartedAt));
  $('collection-start').dateTime = data.collectionStartedAt;
  text('range-label', state.preset === '24h' ? '24 השעות האחרונות · כולל השעה הנוכחית' : `${state.range.start.split('-').reverse().join('.')} — ${state.range.end.split('-').reverse().join('.')}`);
  renderFloors();
  refreshShabbat(force);
  renderChart();
  renderTable();
  if (document.visibilityState !== 'visible') invalidateCurrent('הרענון יתחדש כשהדף גלוי', 'paused');
  else if (navigator.onLine === false) invalidateCurrent('אין חיבור · ההיסטוריה מוצגת מהעדכון האחרון');
}

function lockStats(message = '') {
  statsPassword = '';
  state.request += 1;
  state.controller?.abort();
  state.controller = null;
  state.data = null;
  state.receivedAt = 0;
  state.shabbat = null;
  dashboard.hidden = true;
  login.hidden = false;
  login.reset();
  login.querySelector('button').disabled = false;
  hourlyChart.clear();
  $('floor-list').replaceChildren();
  $('hours-table').replaceChildren();
  for (const id of ['last-refresh', 'collection-start']) {
    $(id).removeAttribute('datetime');
    text(id, '—');
  }
  text('active-now', '—');
  for (const id of ['floor-summary', 'chart-summary', 'shabbat-status']) text(id, '');
  text('login-status', message);
}

async function refresh(force = false, password = statsPassword) {
  if (!password || document.visibilityState !== 'visible') return;
  if (state.controller && !force) return;
  const today = localDate();
  for (const id of ['start-date', 'end-date']) {
    $(id).max = today;
    $(id).min = shiftDate(today, -89);
  }
  if (state.preset === 'today' || state.preset === 'week') {
    state.range = { start: state.preset === 'week' ? shiftDate(today, -6) : today, end: today };
    $('start-date').value = state.range.start;
    $('end-date').value = state.range.end;
  }
  state.controller?.abort();
  const controller = new AbortController();
  state.controller = controller;
  const request = ++state.request;
  const timeout = setTimeout(() => controller.abort(), 10_000);
  $('refresh-button').disabled = true;
  if (!login.hidden) {
    login.querySelector('button').disabled = true;
    text('login-status', 'בודק את הסיסמה…');
  }
  if (!state.data) connection('loading', 'טוען נתונים…');
  try {
    if (!state.config) {
      const configResponse = await fetch('./config.json', { cache: 'no-store', signal: controller.signal });
      if (!configResponse.ok) throw new Error('Configuration unavailable');
      const config = await configResponse.json();
      if (request !== state.request) return;
      setupFloorLegend(config.floors || []);
      text('building-name', config.buildingName ? `· ${config.buildingName}` : '');
      state.config = config;
    }
    const base = (state.config.liveApiUrl || '').replace(/\/$/, '');
    const query = state.range ? `?${new URLSearchParams(state.range)}` : '';
    const response = await fetch(`${base}/api/analytics${query}`, {
      headers: { Authorization: `Bearer ${password}` }, cache: 'no-store', credentials: 'omit',
      redirect: 'error', signal: controller.signal,
    });
    if (request !== state.request) return;
    if (response.status === 401 || response.status === 403) {
      lockStats(statsPassword ? 'יש להיכנס מחדש כדי להציג את הנתונים.' : 'הסיסמה שגויה. נסו שוב.');
      $('stats-password').focus();
      return;
    }
    if (response.status === 429) {
      const seconds = Number(response.headers.get('Retry-After'));
      lockStats(seconds > 0 ? `בוצעו ניסיונות כניסה רבים. אפשר לנסות שוב בעוד ${Math.ceil(seconds / 60)} דקות.`
        : 'בוצעו ניסיונות כניסה רבים. נסו שוב בעוד כמה דקות.');
      return;
    }
    if (!response.ok) throw new Error('Analytics unavailable');
    if (response.headers.get('X-Stats-Authenticated') !== '1') {
      lockStats('אימות הכניסה אינו זמין כרגע.');
      return;
    }
    const data = await response.json();
    if (!data.available || !Array.isArray(data.hours) || !Number.isInteger(data.activeNow)
      || !Number.isFinite(Date.parse(data.generatedAt)) || !Number.isFinite(Date.parse(data.collectionStartedAt))) throw new Error('Invalid analytics');
    if (request !== state.request) return;
    const entering = !login.hidden;
    statsPassword = password;
    login.reset();
    login.hidden = true;
    dashboard.hidden = false;
    state.data = data;
    state.receivedAt = Date.now();
    renderData(force);
    if (entering) $('dashboard-title').focus();
  } catch {
    if (request !== state.request) return;
    if (!login.hidden) {
      text('login-status', 'לא ניתן להתחבר לשירות הנתונים כרגע. נסו שוב.');
      return;
    }
    invalidateCurrent(state.data ? 'אין חיבור · ההיסטוריה מוצגת מהעדכון האחרון' : 'הנתונים אינם זמינים כרגע · נסו לרענן');
    if (!state.data) {
      text('chart-summary', 'ממתינים לחיבור לשירות הנתונים.');
      text('shabbat-status', '');
      text('floor-summary', 'לא ניתן לטעון את נתוני הקומות כרגע.');
      text('chart-detail', 'הנתונים אינם זמינים כרגע.');
      const cell = document.createElement('td');
      cell.colSpan = 5;
      cell.className = 'empty-cell';
      cell.textContent = 'לא ניתן לטעון את נתוני השימוש כרגע.';
      const row = document.createElement('tr');
      row.append(cell);
      $('hours-table').replaceChildren(row);
    }
  } finally {
    clearTimeout(timeout);
    if (request === state.request) {
      state.controller = null;
      $('refresh-button').disabled = false;
      login.querySelector('button').disabled = false;
    }
  }
}

function selectRange(preset, range) {
  showRangeError('');
  state.preset = preset;
  state.range = range;
  state.data = null;
  document.querySelectorAll('[data-range]').forEach((button) => button.setAttribute('aria-pressed', String(button.dataset.range === preset)));
  text('active-now', '—');
  text('range-label', preset === '24h' ? '24 השעות האחרונות' : `${range.start.split('-').reverse().join('.')} — ${range.end.split('-').reverse().join('.')}`);
  hourlyChart.clear();
  $('floor-list').replaceChildren();
  text('floor-summary', 'טוען נתוני קומות…');
  text('chart-summary', 'טוען את הטווח שנבחר…');
  text('shabbat-status', 'טוען את זמני השבת…');
  $('hours-table').replaceChildren();
  refresh(true);
}

function setupControls() {
  login.addEventListener('submit', (event) => {
    event.preventDefault();
    const password = $('stats-password').value;
    $('stats-password').value = '';
    refresh(true, password);
  });
  $('stats-logout').addEventListener('click', () => {
    lockStats();
    $('stats-password').focus();
  });
  window.addEventListener('pagehide', () => lockStats());
  const today = localDate();
  $('start-date').value = localDate(Date.now() - 23 * 3_600_000);
  $('end-date').value = today;
  for (const id of ['start-date', 'end-date']) {
    $(id).max = today;
    $(id).min = shiftDate(today, -89);
  }
  document.querySelectorAll('[data-range]').forEach((button) => button.addEventListener('click', () => {
    const preset = button.dataset.range;
    const end = localDate();
    const start = preset === 'week' ? shiftDate(end, -6) : preset === 'today' ? end : localDate(Date.now() - 23 * 3_600_000);
    $('start-date').value = start;
    $('end-date').value = end;
    selectRange(preset, preset === '24h' ? null : { start, end });
  }));
  $('range-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const range = { start: $('start-date').value, end: $('end-date').value };
    const error = validRange(range.start, range.end);
    if (error) { showRangeError(error); return; }
    selectRange('custom', range);
  });
  $('metric-select').addEventListener('change', () => {
    state.metric = $('metric-select').value;
    if (state.data) renderChart();
  });
  $('refresh-button').addEventListener('click', () => refresh(true));
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') refresh(true);
    else invalidateCurrent('הרענון יתחדש כשהדף גלוי', 'paused');
  });
  window.addEventListener('online', () => refresh(true));
  window.addEventListener('offline', () => invalidateCurrent('אין חיבור · ההיסטוריה מוצגת מהעדכון האחרון'));
  setInterval(() => {
    if (state.receivedAt && Date.now() - state.receivedAt > 90_000) invalidateCurrent('העדכון האחרון התיישן · ממתינים לנתונים חדשים');
    refresh();
  }, 30_000);
}

setupControls();
text('login-status', '');
login.querySelector('button').disabled = false;
