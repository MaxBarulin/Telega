/* Telegram LLM Bridge — веб-интерфейс (vanilla JS, без зависимостей). */

const $ = (id) => document.getElementById(id);

const state = {
  token: new URLSearchParams(location.search).get('token') || localStorage.getItem('token') || '',
  status: null,
  settings: null,
  chats: [],
  activeChat: null,
  messages: [],
  suggestions: {},   // chat_id -> suggestion
  filter: '',
  kind: 'private',   // какие диалоги показывать: private | group | channel | all
  total: 0,          // сколько всего подходит под фильтр
  loaded: 0,         // сколько диалогов прочитано с сервера
  searchTimer: null,
  ws: null,
  wsRetry: 0,
};

if (state.token) localStorage.setItem('token', state.token);

/* ---------- утилиты ---------- */

async function api(method, path, body) {
  const headers = { 'Content-Type': 'application/json' };
  if (state.token) headers['X-Auth-Token'] = state.token;

  const response = await fetch(path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });

  let payload = null;
  const text = await response.text();
  if (text) {
    try { payload = JSON.parse(text); } catch { payload = { detail: text }; }
  }
  if (!response.ok) {
    const detail = payload && (payload.detail || payload.message);
    throw new Error(typeof detail === 'string' ? detail : `HTTP ${response.status}`);
  }
  return payload;
}

function toast(message, kind = '') {
  const node = document.createElement('div');
  node.className = `toast ${kind}`;
  node.textContent = message;
  $('toasts').appendChild(node);
  setTimeout(() => node.remove(), kind === 'error' ? 9000 : 4000);
}

function show(id, visible) { $(id).classList.toggle('hidden', !visible); }

function plural(count, one, few, many) {
  const mod100 = count % 100;
  if (mod100 >= 11 && mod100 <= 14) return many;
  const mod10 = count % 10;
  if (mod10 === 1) return one;
  if (mod10 >= 2 && mod10 <= 4) return few;
  return many;
}

function initials(title) {
  return (title || '?').trim().split(/\s+/).slice(0, 2).map((w) => w[0]).join('').toUpperCase();
}

function formatFullTime(iso) {
  if (!iso) return '';
  return new Date(iso).toLocaleString('ru-RU', {
    day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit',
  });
}

function formatTime(iso) {
  if (!iso) return '';
  const date = new Date(iso);
  const today = new Date();
  const sameDay = date.toDateString() === today.toDateString();
  return sameDay
    ? date.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })
    : date.toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
}

/* ---------- статус и маршрутизация экранов ---------- */

function applyStatus(status) {
  state.status = status;
  const pill = $('tg-status');

  show('not-configured', !status.configured);
  if (!status.configured) {
    $('not-configured-error').textContent = status.error || '';
    show('app', false);
    show('login', false);
    return;
  }

  show('login', !status.authorized);
  show('app', status.authorized);

  if (status.authorized) {
    pill.className = 'pill pill-ok';
    pill.textContent = `Telegram: ${status.me.title}`;
  } else {
    pill.className = 'pill pill-bad';
    pill.textContent = 'Telegram: нет входа';
  }
}

/* ---------- чаты ---------- */

async function loadChats(options = {}) {
  const params = new URLSearchParams({ kind: state.kind, limit: '500' });
  if (state.filter) params.set('query', state.filter);
  if (options.refresh) params.set('refresh', '1');

  setListNote(options.refresh ? 'перечитываю список у Telegram…' : 'загружаю…');
  try {
    const data = await api('GET', `/api/chats?${params}`);
    state.chats = data.chats;
    state.total = data.total;
    state.loaded = data.loaded;
    renderChats();
  } catch (error) {
    setListNote('');
    toast(`Не удалось загрузить чаты: ${error.message}`, 'error');
  }
}

function setListNote(text) {
  const note = $('list-status');
  note.textContent = text;
  note.classList.toggle('hidden', !text);
}

// Список фильтруется по типу на сервере, поэтому сообщение из чата другого типа
// не должно каждый раз перезагружать список.
let reloadPending = 0;
function scheduleChatsReload() {
  const now = Date.now();
  if (now - reloadPending < 15000) return;
  reloadPending = now;
  loadChats();
}

function renderChats() {
  const list = $('chat-list');
  list.textContent = '';

  if (!state.chats.length) {
    setListNote(state.filter ? 'ничего не найдено' : 'диалогов этого типа нет');
    return;
  }

  const shown = state.chats.length;
  setListNote(
    (state.total > shown ? `показано ${shown} из ${state.total}` : `${shown} ${plural(shown, 'чат', 'чата', 'чатов')}`)
    + (state.loaded ? ` · всего диалогов ${state.loaded}` : '')
  );

  let searchNoteAdded = false;
  state.chats
    .forEach((chat) => {
      if (chat.from_search && !searchNoteAdded) {
        searchNoteAdded = true;
        const note = document.createElement('div');
        note.className = 'list-note';
        note.textContent = 'переписки ещё нет';
        list.appendChild(note);
      }
      const item = document.createElement('div');
      item.className = 'chat-item' + (state.activeChat && chat.id === state.activeChat.id ? ' active' : '');
      item.onclick = () => selectChat(chat.id);

      const avatar = document.createElement('div');
      avatar.className = 'avatar';
      avatar.textContent = initials(chat.title);

      const body = document.createElement('div');
      body.className = 'chat-item-body';

      const titleRow = document.createElement('div');
      titleRow.className = 'chat-item-title';
      const name = document.createElement('span');
      name.className = 'chat-item-name';
      name.textContent = chat.title;
      titleRow.appendChild(name);

      if (chat.mode && chat.mode !== 'off') {
        const dot = document.createElement('span');
        dot.className = `mode-dot mode-${chat.mode}`;
        dot.title = chat.mode === 'auto' ? 'Авто-ответы' : 'Подсказки';
        titleRow.appendChild(dot);
      }
      if (chat.unread_count) {
        const badge = document.createElement('span');
        badge.className = 'badge';
        badge.textContent = chat.unread_count;
        titleRow.appendChild(badge);
      }

      const preview = document.createElement('div');
      preview.className = 'chat-item-preview';
      preview.textContent = chat.last_message || (chat.username ? `@${chat.username}` : '—');

      body.append(titleRow, preview);
      item.append(avatar, body);
      list.appendChild(item);
    });
}

async function selectChat(chatId) {
  try {
    const chat = await api('GET', `/api/chats/${encodeURIComponent(chatId)}`);
    state.activeChat = chat;
    show('chat-empty', false);
    show('chat-view', true);

    $('chat-title').textContent = chat.title;
    $('chat-subtitle').textContent = `${chat.type} · ${chat.id}` + (chat.username ? ` · @${chat.username}` : '');
    $('mode-select').value = chat.mode || 'off';

    renderChats();
    await loadMessages();
    renderSuggestion();

    const badge = state.chats.find((c) => c.id === chat.id);
    if (badge) { badge.unread_count = 0; renderChats(); }
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function loadMessages() {
  if (!state.activeChat) return;
  try {
    const data = await api('GET', `/api/chats/${encodeURIComponent(state.activeChat.id)}/messages?limit=60`);
    state.messages = data.messages;
    renderMessages();
  } catch (error) {
    toast(`Не удалось загрузить сообщения: ${error.message}`, 'error');
  }
}

function renderMessages() {
  const box = $('messages');
  box.textContent = '';
  state.messages.forEach((message) => box.appendChild(messageNode(message)));
  box.scrollTop = box.scrollHeight;
}

function messageNode(message) {
  const node = document.createElement('div');
  node.className = 'msg' + (message.out ? ' out' : '');
  node.dataset.id = message.id;

  const meta = document.createElement('div');
  meta.className = 'msg-meta';
  meta.textContent = `${message.sender_name} · ${formatTime(message.date)}`;
  node.appendChild(meta);

  if (message.has_media) {
    const media = document.createElement('div');
    media.className = 'msg-media';
    media.textContent = `📎 ${message.media_type || 'вложение'}`;
    node.appendChild(media);
  }
  if (message.text) {
    const text = document.createElement('div');
    text.className = 'msg-text';
    text.textContent = message.text;
    node.appendChild(text);
  }
  return node;
}

function appendMessage(message) {
  if (state.messages.some((m) => m.id === message.id)) return;
  state.messages.push(message);
  const box = $('messages');
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
  box.appendChild(messageNode(message));
  if (atBottom) box.scrollTop = box.scrollHeight;
}

/* ---------- подсказки ---------- */

function renderSuggestion() {
  const chatId = state.activeChat && state.activeChat.id;
  const suggestion = chatId ? state.suggestions[chatId] : null;
  show('suggestion-box', Boolean(suggestion));
  if (!suggestion) return;

  $('suggestion-text').value = suggestion.text;
  const meta = $('suggestion-meta');
  meta.textContent = `${suggestion.model} · ${suggestion.latency_ms} мс` + (suggestion.raw ? ' · почищено' : '');
  meta.title = suggestion.raw ? `До очистки:\n${suggestion.raw}` : '';
}

async function sendSuggestion() {
  const chatId = state.activeChat.id;
  const suggestion = state.suggestions[chatId];
  if (!suggestion) return;
  const button = $('btn-send-suggestion');
  button.disabled = true;
  try {
    await api('POST', `/api/suggestions/${suggestion.id}/approve`, { text: $('suggestion-text').value });
    delete state.suggestions[chatId];
    renderSuggestion();
  } catch (error) {
    toast(error.message, 'error');
  } finally {
    button.disabled = false;
  }
}

async function discardSuggestion() {
  const chatId = state.activeChat.id;
  const suggestion = state.suggestions[chatId];
  if (!suggestion) return;
  try {
    await api('POST', `/api/suggestions/${suggestion.id}/discard`);
  } catch (error) {
    toast(error.message, 'error');
  }
  delete state.suggestions[chatId];
  renderSuggestion();
}

async function generate() {
  if (!state.activeChat) return;
  const button = $('btn-generate');
  button.disabled = true;
  button.textContent = 'Генерирую…';
  try {
    const suggestion = await api('POST', `/api/chats/${encodeURIComponent(state.activeChat.id)}/generate`, {});
    state.suggestions[suggestion.chat_id] = suggestion;
    renderSuggestion();
  } catch (error) {
    toast(error.message, 'error');
  } finally {
    button.disabled = false;
    button.textContent = 'Сгенерировать';
  }
}

/* ---------- отправка вручную ---------- */

async function sendManual() {
  if (!state.activeChat) return;
  const field = $('composer-text');
  const text = field.value.trim();
  if (!text) return;
  field.value = '';
  try {
    const message = await api('POST', `/api/chats/${encodeURIComponent(state.activeChat.id)}/messages`, { text });
    appendMessage(message);
  } catch (error) {
    field.value = text;
    toast(error.message, 'error');
  }
}

/* ---------- настройки ---------- */

function applySettings(settings) {
  state.settings = settings;

  const select = $('provider-select');
  select.textContent = '';
  settings.providers.forEach((provider) => {
    const option = document.createElement('option');
    option.value = provider.id;
    option.textContent = provider.label;
    select.appendChild(option);
  });
  select.value = settings.active_provider;

  const generation = settings.generation;
  $('gen-temperature').value = generation.temperature;
  $('gen-top-p').value = generation.top_p;
  $('gen-max-tokens').value = generation.max_tokens;
  $('gen-history').value = generation.history_limit;
  $('gen-timeout').value = generation.timeout_seconds;
  $('gen-strip').checked = generation.strip_reasoning;
  $('gen-prompt').value = generation.system_prompt;

  const behaviour = settings.behaviour;
  $('beh-debounce').value = behaviour.debounce_seconds;
  $('beh-jitter').value = behaviour.reply_jitter_seconds;
  $('beh-typing').checked = behaviour.typing_simulation;
  $('beh-read').checked = behaviour.mark_as_read;
  $('beh-reply').checked = behaviour.reply_to_message;
  $('beh-memory').checked = behaviour.memory_autoupdate;
  $('beh-mimic').checked = behaviour.mimic_style;
  $('beh-humanize').checked = behaviour.humanize;
  $('beh-split').checked = behaviour.split_long_replies;

  renderProviders();
}

function renderProviders() {
  const box = $('providers');
  box.textContent = '';

  state.settings.providers.forEach((provider) => {
    const card = document.createElement('div');
    card.className = 'provider' + (provider.id === state.settings.active_provider ? ' active' : '');

    const head = document.createElement('div');
    head.className = 'provider-head';
    const name = document.createElement('div');
    name.className = 'provider-name';
    name.textContent = provider.label + (provider.id === state.settings.active_provider ? ' · активен' : '');
    head.appendChild(name);

    const actions = document.createElement('div');
    actions.style.display = 'flex';
    actions.style.gap = '6px';

    if (provider.id !== state.settings.active_provider) {
      const activate = document.createElement('button');
      activate.className = 'btn btn-ghost';
      activate.textContent = 'Сделать активным';
      activate.onclick = () => patchBehaviour({ active_provider: provider.id });
      actions.appendChild(activate);
    }

    const test = document.createElement('button');
    test.className = 'btn btn-ghost';
    test.textContent = 'Проверить';
    test.onclick = () => testProvider(provider.id);
    actions.appendChild(test);

    if (!provider.builtin) {
      const remove = document.createElement('button');
      remove.className = 'btn btn-ghost btn-danger';
      remove.textContent = 'Удалить';
      remove.onclick = async () => {
        try {
          await api('DELETE', `/api/settings/providers/${provider.id}`);
          toast('Провайдер удалён', 'ok');
        } catch (error) { toast(error.message, 'error'); }
      };
      actions.appendChild(remove);
    }
    head.appendChild(actions);

    const grid = document.createElement('div');
    grid.className = 'grid-form';
    const fields = {
      base_url: mkField('Base URL', provider.base_url),
      model: mkField('Модель', provider.model),
      api_key: mkField(
        provider.has_key ? `API-ключ (сохранён ${provider.key_preview})` : 'API-ключ',
        '',
        'password',
        provider.has_key ? 'оставьте пустым, чтобы не менять' : (provider.needs_key ? 'обязателен' : 'не требуется'),
      ),
    };
    Object.values(fields).forEach((field) => grid.appendChild(field.label));

    const save = document.createElement('button');
    save.className = 'btn btn-primary';
    save.style.marginTop = '10px';
    save.textContent = 'Сохранить';
    save.onclick = async () => {
      const payload = {
        base_url: fields.base_url.input.value.trim(),
        model: fields.model.input.value.trim(),
      };
      const key = fields.api_key.input.value;
      if (key) payload.api_key = key;
      try {
        await api('PATCH', `/api/settings/providers/${provider.id}`, payload);
        fields.api_key.input.value = '';
        toast('Провайдер сохранён', 'ok');
      } catch (error) { toast(error.message, 'error'); }
    };

    card.append(head, grid, save);
    box.appendChild(card);
  });
}

function mkField(labelText, value, type = 'text', placeholder = '') {
  const label = document.createElement('label');
  label.textContent = labelText;
  const input = document.createElement('input');
  input.type = type;
  input.value = value;
  input.placeholder = placeholder;
  label.appendChild(input);
  return { label, input };
}

async function patchBehaviour(payload) {
  try {
    applySettings(await api('PATCH', '/api/settings/behaviour', payload));
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function testProvider(providerId) {
  const id = providerId || state.settings.active_provider;
  toast(`Проверяю ${id}…`);
  try {
    const result = await api('POST', `/api/settings/providers/${id}/test`);
    const note = result.model_available ? '' : '\n⚠ Заданной модели нет в списке провайдера.';
    toast(`${id}: связь есть, ${result.latency_ms} мс, моделей: ${result.models.length}${note}`, 'ok');
  } catch (error) {
    toast(`${id}: ${error.message}`, 'error');
  }
}

async function saveSettings() {
  const generation = {
    temperature: Number($('gen-temperature').value),
    top_p: Number($('gen-top-p').value),
    max_tokens: Number($('gen-max-tokens').value),
    history_limit: Number($('gen-history').value),
    timeout_seconds: Number($('gen-timeout').value),
    strip_reasoning: $('gen-strip').checked,
    system_prompt: $('gen-prompt').value,
  };
  const behaviour = {
    debounce_seconds: Number($('beh-debounce').value),
    reply_jitter_seconds: Number($('beh-jitter').value),
    typing_simulation: $('beh-typing').checked,
    mark_as_read: $('beh-read').checked,
    reply_to_message: $('beh-reply').checked,
    memory_autoupdate: $('beh-memory').checked,
    mimic_style: $('beh-mimic').checked,
    humanize: $('beh-humanize').checked,
    split_long_replies: $('beh-split').checked,
  };
  try {
    await api('PATCH', '/api/settings/generation', generation);
    applySettings(await api('PATCH', '/api/settings/behaviour', behaviour));
    $('settings-status').textContent = 'Сохранено';
    setTimeout(() => { $('settings-status').textContent = ''; }, 2500);
  } catch (error) {
    toast(error.message, 'error');
  }
}

/* ---------- память ---------- */

async function openMemory() {
  if (!state.activeChat) return;
  try {
    const data = await api('GET', `/api/chats/${encodeURIComponent(state.activeChat.id)}/memory`);
    $('memory-text').value = data.content;
    show('memory-modal', true);
  } catch (error) {
    toast(error.message, 'error');
  }
}

/* ---------- WebSocket ---------- */

function connectWS() {
  const protocol = location.protocol === 'https:' ? 'wss' : 'ws';
  const query = state.token ? `?token=${encodeURIComponent(state.token)}` : '';
  const socket = new WebSocket(`${protocol}://${location.host}/ws${query}`);
  state.ws = socket;

  socket.onopen = () => { state.wsRetry = 0; };
  socket.onclose = () => {
    state.wsRetry = Math.min(state.wsRetry + 1, 10);
    setTimeout(connectWS, 500 * state.wsRetry);
  };
  socket.onmessage = (event) => handleEvent(JSON.parse(event.data));
}

function handleEvent(event) {
  const { type, data } = event;

  // События вкладки «Подработки» обрабатывает jobs.js.
  if (typeof handleJobEvent === 'function' && handleJobEvent(event)) return;

  if (type === 'status') { applyStatus(data); if (data.authorized) loadChats(); return; }
  if (type === 'settings') { applySettings(data); return; }
  if (type === 'ping') return;

  if (type === 'message') {
    const chat = state.chats.find((c) => c.id === data.chat_id);
    if (chat) {
      chat.last_message = data.text || '[вложение]';
      if (!data.out && (!state.activeChat || state.activeChat.id !== data.chat_id)) {
        chat.unread_count = (chat.unread_count || 0) + 1;
      }
      renderChats();
    } else if (!data.out) {
      scheduleChatsReload();
    }
    if (state.activeChat && state.activeChat.id === data.chat_id) appendMessage(data);
    return;
  }

  if (type === 'suggestion') {
    state.suggestions[data.chat_id] = data;
    if (state.activeChat && state.activeChat.id === data.chat_id) renderSuggestion();
    else toast(`Готова подсказка для чата ${chatName(data.chat_id)}`);
    return;
  }

  if (type === 'suggestion.resolved') {
    Object.entries(state.suggestions).forEach(([chatId, suggestion]) => {
      if (suggestion.id === data.id) delete state.suggestions[chatId];
    });
    renderSuggestion();
    return;
  }

  if (type === 'chats.loading') {
    if (data.loading) {
      setListNote('читаю список диалогов у Telegram…');
    } else if (data.total !== undefined) {
      loadChats();
    }
    return;
  }

  if (type === 'chats.stale') {
    // Сообщение из чата, которого нет в кэше, — список пора перечитать.
    scheduleChatsReload();
    return;
  }

  if (type === 'chat.config') {
    const chat = state.chats.find((c) => c.id === data.chat_id);
    if (chat) { chat.mode = data.mode; renderChats(); }
    return;
  }

  if (type === 'memory.updated' && data.facts && data.facts.length) {
    toast(`Запомнил: ${data.facts.join('; ')}`, 'ok');
    return;
  }

  if (type === 'error') {
    toast(`${chatName(data.chat_id)}: ${data.message}`, 'error');
  }
}

function chatName(chatId) {
  const chat = state.chats.find((c) => c.id === chatId);
  return chat ? chat.title : chatId;
}

/* ---------- вход ---------- */

function loginError(message) {
  const node = $('login-error');
  node.textContent = message || '';
  show('login-error', Boolean(message));
}

async function sendCode() {
  loginError('');
  try {
    await api('POST', '/api/auth/send-code', { phone: $('login-phone').value });
    show('login-step-phone', false);
    show('login-step-code', true);
    $('login-hint').textContent = 'Код отправлен в Telegram (в чат «Telegram» на другом устройстве).';
    $('login-code').focus();
  } catch (error) { loginError(error.message); }
}

async function signIn(withPassword) {
  loginError('');
  const payload = withPassword
    ? { password: $('login-password').value }
    : { code: $('login-code').value };
  try {
    const result = await api('POST', '/api/auth/sign-in', payload);
    if (result.password_required) {
      show('login-step-code', false);
      show('login-step-password', true);
      $('login-hint').textContent = 'Включена двухфакторная защита — введите пароль.';
      $('login-password').focus();
      return;
    }
    if (result.session_string) {
      console.info('Новая строка сессии (сохраните в .env):', result.session_string);
      toast('Вход выполнен. Строка сессии выведена в консоль браузера.', 'ok');
    }
    applyStatus(await api('GET', '/api/auth/status'));
    await loadChats();
  } catch (error) { loginError(error.message); }
}

/* ---------- инициализация ---------- */

function bindEvents() {
  $('btn-settings').onclick = () => show('settings-modal', true);
  $('btn-test').onclick = () => testProvider();
  $('btn-save-settings').onclick = saveSettings;
  $('btn-default-prompt').onclick = () => {
    if (!state.settings || !state.settings.default_system_prompt) return;
    $('gen-prompt').value = state.settings.default_system_prompt;
    toast('Стандартный промпт подставлен — не забудьте «Сохранить»');
  };
  $('provider-select').onchange = (event) => patchBehaviour({ active_provider: event.target.value });

  document.querySelectorAll('[data-close]').forEach((button) => {
    button.onclick = () => show(button.dataset.close, false);
  });

  $('btn-refresh-chats').onclick = () => loadChats({ refresh: true });

  $('chat-search').oninput = (event) => {
    state.filter = event.target.value.trim();
    // Поиск идёт на сервере: по всему списку диалогов, а не по видимой странице,
    // плюс по контактам, с которыми переписки ещё нет.
    clearTimeout(state.searchTimer);
    state.searchTimer = setTimeout(() => loadChats(), 250);
  };

  $('chat-filters').onclick = (event) => {
    const button = event.target.closest('.chip');
    if (!button) return;
    state.kind = button.dataset.kind;
    document.querySelectorAll('#chat-filters .chip')
      .forEach((chip) => chip.classList.toggle('active', chip === button));
    loadChats();
  };

  $('mode-select').onchange = async (event) => {
    try {
      await api('PATCH', `/api/chats/${encodeURIComponent(state.activeChat.id)}/config`, { mode: event.target.value });
      const chat = state.chats.find((c) => c.id === state.activeChat.id);
      if (chat) { chat.mode = event.target.value; renderChats(); }
    } catch (error) { toast(error.message, 'error'); }
  };

  $('btn-generate').onclick = generate;
  $('btn-regenerate').onclick = generate;
  $('btn-send-suggestion').onclick = sendSuggestion;
  $('btn-discard').onclick = discardSuggestion;
  $('btn-send').onclick = sendManual;

  $('composer-text').onkeydown = (event) => {
    if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); sendManual(); }
  };
  $('suggestion-text').onkeydown = (event) => {
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) { event.preventDefault(); sendSuggestion(); }
  };

  $('btn-memory').onclick = openMemory;
  $('btn-save-memory').onclick = async () => {
    try {
      await api('PUT', `/api/chats/${encodeURIComponent(state.activeChat.id)}/memory`, { content: $('memory-text').value });
      show('memory-modal', false);
      toast('Память сохранена', 'ok');
    } catch (error) { toast(error.message, 'error'); }
  };
  $('btn-clear-memory').onclick = async () => {
    try {
      await api('DELETE', `/api/chats/${encodeURIComponent(state.activeChat.id)}/memory`);
      $('memory-text').value = '';
      toast('Память очищена', 'ok');
    } catch (error) { toast(error.message, 'error'); }
  };

  $('btn-send-code').onclick = sendCode;
  $('btn-sign-in').onclick = () => signIn(false);
  $('btn-sign-in-2fa').onclick = () => signIn(true);
  $('login-phone').onkeydown = (event) => { if (event.key === 'Enter') sendCode(); };
  $('login-code').onkeydown = (event) => { if (event.key === 'Enter') signIn(false); };
  $('login-password').onkeydown = (event) => { if (event.key === 'Enter') signIn(true); };

  $('btn-add-provider').onclick = async () => {
    const payload = {
      id: $('np-id').value.trim(),
      label: $('np-label').value.trim() || $('np-id').value.trim(),
      base_url: $('np-base').value.trim(),
      model: $('np-model').value.trim(),
      api_key: $('np-key').value,
      needs_key: Boolean($('np-key').value),
    };
    try {
      await api('POST', '/api/settings/providers', payload);
      ['np-id', 'np-label', 'np-base', 'np-model', 'np-key'].forEach((id) => { $(id).value = ''; });
      toast('Провайдер добавлен', 'ok');
    } catch (error) { toast(error.message, 'error'); }
  };
}

async function init() {
  bindEvents();
  try {
    applyStatus(await api('GET', '/api/auth/status'));
    applySettings(await api('GET', '/api/settings'));
    if (state.status.authorized) await loadChats();
  } catch (error) {
    toast(`Сервер недоступен: ${error.message}`, 'error');
  }
  connectWS();
}

init();
