'use strict';

const { invoke, Channel } = window.__TAURI__.core;
const $ = id => document.getElementById(id);
const templates = [
  'Определи вид документа, заголовок, авторов, год, темы и статус полноты (полный, черновик, фрагмент, неясно). Укажи основания, а неизвестные сведения пометь как неизвестные.',
  'Кратко опиши содержание документа и перечисли его основные мысли.',
  'Заполни библиотечную карточку: название, авторы, год, издательство или журнал, ISBN или DOI, темы и аннотация. Укажи, какие сведения подтверждены текстом.',
  '',
];
const categoryKeys = ['', 'library', 'trash', 'review', 'done'];
const categoryLabels = ['Все ожидающие', 'Сохранить', 'К удалению', 'На проверку', 'Выполнено'];
const review = $('review');
const settings = $('settings');
const toggle = $('settings-toggle');
const actions = ['library', 'trash', 'review'];
let busy = false;
let moving = false;
let reviewState;
let reviewOpener;
let currentSound;
let soundTimer;
let statusTimer;
let altAlone = false;

function setMenu(open, restore = true) {
  toggle.setAttribute('aria-expanded', String(open));
  settings.hidden = !open;
  if (open) (settings.querySelector(':enabled') ?? toggle).focus();
  else if (restore) toggle.focus();
}

toggle.addEventListener('click', () => setMenu(settings.hidden));
document.addEventListener('keydown', event => {
  if (event.key === 'Alt' && !event.repeat) {
    altAlone = !event.ctrlKey && !event.metaKey && !event.shiftKey && !review.open;
    return;
  }
  altAlone = false;
  if (review.open || settings.hidden) return;
  if (event.key === 'Escape') {
    event.preventDefault();
    setMenu(false);
  }
});
document.addEventListener('keyup', event => {
  if (event.key !== 'Alt' || !altAlone) return;
  altAlone = false;
  event.preventDefault();
  setMenu(settings.hidden);
});
window.addEventListener('blur', () => { altAlone = false; });
document.addEventListener('focusin', event => {
  if (!settings.hidden && !$('menu-strip').contains(event.target)) setMenu(false, false);
});
document.addEventListener('pointerdown', event => {
  if (!settings.hidden && !$('menu-strip').contains(event.target)) {
    setMenu(false, settings.contains(document.activeElement));
  }
});

function play(name) {
  if (!$('sounds').checked) return;
  currentSound?.pause();
  currentSound = new Audio('sounds/' + name + '.wav');
  currentSound.play().catch(() => {});
}

function beginSound() {
  play('start');
  soundTimer = setInterval(() => play('wait'), 10000);
}

function endSound(ok) {
  clearInterval(soundTimer);
  play(ok ? 'done' : 'error');
}

$('sounds').checked = localStorage.getItem('sounds') !== 'off';
$('abbyy').checked = localStorage.getItem('abbyy') === 'on';
$('sounds').addEventListener('change', () => {
  localStorage.setItem('sounds', $('sounds').checked ? 'on' : 'off');
  if (!$('sounds').checked) currentSound?.pause();
});
$('abbyy').addEventListener('change', () => {
  localStorage.setItem('abbyy', $('abbyy').checked ? 'on' : 'off');
});

function controls() {
  for (const id of ['models', 'reconnect', 'choose-library', 'choose-file', 'choose-folder', 'tasks', 'open-review']) {
    $(id).disabled = busy;
  }
  $('prompt').readOnly = busy;
  $('run').disabled = busy || !$('models').value;
  $('save').disabled = busy || !$('result').value;
}

function status(text, immediate = true) {
  clearTimeout(statusTimer);
  if (immediate) $('status').textContent = text;
  else statusTimer = setTimeout(() => { $('status').textContent = text; }, 250);
}

function setModels({ installed, preferred }) {
  const selected = $('models').value || localStorage.getItem('model') || preferred;
  $('models').replaceChildren(new Option('Выберите установленную модель', ''), ...installed.map(name => new Option(name, name)));
  $('models').value = installed.includes(selected) ? selected : '';
  if (!installed.length) status('Ollama запущена. Загрузите локальную модель и повторите проверку.');
  else if (!$('models').value) status('Модель ' + selected + ' отсутствует. Выберите установленную модель в настройках.');
  else status('Ollama готова. Выберите задание и нажмите «Выполнить».');
}

async function send(operation, fields = {}, receive = () => {}) {
  const events = new Channel();
  let failed = false;
  events.onmessage = ({ kind, value }) => {
    if (kind === 'error') {
      failed = true;
      $(review.open ? 'review-error' : 'error').textContent = value;
    } else {
      receive(kind, value);
    }
  };
  await invoke('engine', {
    library: $('library').value,
    abbyy: $('abbyy').checked,
    request: { operation, ...fields },
    events,
  });
  return !failed;
}

async function task(work, opener = document.activeElement) {
  if (busy) return;
  busy = true;
  $('error').textContent = '';
  controls();
  try {
    await work(opener);
  } catch (error) {
    $('error').textContent = String(error);
  } finally {
    busy = false;
    controls();
    if (!review.open && document.activeElement === document.body && opener instanceof HTMLElement) {
      if (opener.closest('[hidden]') || opener.disabled) {
        (opener.closest('#settings') ? toggle : $('open-review')).focus();
      } else {
        opener.focus();
      }
    }
  }
}

const choose = mode => invoke('pick_path', { mode, directory: $('library').value });

async function connect() {
  status('Проверяю локальную Ollama…');
  const ok = await send('connect', {}, (kind, value) => {
    if (kind === 'models') setModels(value);
  });
  if (!ok) {
    $('models').replaceChildren(new Option('Модели недоступны', ''));
    status('');
  }
}

$('reconnect').addEventListener('click', () => task(connect));
$('choose-library').addEventListener('click', () => task(async () => {
  const folder = await choose('library');
  if (!folder || folder === $('library').value) return;
  $('library').value = folder;
  localStorage.setItem('library', folder);
  $('document').value = '';
  $('result').value = '';
  await connect();
}));
for (const mode of ['file', 'folder']) {
  $('choose-' + mode).addEventListener('click', () => task(async () => {
    const path = await choose(mode);
    if (!path) return;
    await send('pick', { path }, (kind, value) => {
      if (kind !== 'selected') return;
      $('document').value = value;
      status(mode === 'file' ? 'Документ выбран.' : 'Папка выбрана. Задание будет выполнено отдельно для каждого файла.');
    });
  }));
}
$('models').addEventListener('change', () => {
  localStorage.setItem('model', $('models').value);
  if ($('models').value) status('Выбрана модель ' + $('models').value + '.');
  controls();
});
$('prompt').value = templates[0];
$('tasks').addEventListener('change', () => { $('prompt').value = templates[$('tasks').selectedIndex]; });

$('run').addEventListener('click', () => task(async opener => {
  const instruction = $('prompt').value.trim();
  if (!instruction) {
    $('error').textContent = 'Введите задание.';
    $('prompt').focus();
    return;
  }
  $('result').value = '';
  beginSound();
  let finished = false;
  let nextReview;
  try {
    await send('run', { path: $('document').value, instruction, model: $('models').value }, (kind, value) => {
      if (kind === 'status') status(value, false);
      if (kind === 'append') $('result').value += value;
      if (kind === 'review') nextReview = value;
      if (kind === 'finished') {
        endSound(value);
        finished = true;
      }
    });
    if (nextReview) showReview(nextReview, opener);
  } finally {
    if (!finished) endSound(false);
    if ($('error').textContent) status('');
  }
}));
$('save').addEventListener('click', () => task(async () => {
  const path = await choose('save');
  if (path) await send('save', { path, text: $('result').value }, (kind, value) => { if (kind === 'status') status(value); });
}));
$('open-review').addEventListener('click', () => task(async opener => {
  await send('latest', {}, (kind, value) => { if (kind === 'review') showReview(value, opener); });
}));

function inGroup(item, key) {
  return key === 'done' ? Boolean(item.done) : !item.done && (!key || item.category === key);
}

function renderCategories(index) {
  $('categories').replaceChildren(...categoryKeys.map((key, i) => new Option(
    categoryLabels[i] + ' (' + reviewState.items.filter(item => inGroup(item, key)).length + ')',
    key,
  )));
  $('categories').selectedIndex = index;
}

function renderEntries(previousIndex = 0) {
  const matches = reviewState.items.filter(item => inGroup(item, $('categories').value));
  $('entries').replaceChildren(...matches.map(item => new Option(
    (item.done || categoryLabels[categoryKeys.indexOf(item.category)]) + ' · ' + item.title, item.id,
  )));
  $('entries').selectedIndex = Math.min(previousIndex, matches.length - 1);
  entryDetails();
}

function selectedEntry() {
  return reviewState.items.find(item => item.id === $('entries').value);
}

function entryDetails() {
  const item = selectedEntry();
  $('entry-title').textContent = item?.title ?? 'Нет позиций в этом разделе';
  $('details').value = item ? [
    item.detail, 'Файл: ' + item.name,
    item.collection && 'Коллекция: ' + item.collection,
    item.done && 'Решение: ' + item.done,
  ].filter(Boolean).join('\n') : '';
  for (const action of actions) $('move-' + action).disabled = moving || !item || Boolean(item.done);
  for (const id of ['entries', 'categories', 'close-review']) $(id).disabled = moving;
}

function showReview(state, opener) {
  if (!settings.hidden) setMenu(false, false);
  reviewState = state;
  reviewOpener = opener;
  $('review-status').textContent = '';
  $('review-error').textContent = '';
  renderCategories(0);
  renderEntries();
  review.showModal();
  $('categories').focus();
}

$('categories').addEventListener('change', () => {
  renderEntries();
  $('review-status').textContent = $('entries').length ? '' : 'Нет позиций в этом разделе.';
});
$('entries').addEventListener('change', entryDetails);
$('close-review').addEventListener('click', () => { if (!moving) review.close(); });
review.addEventListener('cancel', event => { if (moving) event.preventDefault(); });
review.addEventListener('close', () => {
  status('Экран решений можно снова открыть кнопкой «Решения по файлам…».');
  (reviewOpener?.disabled ? $('open-review') : reviewOpener)?.focus();
});

for (const action of actions) {
  $('move-' + action).addEventListener('click', async () => {
    const item = selectedEntry();
    if (moving || !item || item.done) return;
    const index = $('entries').selectedIndex;
    const filter = $('categories').selectedIndex;
    moving = true;
    entryDetails();
    $('review-error').textContent = '';
    $('review-status').textContent = 'Выполняю выбранное действие…';
    beginSound();
    let ok = false;
    try {
      ok = await send('apply', { session: reviewState.session, item: item.id, action }, (kind, value) => {
        if (kind === 'review') reviewState = value;
      });
      if (ok) {
        renderCategories(filter);
        renderEntries(index);
        $('review-status').textContent = 'Готово: ' + item.name;
      } else {
        $('review-status').textContent = '';
      }
    } catch (error) {
      $('review-status').textContent = '';
      $('review-error').textContent = String(error);
    } finally {
      endSound(ok);
      moving = false;
      entryDetails();
      ($('entries').length ? $('entries') : $('categories')).focus();
    }
  });
}

task(async () => {
  $('library').value = localStorage.getItem('library') || await invoke('default_library');
  await connect();
});

let availableUpdate;
let updating = false;

async function updateTask(install) {
  if (busy || moving || updating || (install && !availableUpdate)) return;
  updating = true;
  const opener = install ? $('install-update') : $('check-update');
  const announcement = $('update-status');
  const text = value => {
    announcement.textContent = value;
    status(value);
  };
  $('check-update').setAttribute('aria-disabled', 'true');
  $('install-update').setAttribute('aria-disabled', 'true');
  busy = true;
  controls();
  try {
    if (install) {
      text('Скачиваю и устанавливаю версию ' + availableUpdate + '…');
      await invoke('install_update', { version: availableUpdate });
    } else {
      text('Проверяю обновления…');
      availableUpdate = await invoke('check_update');
      $('install-update').hidden = !availableUpdate;
      text(availableUpdate
        ? 'Доступна версия ' + availableUpdate + '. Выберите «Установить обновление».'
        : 'Установлена последняя версия.');
    }
  } catch (error) {
    text('Обновление недоступно. ' + String(error));
  } finally {
    updating = false;
    busy = false;
    controls();
    $('check-update').removeAttribute('aria-disabled');
    $('install-update').removeAttribute('aria-disabled');
    if (!settings.hidden && document.activeElement === document.body) opener.focus();
  }
}

$('check-update').addEventListener('click', () => updateTask(false));
$('install-update').addEventListener('click', () => updateTask(true));
