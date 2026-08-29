/* Вкладка «Подработки»: карточки объявлений и карта. */

const jobsState = {
  items: [],
  map: null,
  activeId: null,
  filter: '',
  minPay: 0,
  todayOnly: false,
  onlyGeo: false,
  noGeo: false,
  withContact: false,
  searchTimer: null,
  status: null,
};

/* ---------- загрузка ---------- */

async function loadJobs() {
  const params = new URLSearchParams({ limit: '300' });
  if (jobsState.filter) params.set('query', jobsState.filter);
  if (jobsState.minPay) params.set('min_pay', String(jobsState.minPay));
  if (jobsState.todayOnly) params.set('today', '1');
  if (jobsState.onlyGeo) params.set('only_geo', '1');
  if (jobsState.noGeo) params.set('no_geo', '1');
  if (jobsState.withContact) params.set('with_contact', '1');

  try {
    const data = await api('GET', `/api/jobs?${params}`);
    jobsState.items = data.jobs;
    applyJobsStatus(data.status);
    renderJobs();
  } catch (error) {
    toast(`Подработки: ${error.message}`, 'error');
  }
}

async function refreshJobs() {
  const limit = Number($('jobs-limit').value);
  const button = $('jobs-refresh');
  button.disabled = true;
  button.textContent = 'Читаю…';
  try {
    const result = await api('POST', '/api/jobs/refresh', { limit });
    toast(`Разбираю ${result.queued} сообщений из ${result.sources} чата(ов)`, 'ok');
    await loadJobs();
  } catch (error) {
    toast(`Подработки: ${error.message}`, 'error');
  } finally {
    button.disabled = false;
    button.textContent = 'Обновить';
  }
}

function applyJobsStatus(status) {
  if (!status) return;
  jobsState.status = status;
  $('jobs-limit').value = String(status.limit);
  $('jobs-use-llm').checked = status.use_llm;
  $('jobs-geocode').checked = status.geocode;
  $('jobs-auto').checked = status.auto_collect !== false;
  $('jobs-sources').value = (status.configured_sources || []).join(', ');

  const bar = $('jobs-status');
  bar.textContent = '';

  const add = (text, className, title) => {
    const node = document.createElement('span');
    node.textContent = text;
    if (className) node.className = className;
    if (title) node.title = title;
    bar.appendChild(node);
    return node;
  };

  add(`${status.total} ${plural(status.total, 'объявление', 'объявления', 'объявлений')}`);
  if (status.without_geo) {
    add(` · ${status.without_geo} без метки`, 'status-warn',
        'Адрес не удалось найти на карте — фильтр «без метки» покажет только их');
  }

  // Названия каналов раньше занимали всю строку — теперь их видно в подсказке.
  const sources = status.sources || [];
  if (sources.length) {
    add(` · ${sources.length} ${plural(sources.length, 'источник', 'источника', 'источников')}`,
        'status-sources', sources.map((s) => s.title).join('\n'));
  }

  if (status.batch_total) {
    const done = status.batch_done || 0;
    add(` · разобрано ${done} из ${status.batch_total}`, 'status-progress');
    const track = document.createElement('span');
    track.className = 'progress-track';
    const fill = document.createElement('span');
    fill.className = 'progress-fill';
    fill.style.width = `${Math.min(100, Math.round((100 * done) / status.batch_total))}%`;
    track.appendChild(fill);
    bar.appendChild(track);
  } else if (status.queued) {
    add(` · в очереди ${status.queued}`, 'status-progress');
  }

  if (status.auto_collect === false) {
    add(' · слежение выкл', 'status-muted',
        'Новые сообщения не разбираются автоматически — нажмите «Обновить»');
  }
  if (status.llm_failures) {
    // Не ошибка: объявление разобрано регулярками, просто без помощи модели.
    add(status.llm_off_for_batch
      ? ` · модель не отвечает, разбираю без неё`
      : ` · без модели: ${status.llm_failures}`, 'status-muted',
      'Модель не смогла разобрать объявление — оно разобрано регулярками');
  }
  if (status.last_error) add(` · ⚠ ${status.last_error}`, 'status-warn');
}

/* ---------- отрисовка ---------- */

// Время публикации в миллисекундах. Date.parse понимает и «...+00:00»,
// и дату без пояса, поэтому порядок не зависит от формата.
function jobTime(job) {
  const stamp = Date.parse(job && job.date);
  return Number.isNaN(stamp) ? 0 : stamp;
}

function isToday(iso) {
  const stamp = Date.parse(iso);
  if (Number.isNaN(stamp)) return true;
  const start = new Date();
  start.setHours(0, 0, 0, 0);
  return stamp >= start.getTime();
}

function sortJobs(items) {
  return items.sort((a, b) => jobTime(b) - jobTime(a) || (b.message_id || 0) - (a.message_id || 0));
}

function renderJobs() {
  const list = $('jobs-list');
  list.textContent = '';
  // Сортируем перед каждой отрисовкой: список приходит и из ответа сервера,
  // и по одному объявлению из живых событий, и перемешать его не должно.
  sortJobs(jobsState.items);

  if (!jobsState.items.length) {
    const empty = document.createElement('div');
    empty.className = 'list-note';
    empty.textContent = jobsState.filter ? 'ничего не найдено' : 'объявлений пока нет — нажмите «Обновить»';
    list.appendChild(empty);
  }

  jobsState.items.forEach((job) => list.appendChild(jobCard(job)));

  syncMarkers();
}

function badge(text, kind) {
  const node = document.createElement('span');
  node.className = 'job-badge' + (kind ? ` ${kind}` : '');
  node.textContent = text;
  return node;
}

function payLabel(job) {
  if (!job.pay_amount) return job.pay || null;
  let text = `${job.pay_amount.toLocaleString('ru-RU')} ₽`;
  if (job.pay_hours) text += ` / ${job.pay_hours}ч`;
  if (job.pay_hourly) text += ` · ${job.pay_hourly} ₽/час`;
  return text;
}

function contactLink(contact) {
  const node = document.createElement('a');
  node.className = 'job-contact';
  node.target = '_blank';
  node.rel = 'noreferrer';
  node.textContent = contact;
  if (contact.startsWith('@')) node.href = `https://t.me/${contact.slice(1)}`;
  else if (contact.startsWith('tg://')) node.href = contact;
  else node.href = `tel:${contact.replace(/[^\d+]/g, '')}`;
  return node;
}

function jobCard(job) {
  const card = document.createElement('article');
  const noGeo = !job.lat;
  card.className = 'job-card' + (job.id === jobsState.activeId ? ' active' : '') + (noGeo ? ' no-geo' : '');
  card.dataset.id = job.id;
  card.onclick = () => focusJob(job.id, true);

  const head = document.createElement('div');
  head.className = 'job-head';
  const author = document.createElement('span');
  author.className = 'job-author';
  author.textContent = job.author || job.chat_title || 'Объявление';
  const time = document.createElement('span');
  time.className = 'job-time';
  time.textContent = formatTime(job.date);
  time.title = `Опубликовано: ${formatFullTime(job.date)}`;
  head.append(author, time);

  const badges = document.createElement('div');
  badges.className = 'job-badges';
  const pay = payLabel(job);
  if (pay) badges.appendChild(badge(`💰 ${pay}`, 'pay'));
  if (job.when) badges.appendChild(badge(`🕘 ${job.when}`));
  if (job.duration) badges.appendChild(badge(`📆 ${job.duration}`));
  if (job.schedule) badges.appendChild(badge(`🗓 ${job.schedule}`));
  if (job.people) badges.appendChild(badge(`👥 ${job.people}`));
  if (!isToday(job.date)) badges.appendChild(badge('вчера и раньше', 'muted'));

  const place = document.createElement('div');
  place.className = 'job-place';
  if (job.place) {
    place.textContent = `📍 ${job.place}`;
    if (job.lat) {
      const onMap = document.createElement('button');
      onMap.className = 'link-button';
      onMap.textContent = 'на карте';
      onMap.onclick = (event) => { event.stopPropagation(); focusJob(job.id, true, true); };
      place.appendChild(onMap);
    } else {
      // Адрес в объявлении есть, но координат нет — это видно и в списке.
      place.appendChild(badge('нет на карте', 'no-geo'));
    }
  } else {
    place.textContent = '📍 место не указано';
    place.classList.add('muted-text');
    place.appendChild(badge('нет на карте', 'no-geo'));
  }

  const summary = document.createElement('p');
  summary.className = 'job-summary';
  summary.textContent = job.summary || (job.text || '').slice(0, 200);

  const contacts = document.createElement('div');
  contacts.className = 'job-contacts';
  (job.contacts || []).slice(0, 4).forEach((contact) => contacts.appendChild(contactLink(contact)));
  if (!job.contacts?.length && job.dm_only) contacts.appendChild(badge('писать в лс', 'muted'));

  const actions = document.createElement('div');
  actions.className = 'job-actions';
  if (job.link) {
    const open = document.createElement('a');
    open.className = 'link-button';
    open.href = job.link;
    open.target = '_blank';
    open.rel = 'noreferrer';
    open.textContent = 'в Telegram';
    open.onclick = (event) => event.stopPropagation();
    actions.appendChild(open);
  }
  const full = document.createElement('button');
  full.className = 'link-button';
  full.textContent = 'исходник';
  full.onclick = (event) => {
    event.stopPropagation();
    card.classList.toggle('expanded');
    full.textContent = card.classList.contains('expanded') ? 'свернуть' : 'исходник';
  };
  const again = document.createElement('button');
  again.className = 'link-button';
  again.textContent = 'перечитать';
  again.onclick = async (event) => {
    event.stopPropagation();
    try {
      const updated = await api('POST', `/api/jobs/${encodeURIComponent(job.id)}/reparse`);
      upsertJob(updated);
    } catch (error) { toast(error.message, 'error'); }
  };
  const hide = document.createElement('button');
  hide.className = 'link-button danger';
  hide.textContent = 'скрыть';
  hide.onclick = async (event) => {
    event.stopPropagation();
    try {
      await api('DELETE', `/api/jobs/${encodeURIComponent(job.id)}`);
      jobsState.items = jobsState.items.filter((item) => item.id !== job.id);
      renderJobs();
    } catch (error) { toast(error.message, 'error'); }
  };
  actions.append(full, again, hide);

  const raw = document.createElement('pre');
  raw.className = 'job-raw';
  raw.textContent = job.text || '';

  card.append(head, badges, place, summary);
  if (contacts.childNodes.length) card.appendChild(contacts);
  card.append(actions, raw);
  return card;
}

/* ---------- карта ---------- */

function ensureMap() {
  if (jobsState.map) return jobsState.map;
  jobsState.map = new MiniMap($('jobs-map'));
  jobsState.map.onSelect((marker) => focusJob(marker.id, false));
  return jobsState.map;
}

function syncMarkers() {
  if (!jobsState.map) return;
  const markers = jobsState.items
    .filter((job) => job.lat && job.lon)
    .map((job, index) => ({
      id: job.id,
      lat: job.lat,
      lon: job.lon,
      label: String(index + 1),
      title: `${job.place || ''} · ${payLabel(job) || ''}`.trim(),
    }));
  jobsState.map.setMarkers(markers);
  jobsState.map.setActive(jobsState.activeId);
}

function focusJob(jobId, fromList, pan) {
  jobsState.activeId = jobId;
  const job = jobsState.items.find((item) => item.id === jobId);

  document.querySelectorAll('#jobs-list .job-card').forEach((card) => {
    card.classList.toggle('active', card.dataset.id === jobId);
  });
  if (jobsState.map) jobsState.map.setActive(jobId);

  if (job && job.lat && (pan || !fromList)) {
    ensureMap().setView(job.lat, job.lon, Math.max(jobsState.map.zoom, 14));
  }
  if (!fromList) {
    const card = document.querySelector(`#jobs-list .job-card[data-id="${CSS.escape(jobId)}"]`);
    if (card) card.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }
}

/* ---------- события ---------- */

function upsertJob(job) {
  if (!job) return;
  const index = jobsState.items.findIndex((item) => item.id === job.id);
  if (index >= 0) jobsState.items[index] = job;
  else jobsState.items.unshift(job);
  renderJobs();
}

function handleJobEvent(event) {
  if (event.type === 'job') { upsertJob(event.data); return true; }
  if (event.type === 'job.removed') {
    jobsState.items = jobsState.items.filter((item) => item.id !== event.data.id);
    renderJobs();
    return true;
  }
  if (event.type === 'jobs.status') { applyJobsStatus(event.data); return true; }
  if (event.type === 'jobs.cleared') { jobsState.items = []; renderJobs(); return true; }
  if (event.type === 'jobs.llm_off') {
    toast(`Модель не справляется (${event.data.failures} подряд) — дальше разбираю регулярками.
`
      + event.data.reason, 'error');
    return true;
  }
  if (event.type === 'jobs.done') {
    const { processed, added } = event.data;
    toast(added
      ? `Разбор закончен: ${processed} ${plural(processed, 'сообщение', 'сообщения', 'сообщений')}, новых объявлений ${added}`
      : `Разбор закончен: ${processed} ${plural(processed, 'сообщение', 'сообщения', 'сообщений')}, новых объявлений нет`, 'ok');
    loadJobs();
    return true;
  }
  return false;
}

/* ---------- вкладки ---------- */

function switchTab(tab) {
  document.querySelectorAll('#tabs .tab').forEach((button) => {
    button.classList.toggle('active', button.dataset.tab === tab);
  });
  $('view-chats').classList.toggle('hidden', tab !== 'chats');
  $('view-jobs').classList.toggle('hidden', tab !== 'jobs');

  if (tab === 'jobs') {
    ensureMap().render();
    if (!jobsState.items.length) loadJobs();
  }
}

function initJobs() {
  jobsState.todayOnly = localStorage.getItem('jobsTodayOnly') === '1';
  $('jobs-today').checked = jobsState.todayOnly;

  $('tabs').onclick = (event) => {
    const button = event.target.closest('.tab');
    if (button) switchTab(button.dataset.tab);
  };

  $('jobs-refresh').onclick = refreshJobs;
  $('jobs-clear').onclick = async () => {
    const count = (jobsState.status && jobsState.status.total) || jobsState.items.length;
    if (!count) return;
    if (!confirm(`Убрать из ленты ${count} ${plural(count, 'объявление', 'объявления', 'объявлений')}?
`
      + 'Сообщения в Telegram останутся — по «Обновить» лента наберётся заново.')) return;
    try {
      const result = await api('DELETE', '/api/jobs');
      jobsState.items = [];
      renderJobs();
      toast(`Лента очищена: убрано ${result.removed}`, 'ok');
      await loadJobs();
    } catch (error) { toast(error.message, 'error'); }
  };

  $('jobs-geocode-missing').onclick = async () => {
    const button = $('jobs-geocode-missing');
    button.disabled = true;
    button.textContent = 'Ищу адреса…';
    try {
      const result = await api('POST', '/api/jobs/geocode-missing');
      toast(result.fixed
        ? `Нашлось на карте: ${result.fixed} из ${result.checked}`
        : `Проверено ${result.checked}, новых координат нет`, result.fixed ? 'ok' : '');
      await loadJobs();
    } catch (error) { toast(error.message, 'error'); }
    finally { button.disabled = false; button.textContent = 'Догеокодировать'; }
  };
  $('jobs-fit').onclick = () => ensureMap().fit();

  $('jobs-search').oninput = (event) => {
    jobsState.filter = event.target.value.trim();
    clearTimeout(jobsState.searchTimer);
    jobsState.searchTimer = setTimeout(loadJobs, 250);
  };
  $('jobs-min-pay').onchange = (event) => { jobsState.minPay = Number(event.target.value) || 0; loadJobs(); };
  $('jobs-today').onchange = (event) => {
    jobsState.todayOnly = event.target.checked;
    localStorage.setItem('jobsTodayOnly', jobsState.todayOnly ? '1' : '');
    loadJobs();
  };
  $('jobs-only-geo').onchange = (event) => {
    jobsState.onlyGeo = event.target.checked;
    if (jobsState.onlyGeo) { jobsState.noGeo = false; $('jobs-no-geo').checked = false; }
    loadJobs();
  };
  $('jobs-no-geo').onchange = (event) => {
    jobsState.noGeo = event.target.checked;
    if (jobsState.noGeo) { jobsState.onlyGeo = false; $('jobs-only-geo').checked = false; }
    loadJobs();
  };
  $('jobs-with-contact').onchange = (event) => { jobsState.withContact = event.target.checked; loadJobs(); };

  const patch = async (payload) => {
    try {
      applyJobsStatus(await api('PATCH', '/api/jobs/settings', payload));
    } catch (error) { toast(error.message, 'error'); }
  };
  $('jobs-use-llm').onchange = (event) => patch({ use_llm: event.target.checked });
  $('jobs-geocode').onchange = (event) => patch({ geocode: event.target.checked });
  $('jobs-auto').onchange = (event) => {
    const on = event.target.checked;
    patch({ auto_collect: on });
    toast(on
      ? 'Слежение включено: разбираю новые сообщения и то, что вышло за это время'
      : 'Слежение выключено: разбор только по кнопке «Обновить»', 'ok');
  };
  $('jobs-limit').onchange = (event) => patch({ limit: Number(event.target.value) });
  $('jobs-sources-save').onclick = () => patch({
    sources: $('jobs-sources').value.split(',').map((s) => s.trim()).filter(Boolean),
  });
}

initJobs();
