let resultText = '';
function resetResult() {
  resultText = '';
  document.getElementById('result').replaceChildren();
}
function appendResult(value, heading = false) {
  resultText += heading ? value + '\n' : value;
  const element = document.createElement(heading ? 'h3' : 'div');
  element.textContent = value;
  document.getElementById('result').append(element);
}

'use strict';

const { invoke, Channel } = window.__TAURI__.core;
const { listen } = window.__TAURI__.event;
const $ = id => document.getElementById(id);
const templates = [
  'Определи вид документа, заголовок, авторов, год, темы и статус полноты (полный, черновик, фрагмент, неясно). Укажи основания, а неизвестные сведения пометь как неизвестные.',
  'Кратко опиши содержание документа и перечисли его основные мысли.',
  'Заполни библиотечную карточку: название, авторы, год, издательство или журнал, ISBN или DOI, темы и аннотация. Укажи, какие сведения подтверждены текстом.',
  '',
];
const categoryKeys = ['', 'library', 'trash', 'review', 'done'];
const categoryLabels = ['Все ожидающие', 'В библиотеку', 'Корзина', 'Ручная проверка', 'Выполнено'];
const review = $('review');
const catalog = $('author-catalog');
const settings = $('settings');
const actions = ['library', 'trash', 'review'];
let busy = false;
let connecting = false;
let managingModels = false;
let activeModel = '';
let lastModelList;
let diagnosedTag = '';
let moving = false;
let initializing = true;
let workspaceSupported = false;
let workspace;
let writingPreferences = Promise.resolve();
let settingsOpener;
let reviewState;
let reviewOpener;
let currentSound;
let soundTimer;
let statusTimer;

function openSettings(target) {
  if (!settings.open) {
    settingsOpener = document.activeElement;
    settings.showModal();
  }
  (target.disabled ? $('close-settings') : target).focus();
}

$('close-settings').addEventListener('click', () => settings.close());
settings.addEventListener('close', () => {
  if (settings.open || review.open || document.activeElement !== document.body) return;
  const opener = settingsOpener;
  (opener instanceof HTMLElement && opener !== document.body && !opener.disabled
    ? opener : $('document')).focus();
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
  if (workspace) persistPreferences();
  else localStorage.setItem('sounds', $('sounds').checked ? 'on' : 'off');
  if (!$('sounds').checked) currentSound?.pause();
});
$('abbyy').addEventListener('change', () => {
  if (workspace) persistPreferences();
  else localStorage.setItem('abbyy', $('abbyy').checked ? 'on' : 'off');
});

function controls() {
  const ready = !initializing && (!workspaceSupported || Boolean(workspace));
  for (const id of ['choose-library', 'tasks', 'reprocess-scope', 'create-workspace', 'attach-workspace', 'migrate-workspace']) {
    $(id).disabled = busy;
  }
  for (const id of ['choose-file', 'choose-folder', 'open-review', 'open-catalog', 'open-reclassification', 'open-history']) {
    $(id).disabled = busy || !ready;
  }
  $('model-group').disabled = busy || initializing;
  const modelBusy = connecting || managingModels || busy || initializing;
  $('reconnect').setAttribute('aria-disabled', String(modelBusy));
  $('activate-model').setAttribute('aria-disabled', String(modelBusy || !selectedModel()));
  $('show-model-catalog').setAttribute('aria-disabled', String(modelBusy));
  $('diagnose-model').setAttribute('aria-disabled', String(modelBusy || !$('model-tag').value.trim()));
  $('pull-model').setAttribute('aria-disabled', String(modelBusy || !diagnosedTag || diagnosedTag !== $('model-tag').value.trim()));
  $('prompt').readOnly = busy;
  $('run').disabled = busy || !ready || !activeModel || !$('document').value;
  $('reprocess').disabled = busy || !ready || !activeModel;
  $('save').disabled = busy || !resultText;
}

function status(text, immediate = true) {
  clearTimeout(statusTimer);
  if (immediate) $('status').textContent = text;
  else statusTimer = setTimeout(() => { $('status').textContent = text; }, 250);
}

function modelChoice() {
  return $('models').querySelector('input:checked') || $('models').querySelector('input');
}

function selectedModel() {
  return $('models').querySelector('input:checked')?.value || '';
}

function setModels({ installed, preferred }, retainSelection = true) {
  lastModelList = { installed, preferred };
  const configured = workspace ? workspace.preferences.model : localStorage.getItem('model');
  const previous = retainSelection ? selectedModel() : '';
  const selected = [previous, activeModel, configured, preferred].find(name => installed.includes(name)) || installed[0];
  const hadModelFocus = $('models').contains(document.activeElement);
  $('models').replaceChildren(...installed.map(name => {
    const option = document.createElement('label');
    const input = document.createElement('input');
    input.type = 'radio';
    input.name = 'installed-model';
    input.value = name;
    input.checked = name === selected;
    option.append(input, name);
    return option;
  }));
  if (!installed.length) $('models').textContent = 'Установленных моделей нет.';
  if (hadModelFocus) (modelChoice() || $('reconnect')).focus();
  activeModel = installed.includes(activeModel || configured) ? activeModel || configured : '';
  if (!installed.length) ollamaStatus('Ollama запущена. Загрузите локальную модель и повторите проверку.');
  else if (!activeModel) ollamaStatus('Найдено моделей: ' + installed.length + '. Выберите модель и подключите её.');
  else ollamaStatus('Подключена модель ' + activeModel + '.');
}

function ollamaStatus(text) {
  $('ollama-status').textContent = text;
  $('settings-ollama-status').textContent = text;
}

function showError(message) {
  $(review.open ? 'review-error' : catalog.open ? 'catalog-error' : settings.open ? 'settings-error' : 'error').textContent = message;
}

async function send(operation, fields = {}, receive = () => {}, reportError = showError,
                    context = { library: $('library').value, portable: Boolean(workspace) }) {
  const events = new Channel();
  let failed = false;
  events.onmessage = ({ kind, value }) => {
    if (kind === 'error') {
      failed = true;
      reportError(value);
    } else {
      receive(kind, value);
    }
  };
  await invoke('engine', {
    library: context.library,
    portable: context.portable,
    abbyy: $('abbyy').checked,
    request: { operation, ...fields },
    events,
  });
  return !failed;
}

async function task(work, opener = document.activeElement, restorePickerFocus = false) {
  if (busy) return;
  busy = true;
  $('error').textContent = '';
  $('settings-error').textContent = '';
  controls();
  try {
    await work(opener);
  } catch (error) {
    showError(String(error));
  } finally {
    busy = false;
    controls();
    if (!review.open && (restorePickerFocus || document.activeElement === document.body || document.activeElement === settings)
        && opener instanceof HTMLElement) {
      if (opener.closest('[hidden]') || opener.disabled) {
        (settings.open ? $('close-settings') : $('document')).focus();
      } else {
        (settings.open && !settings.contains(opener) ? $('close-settings') : opener).focus();
      }
    }
  }
}

function choose(mode) {
  let directory = $('library').value;
  if (workspace && ['file', 'folder'].includes(mode)) directory = workspace.inbox;
  if (workspace && ['save', 'save-csv'].includes(mode)) directory = workspace.reports;
  return invoke('pick_path', { mode, directory });
}

async function connect(focusChoice = false) {
  const library = $('library').value;
  if (connecting || managingModels) return;
  connecting = true;
  controls();
  ollamaStatus('Проверяю локальную Ollama…');
  const reportFailure = message => {
    if ($('library').value !== library) return;
    ollamaStatus(String(message));
  };
  try {
    await send('connect', {}, (kind, value) => {
      if (kind === 'models' && $('library').value === library) {
        setModels(value);
        if (focusChoice && settings.open && document.activeElement === $('reconnect')) modelChoice()?.focus();
      }
    }, reportFailure);
  } catch (error) {
    reportFailure(error);
  } finally {
    connecting = false;
    controls();
    if ($('library').value !== library) void connect();
  }
}

$('reconnect').addEventListener('click', () => {
  if ($('reconnect').getAttribute('aria-disabled') !== 'true') void libraryReady.then(() => connect(true));
});
$('choose-library').addEventListener('click', () => task(async () => {
  await libraryReady;
  const folder = await choose('library');
  if (!folder || folder === $('library').value) return;
  $('library').value = folder;
  localStorage.setItem('library', folder);
  $('document').value = '';
  resetResult();
  void connect();
}, $('choose-library'), true));

function selectDocument(mode, opener) {
  return task(async () => {
    await libraryReady;
    if (workspaceSupported && !workspace) {
      status('Сначала создайте или подключите рабочую папку HL.');
      $('create-workspace').focus();
      return;
    }
    const path = await choose(mode);
    if (!path) return;
    await send('pick', { path }, (kind, value) => {
      if (kind !== 'selected') return;
      $('document').value = value;
      status(mode === 'file' ? 'Документ выбран.' : 'Папка выбрана. Задание будет выполнено отдельно для каждого файла.');
    });
  }, opener, true);
}

for (const mode of ['file', 'folder']) {
  const button = $('choose-' + mode);
  button.addEventListener('click', () => selectDocument(mode, button));
}
$('models').addEventListener('change', () => {
  const model = selectedModel();
  if (model) ollamaStatus('Выбрана для подключения модель ' + model + '.');
  controls();
});

async function modelTask(trigger, operation, model, receive) {
  if (trigger.getAttribute('aria-disabled') === 'true') return;
  const library = $('library').value;
  managingModels = true;
  controls();
  $('settings-error').textContent = '';
  try {
    const ok = await send(operation, { model }, (kind, value) => {
      if ($('library').value !== library) return;
      if (kind === 'model-status') ollamaStatus(value);
      if (kind === 'model-progress') modelProgress(value);
      receive(kind, value);
    }, message => {
      if ($('library').value === library) ollamaStatus(String(message));
    });
    return ok && $('library').value === library;
  } catch (error) {
    if ($('library').value === library) ollamaStatus(String(error));
    return false;
  } finally {
    managingModels = false;
    controls();
  }
}

function activateModel(model, result) {
  activeModel = model;
  for (const input of $('models').querySelectorAll('input')) input.checked = input.value === model;
  if (workspace) persistPreferences();
  else localStorage.setItem('model', model);
  ollamaStatus('Подключена модель ' + model + '. ' + result);
  controls();
}

$('activate-model').addEventListener('click', async event => {
  const model = selectedModel();
  if (!model || event.currentTarget.getAttribute('aria-disabled') === 'true') return;
  ollamaStatus('Проверяю модель ' + model + '…');
  let result;
  if (await modelTask(event.currentTarget, 'model-test', model, (kind, value) => {
    if (kind === 'model-benchmark') result = value;
  }) && result) activateModel(model, result);
});

$('show-model-catalog').addEventListener('click', event => modelTask(event.currentTarget, 'model-catalog', '', (kind, values) => {
  if (kind !== 'model-catalog') return;
  $('catalog-models').replaceChildren(new Option('Выберите модель или введите тег', ''),
    ...values.map(value => new Option(value, value)));
  $('model-catalog').hidden = false;
  $('catalog-models').focus();
}));

function resetDiagnosis() {
  diagnosedTag = '';
  $('model-diagnosis').textContent = '';
  controls();
}

$('catalog-models').addEventListener('change', () => {
  $('model-tag').value = $('catalog-models').value;
  resetDiagnosis();
});
$('model-tag').addEventListener('input', resetDiagnosis);
$('diagnose-model').addEventListener('click', event => {
  if (event.currentTarget.getAttribute('aria-disabled') === 'true') return;
  const model = $('model-tag').value.trim();
  resetDiagnosis();
  $('model-diagnosis').textContent = 'Проверяю место и память…';
  void modelTask(event.currentTarget, 'model-diagnose', model, (kind, value) => {
    if (kind !== 'model-diagnosis' || $('model-tag').value.trim() !== model) return;
    diagnosedTag = model;
    $('model-diagnosis').textContent = value;
  }).then(ok => { if (!ok) $('model-diagnosis').textContent = 'Оценка не получена. Подробности указаны в статусе Ollama.'; });
});
$('pull-model').addEventListener('click', async event => {
  if (event.currentTarget.getAttribute('aria-disabled') === 'true') return;
  const model = diagnosedTag;
  let result;
  ollamaStatus('Загружаю ' + model + '…');
  if (await modelTask(event.currentTarget, 'model-pull', model, (kind, value) => {
    if (kind === 'model-installed') setModels({ installed: value, preferred: model });
    if (kind === 'model-benchmark') result = value;
  }) && result) activateModel(model, result);
});
$('prompt').value = templates[0];
$('tasks').addEventListener('change', () => { $('prompt').value = templates[$('tasks').selectedIndex]; });

function runAnalysis(operation, fields, trigger) {
  void task(async opener => {
    const instruction = $('prompt').value.trim();
    if (!instruction) {
      $('error').textContent = 'Введите задание.';
      $('prompt').focus();
      return;
    }
    resetResult();
    const job = Array.from(crypto.getRandomValues(new Uint8Array(16)), value =>
      value.toString(16).padStart(2, '0')).join('');
    currentJob = job;
    $('job-panel').hidden = false;
    $('job-progress').removeAttribute('value');
    $('job-count').textContent = 'Подготовка задачи';
    $('job-current').textContent = '';
    $('job-tokens').textContent = '';
    $('job-timing').textContent = '';
    setJobState('running', false);
    beginSound();
    let finished = false;
    let nextReview;
    try {
      await send(operation, { ...fields, instruction, model: activeModel, job }, (kind, value) => {
        if (kind === 'current-file') $('job-current').textContent = value;
        if (kind === 'job-state') setJobState(value);
        if (kind === 'task-progress') renderProgress(value);
        if (kind === 'tokens') $('job-tokens').textContent = tokenSummary(value);
        if (kind === 'status') status(value, false);
        if (kind === 'append') appendResult(value);
        if (kind === 'file-heading') appendResult('В работе: ' + value, true);
        if (kind === 'review') nextReview = value;
        if (kind === 'finished') {
          endSound(value);
          finished = true;
        }
      });
      if (nextReview?.items.some(needsReview)) showReview(nextReview, opener);
    } finally {
      currentJob = null;
      setJobState('completed', false);
      if (!finished) endSound(false);
      if ($('error').textContent) status('');
    }
  }, trigger);
}

$('run').addEventListener('click', () => runAnalysis('run', { path: $('document').value }, $('run')));
$('reprocess').addEventListener('click', () => runAnalysis('reprocess', { scope: $('reprocess-scope').value }, $('reprocess')));
$('save').addEventListener('click', () => task(async () => {
  const path = await choose('save');
  if (path) await send('save', { path, text: resultText }, (kind, value) => { if (kind === 'status') status(value); });
}, $('save'), true));
$('open-review').addEventListener('click', () => task(async opener => {
  await send('latest', {}, (kind, value) => { if (kind === 'review') showReview(value, opener); });
}));

function showCatalogFile() {
  $('author-card-path').value = $('author-cards').value;
  $('open-catalog-file').disabled = !$('author-cards').value;
}

let catalogCards = [];
function renderCatalog() {
  const words = $('catalog-query').value.toLocaleLowerCase('ru').trim().split(/\s+/);
  const year = $('catalog-year').value;
  const cards = catalogCards.filter(card => (!year || card.year === year) &&
    words.every(word => (card.author + ' ' + card.title).toLocaleLowerCase('ru').includes(word)));
  $('author-cards').replaceChildren(...cards.map(card => new Option(
    [card.author, card.role, card.title, card.year].filter(Boolean).join(' · '), card.path)));
  $('author-cards').selectedIndex = cards.length ? 0 : -1;
  $('catalog-status').textContent = cards.length ? 'Найдено: ' + cards.length : 'Книги не найдены.';
  showCatalogFile();
}
$('catalog-query').addEventListener('change', renderCatalog);
$('catalog-query').addEventListener('search', renderCatalog);
$('catalog-query').addEventListener('keydown', event => {
  if (event.key === 'Enter') { renderCatalog(); $('author-cards').focus(); }
});
$('catalog-year').addEventListener('change', renderCatalog);

$('open-catalog').addEventListener('click', () => task(async () => {
  await send('catalog', {}, (kind, cards) => {
    if (kind !== 'catalog') return;
    catalogCards = cards;
    const preferredYear = $('catalog-year').value;
    $('catalog-year').replaceChildren(new Option('Все годы', ''), ...[...new Set(cards.map(card => card.year))]
      .filter(Boolean).sort().reverse().map(year => new Option(year, year)));
    $('catalog-year').value = preferredYear || '';
    if ($('catalog-year').selectedIndex < 0) $('catalog-year').selectedIndex = 0;
    $('catalog-error').textContent = '';
    renderCatalog();
    catalog.showModal();
    $('catalog-query').focus();
  });
}));
$('author-cards').addEventListener('change', showCatalogFile);
$('open-catalog-file').addEventListener('click', async () => {
  $('catalog-error').textContent = '';
  try {
    await send('catalog-open', { path: $('author-cards').value });
  } catch (error) {
    showError(String(error));
  }
});
$('close-catalog').addEventListener('click', () => catalog.close());
catalog.addEventListener('close', () => $('open-catalog').focus());

function needsReview(item) {
  return Boolean(item.failure) || !item.done || item.action === 'review';
}

function inGroup(item, key) {
  if (key === 'done') return !needsReview(item);
  if (key === 'review') return item.action === 'review' || (!item.done && item.category === 'review');
  return needsReview(item) && (!key || item.category === key);
}

function renderReport() {
  $('reports').replaceChildren(...reviewState.reports.map(report => new Option(report.label, report.id)));
  $('reports').value = reviewState.session;
  $('report-details').hidden = !reviewState.report;
  $('report-text').value = reviewState.report || '';
  if (reviewState.warning) $('review-error').textContent = reviewState.warning;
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
    (item.failure ? 'Ошибка переноса' : item.done || categoryLabels[categoryKeys.indexOf(item.category)]) + ' · ' + item.title, item.id,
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
    item.location && 'Текущий путь: ' + item.location,
    item.failure && 'Ошибка переноса: ' + item.failure,
    item.history?.length && 'История решений:\n' + item.history.join('\n'),
  ].filter(Boolean).join('\n') : '';
  for (const action of actions) $('move-' + action).disabled = moving || !item || (item.action === action && !item.failure);
  for (const id of ['entries', 'categories', 'close-review', 'reports']) $(id).disabled = moving;
  const targets = item?.archive_targets;
  const choice = $('archive-target');
  $('archive-destination').hidden = !targets?.length;
  if (targets) {
    const previous = choice.dataset.item === item.id ? choice.value : '';
    choice.dataset.item = item.id;
    choice.replaceChildren(new Option('Выберите папку', ''), ...targets.map(target => {
      const option = new Option(target.label + ' — ' + target.member
        + (target.ready ? '' : ' (сначала перенесите документ)'), target.id);
      option.disabled = !target.ready;
      return option;
    }));
    choice.disabled = moving;
    const preferred = targets.length === 1 && targets[0].ready ? targets[0].id : previous;
    choice.value = targets.some(target => target.id === preferred && target.ready) ? preferred : '';
    $('move-library').disabled = choice.disabled || !choice.value;
  }
}

function showReview(state, opener) {
  if (settings.open) settings.close();
  reviewState = state;
  reviewOpener = opener;
  $('review-status').textContent = '';
  $('review-error').textContent = '';
  renderReport();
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
$('reports').addEventListener('change', async () => {
  if (moving) return;
  const session = $('reports').value;
  moving = true;
  entryDetails();
  $('review-status').textContent = 'Открываю отчёт…';
  $('review-error').textContent = '';
  try {
    await send('report', { session }, (kind, value) => {
      if (kind === 'review') {
        reviewState = value;
        renderCategories(0);
        renderEntries();
      }
    });
  } catch (error) {
    showError(String(error));
  } finally {
    moving = false;
    renderReport();
    entryDetails();
    $('review-status').textContent = '';
    $('reports').focus();
  }
});
$('archive-target').addEventListener('change', event => {
  $('move-library').disabled = moving || !event.target.value;
});
$('close-review').addEventListener('click', () => { if (!moving) review.close(); });
review.addEventListener('cancel', event => { if (moving) event.preventDefault(); });
review.addEventListener('close', () => {
  status('Экран решений можно снова открыть кнопкой «Решения по файлам…».');
  (reviewOpener?.disabled ? $('open-review') : reviewOpener)?.focus();
});

for (const action of actions) {
  $('move-' + action).addEventListener('click', async () => {
    const item = selectedEntry();
    if (moving || !item || $('move-' + action).disabled) return;
    const target = action === 'library' && item.archive_targets ? $('archive-target').value : '';
    const index = $('entries').selectedIndex;
    const filter = $('categories').selectedIndex;
    moving = true;
    entryDetails();
    $('review-error').textContent = '';
    $('review-status').textContent = 'Выполняю выбранное действие…';
    beginSound();
    let ok = false;
    try {
      ok = await send('apply', { session: reviewState.session, item: item.id, action, target }, (kind, value) => {
        if (kind === 'review') reviewState = value;
      });
      if (ok) {
        renderReport();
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

function currentPreferences() {
  return { sounds: $('sounds').checked, abbyy: $('abbyy').checked, model: activeModel || workspace?.preferences.model || '' };
}

function persistPreferences() {
  const root = workspace.root;
  const next = currentPreferences();
  workspace.preferences = next;
  writingPreferences = writingPreferences.then(() => workspaceOperation(root, 'preferences', '', next))
    .catch(error => showError(String(error)));
}

async function workspaceOperation(root, action, previousLibrary = '', preferences = {}) {
  let configuration;
  let failure;
  await send('workspace', { action, previousLibrary, preferences: JSON.stringify(preferences) },
    (kind, value) => { if (kind === 'workspace') configuration = value; },
    message => { failure = message; }, { library: root, portable: true });
  if (failure || !configuration) throw new Error(failure || 'HL не получила сведения о рабочей папке.');
  return configuration;
}

function useWorkspace(configuration) {
  workspace = configuration;
  $('library').value = configuration.root;
  $('document').value = '';
  resetResult();
  $('models').textContent = 'Модели ещё не загружены.';
  activeModel = '';
  resetDiagnosis();
  $('sounds').checked = configuration.preferences.sounds ?? true;
  $('abbyy').checked = configuration.preferences.abbyy ?? false;
  localStorage.setItem('workspace-root', configuration.root);
  $('workspace-start').hidden = true;
  if (lastModelList) setModels(lastModelList, false);
  else ollamaStatus('');
}

function configureWorkspace(action) {
  if (settings.open) settings.close();
  const opener = document.activeElement === document.body ? $('document') : document.activeElement;
  void task(async () => {
    await libraryReady;
    const root = await choose(action === 'open' ? 'workspace' : 'workspace-target');
    if (!root) return;
    await writingPreferences;
    const previous = action === 'migrate'
      ? localStorage.getItem('library') || await invoke('default_library') : '';
    const prefs = action === 'migrate' ? {
      sounds: localStorage.getItem('sounds') !== 'off',
      abbyy: localStorage.getItem('abbyy') === 'on',
      model: localStorage.getItem('model') || '',
    } : currentPreferences();
    status(action === 'migrate' ? 'Копирую библиотеку версии 1.0.0 из ' + previous + '…' : 'Открываю рабочую папку…');
    try {
      useWorkspace(await workspaceOperation(root, action === 'open' ? 'attach' : action, previous, prefs));
    } catch (error) {
      status('');
      throw error instanceof Error ? error.message : error;
    }
    status('Рабочая папка подключена. Папка для новых документов: ' + workspace.inbox);
    if (!lastModelList) ollamaStatus('Чтобы подключить модель, выберите «Настройки → Найти модели Ollama».');
  }, opener, true);
}

const workspaceActions = {
  'create-workspace': 'create',
  'attach-workspace': 'open',
  'migrate-workspace': 'migrate',
};
for (const [id, action] of Object.entries(workspaceActions)) {
  $(id).addEventListener('click', () => configureWorkspace(action));
}

const libraryReady = (async () => {
  try {
    workspaceSupported = await invoke('workspace_supported');
    if (workspaceSupported) {
      $('library-label').textContent = 'Рабочая папка HL';
      $('choose-library').hidden = true;
      $('workspace-start').hidden = false;
      const saved = localStorage.getItem('workspace-root');
      if (saved) useWorkspace(await workspaceOperation(saved, 'open'));
    } else {
      $('library').value = localStorage.getItem('library') || await invoke('default_library');
    }
  } catch (error) {
    showError(String(error));
  } finally {
    initializing = false;
    controls();
    if (workspaceSupported && !workspace && document.activeElement === document.body) {
      $('create-workspace').focus();
    }
  }
})();

let availableUpdate;
let updating = false;

async function updateTask(install) {
  if (busy || moving || updating || (install && !availableUpdate)) return;
  updating = true;
  const opener = install ? $('install-update') : $('check-update');
  const announcement = $('update-status');
  const text = value => {
    announcement.textContent = value;
    if (!settings.open) status(value);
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
    if (settings.open && document.activeElement === document.body) opener.focus();
  }
}

$('check-update').addEventListener('click', () => updateTask(false));
$('install-update').addEventListener('click', () => updateTask(true));

const menuCommands = {
  'open-file': () => openFromMenu('file'),
  'open-folder': () => openFromMenu('folder'),
  'choose-model': () => openSettings(modelChoice() || $('reconnect')),
  'check-ollama': () => {
    openSettings($('reconnect'));
    $('reconnect').click();
  },
  'model-catalog': () => {
    openSettings($('show-model-catalog'));
    $('show-model-catalog').click();
  },
  'library-settings': () => openSettings($(workspaceSupported ? 'library' : 'choose-library')),
  'other-settings': () => openSettings($('sounds')),
  'check-updates': () => {
    openSettings($('check-update'));
    void updateTask(false);
  },
  'create-workspace': () => configureWorkspace('create'),
  'attach-workspace': () => configureWorkspace('open'),
  'migrate-workspace': () => configureWorkspace('migrate'),
};

function openFromMenu(mode) {
  if (settings.open) settings.close();
  if (workspaceSupported && !workspace) {
    status('Сначала создайте или подключите рабочую папку HL.');
    $('create-workspace').focus();
    return;
  }
  $('document').focus();
  void selectDocument(mode, $('document'));
}

void listen('hl-menu-command', ({ payload }) => {
  if (!review.open && !catalog.open && !busy) menuCommands[payload]?.();
}).catch(error => showError('Не удалось подключить команды меню. ' + String(error)));

controls();
void libraryReady.then(() => {
  if (!workspaceSupported) void connect();
  else if (!lastModelList) ollamaStatus('Чтобы подключить модель, выберите «Настройки → Найти модели Ollama».');
});

const reclassificationDialog = $('reclassification');
let reclassificationToken = '';
let planRows = [];
function showIdentity() {
  const row = planRows[$('reclassification-rows').selectedIndex];
  $('reclassification-identity').hidden = !row?.author;
  $('reclassification-author').value = row?.author || '';
}
$('reclassification-rows').addEventListener('change', showIdentity);
$('reclassification-confirm-author').addEventListener('click', () => task(async () => {
  const row = planRows[$('reclassification-rows').selectedIndex];
  if (!row?.author) return;
  if (await send('reclassify-identity', { document: String(row.document), previous: row.author,
    author: $('reclassification-author').value }, () => {}, error => {
    $('reclassification-error').textContent = String(error);
  })) {
    reclassificationDialog.close();
    setTimeout(() => $('open-reclassification').click(), 0);
  }
}));
$('open-reclassification').addEventListener('click', () => task(async () => {
  await send('reclassify-preview', {}, (kind, plan) => {
    if (kind !== 'reclassification') return;
    reclassificationToken = plan.token;
    const transferable = plan.rows.filter(row => row.sha).length;
    $('reclassification-rows').replaceChildren(...plan.rows.map(row => new Option(
      [row.source, row.target, row.reason || row.note].filter(Boolean).join(' → '))));
    $('reclassification-summary').textContent =
      'Готово к переносу или добавлению в каталог: ' + transferable + '. Требуют проверки: ' + (plan.rows.length - transferable) + '.';
    $('reclassification-error').textContent = '';
    $('apply-reclassification').disabled = !transferable;
    reclassificationDialog.showModal();
    planRows = plan.rows;
    if (planRows.length) $('reclassification-rows').selectedIndex = 0;
    showIdentity();
    $(plan.rows.length ? 'reclassification-rows' : 'close-reclassification').focus();
  });
}));
$('apply-reclassification').addEventListener('click', () => task(async () => {
  $('apply-reclassification').disabled = true;
  await send('reclassify-apply', { token: reclassificationToken }, (kind, result) => {
    if (kind !== 'reclassification-complete') return;
    $('reclassification-summary').textContent =
      'Обработано позиций по плану: ' + result.moved + '. Остались для проверки: ' + result.pending + '.';
  }, error => { $('reclassification-error').textContent = String(error); });
  $('close-reclassification').focus();
}));
$('close-reclassification').addEventListener('click', () => reclassificationDialog.close());
reclassificationDialog.addEventListener('close', () => $('open-reclassification').focus());


let currentJob = null;
const jobLabels = {running: 'Обработка продолжается.', paused: 'Обработка приостановлена.',
  stopped: 'Обработка остановлена.', completed: 'Обработка завершена.'};
function setJobState(state, announce = true) {
  $('job-pause').disabled = state !== 'running';
  $('job-resume').disabled = state !== 'paused';
  $('job-stop').disabled = !['running', 'paused'].includes(state);
  if (announce && state !== 'completed') status(jobLabels[state]);
}
for (const command of ['pause', 'resume', 'stop']) {
  $('job-' + command).addEventListener('click', async () => {
    if (!currentJob) return;
    try {
      await send('job-control', { job: currentJob, command });
      if (command === 'pause') status('Пауза запрошена. Завершается текущая операция.');
      if (command === 'stop') status('Остановка запрошена. Завершается текущая операция.');
    } catch (error) { showError(String(error)); }
  });
}
$('job-read').addEventListener('click', () => status(
  [$('job-count').textContent, $('job-current').textContent].filter(Boolean).join('. ')));
const duration = ms => {
  const seconds = Math.round(ms / 1000);
  return [seconds >= 3600 && Math.floor(seconds / 3600) + ' ч', seconds >= 60 && Math.floor(seconds / 60) % 60 + ' мин',
    seconds % 60 + ' с'].filter(Boolean).join(' ');
};
function tokenSummary(stats) {
  return `Токены задачи: вход ${stats.inputTokens}, ответ ${stats.outputTokens}. Запросов: ${stats.requests}.` +
    (stats.lastInput == null ? '' : ` Последний запрос: ${stats.lastInput} и ${stats.lastOutput}.`) +
    (stats.tokenRate > 0 ? ` Генерация: ${stats.tokenRate.toFixed(1)} токенов/с.` : '');
}
function timeSummary(stats) {
  const books = stats.books;
  return `Активное время: ${duration(stats.activeMs)}. Паузы: ${duration(stats.pauseMs)}.` +
    (books.count ? ` Книг в расчёте: ${books.count}. Минимум: ${duration(books.minMs)}. Среднее: ${duration(books.meanMs)}. Максимум: ${duration(books.maxMs)}.` : '');
}
function renderProgress(stats) {
  const percent = stats.total ? Math.floor(100 * stats.done / stats.total) : 100;
  $('job-progress').value = percent;
  const estimate = stats.forecastSeconds == null ? '' :
    ' Оценка до конца: ' + duration(stats.forecastSeconds * 1000) + '.';
  $('job-count').textContent = `Обработано ${stats.done} из ${stats.total}. ${percent}%. Перенесено: ${stats.moved}. Ожидают решения: ${stats.pending}.` + estimate;
  $('job-timing').textContent = timeSummary(stats);
}

let historyItems = [];
function showHistoryItem() {
  const item = historyItems[$('task-history-list').selectedIndex];
  $('task-history-detail').textContent = item ?
    `Модель: ${item.model}. Обработано: ${item.done} из ${item.total}. Перенесено: ${item.moved ?? 0}, ошибок анализа: ${item.failed}, ожидают решения: ${item.pending}. ` +
    timeSummary(item) + ' ' + tokenSummary(item) + ' Форматы: ' +
    Object.entries(item.queuedTypes || item.types).map(([type, value]) =>
      `${type || 'без расширения'}: ${item.types[type]?.count || 0} из ${value.count}`).join(', ') : 'Запусков пока нет.';
  $('task-history-export').disabled = !historyItems.length;
}
$('open-history').addEventListener('click', () => task(async () => {
  await send('history', {}, (kind, items) => {
    if (kind !== 'history') return;
    historyItems = items;
    $('task-history-list').replaceChildren(...items.map(item => new Option(
      new Date(item.started).toLocaleString('ru') + ' · ' + item.folder + ' · ' +
      (item.state === 'completed' ? 'Завершено' : item.state === 'stopped' ? 'Остановлено' : 'Прервано'))));
    if (items.length) $('task-history-list').selectedIndex = 0;
    showHistoryItem();
    $('task-history').showModal();
  });
}));
$('task-history-list').addEventListener('change', showHistoryItem);
$('task-history-close').addEventListener('click', () => $('task-history').close());
$('task-history').addEventListener('close', () => $('open-history').focus());
$('task-history-export').addEventListener('click', async () => {
  const path = await choose('save-csv');
  if (!path) return;
  const cell = value => '"' + String(value ?? '').replace(/^[=+@\-]/, match => "'" + match).replaceAll('"', '""') + '"';
  const lines = [['Дата', 'Папка', 'Модель', 'Состояние', 'Всего', 'Обработано', 'Ошибки',
    'Активное время (мс)', 'Паузы (мс)', 'Входные токены', 'Выходные токены', 'Форматы'],
    ...historyItems.map(item => [item.started, item.folder, item.model, item.state, item.total, item.done,
      item.failed, item.activeMs, item.pauseMs, item.inputTokens, item.outputTokens, JSON.stringify(item.types)])];
  await send('save', { path, text: lines.map(line => line.map(cell).join(';')).join('\r\n') });
});


function modelProgress(value) {
  $('model-transfer').hidden = false;
  $('model-transfer-name').textContent = value.model + '. Размер загрузки: ' + value.size;
  if (value.percent == null) $('model-transfer-progress').removeAttribute('value');
  else $('model-transfer-progress').value = value.percent;
  $('model-transfer-percent').textContent = value.percent == null ? '' : value.percent + '%';
}
async function hubAction(button, operation, fields, receive) {
  if (managingModels || busy) return;
  managingModels = true;
  controls();
  for (const id of ['hf-search', 'hf-files', 'hf-diagnose', 'hf-pull']) $(id).disabled = true;
  $('settings-error').textContent = '';
  try { return await send(operation, fields, receive, showError); }
  catch (error) { showError(String(error)); }
  finally {
    managingModels = false;
    controls();
    hubControls();
  }
}
let hubDiagnosed = '';
function hubControls() {
  $('hf-search').disabled = managingModels;
  $('hf-files').disabled = managingModels || !$('hf-repositories').value;
  $('hf-diagnose').disabled = managingModels || !$('hf-variants').value;
  $('hf-pull').disabled = managingModels || !hubDiagnosed || hubDiagnosed !== $('hf-variants').value;
}
function clearHubDiagnosis() {
  hubDiagnosed = '';
  $('hf-suitability').textContent = '';
  $('hf-diagnosis').textContent = '';
  hubControls();
}
$('hf-search').addEventListener('click', event => {
  $('hf-repositories').replaceChildren();
  $('hf-variants').replaceChildren();
  clearHubDiagnosis();
  void hubAction(event.currentTarget, 'hf-search', { query: $('hf-query').value }, (kind, values) => {
    if (kind !== 'hf-results') return;
    $('hf-repositories').replaceChildren(...values.map(value => new Option(value, value)));
    ollamaStatus(values.length ? 'Найдено моделей: ' + values.length : 'Совместимые варианты поиска не найдены.');
  });
});
$('hf-repositories').addEventListener('change', () => {
  $('hf-variants').replaceChildren();
  clearHubDiagnosis();
});
$('hf-files').addEventListener('click', event => {
  clearHubDiagnosis();
  void hubAction(event.currentTarget, 'hf-files', { repository: $('hf-repositories').value }, (kind, values) => {
    if (kind !== 'hf-variants') return;
    $('hf-variants').replaceChildren(...values.map(value => new Option(value.name + ' · ' + value.size, value.model)));
    ollamaStatus(values.length ? 'Доступно вариантов: ' + values.length : 'В этом репозитории нет одиночных файлов GGUF.');
  });
});
$('hf-variants').addEventListener('change', clearHubDiagnosis);
$('hf-diagnose').addEventListener('click', event => {
  const model = $('hf-variants').value;
  void hubAction(event.currentTarget, 'hf-diagnose', { model }, (kind, value) => {
    if (kind === 'hf-suitability') $('hf-suitability').textContent = value;
    if (kind === 'model-diagnosis') {
      $('hf-diagnosis').textContent = value;
      hubDiagnosed = model;
      ollamaStatus('Оценка модели готова.');
    }
  });
});
$('hf-pull').addEventListener('click', async event => {
  const model = $('hf-variants').value;
  if (model !== hubDiagnosed || !window.confirm('Загрузить и проверить модель ' + model + '?')) return;
  let benchmark;
  await hubAction(event.currentTarget, 'hf-pull', { model }, (kind, value) => {
    if (kind === 'model-progress') modelProgress(value);
    if (kind === 'model-status') ollamaStatus(value);
    if (kind === 'model-installed') setModels({ installed: value, preferred: activeModel });
    if (kind === 'model-benchmark') benchmark = value;
    if (kind === 'model-connected' && benchmark) activateModel(value, benchmark);
  });
});
