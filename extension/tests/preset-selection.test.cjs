const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const POPUP = fs.readFileSync(path.join(__dirname, '..', 'popup.js'), 'utf8');
const PRESETS = [{
  id: 'swf', name: '스트릿 월드 파이터', contextHint: '프로그램: 스트릿 월드 파이터\n민수=ミンス',
  labels: '#스트릿_월드_파이터', updatedAt: 1, deletedAt: null,
}];
const VIDEO = { id: 7, url: 'https://www.tving.com/player/E1', title: '6. 스트릿 월드 파이터 : 디렉터스 워 6화 | TVING' };

function element(isSelect = false) {
  const listeners = {};
  let value = '';
  const el = {
    options: [], textContent: '', title: '', disabled: false,
    addEventListener: (name, handler) => { listeners[name] = handler; },
    appendChild: (option) => el.options.push(option),
    emit: async (name) => listeners[name]?.(),
    get value() { return value; },
    set value(next) { value = !isSelect || el.options.some((opt) => opt.value === next) ? next : ''; },
    get selectedOptions() { return el.options.filter((opt) => opt.value === value); },
    set innerHTML(_html) { el.options = [{ value: '', textContent: '프리셋 없음' }]; value = ''; },
  };
  return el;
}

async function openPopup(storage, tab = VIDEO, presets = PRESETS) {
  const elements = Object.fromEntries(['contextHint', 'sessionLabels', 'presetSelect', 'btnSavePreset', 'btnDeletePreset', 'presetSyncStatus']
    .map((id) => [id, element(id === 'presetSelect')]));
  const events = {};
  const sandbox = {
    URL, console, Date, Promise, structuredClone,
    document: { getElementById: (id) => elements[id], createElement: () => ({ value: '', textContent: '' }) },
    window: { addEventListener: (name, handler) => { events[name] = handler; } },
    chrome: {
      tabs: { query: async () => [tab] },
      storage: { local: {
        get: (_keys, callback) => { callback?.(structuredClone(storage)); return Promise.resolve(structuredClone(storage)); },
        set: (updates, callback) => { Object.assign(storage, structuredClone(updates)); callback?.(); return Promise.resolve(); },
      } },
    },
    sendMessage: async () => ({ title: tab.title }),
    setTimeout: () => 0,
    alert: () => {},
  };
  vm.createContext(sandbox);
  const modulePath = path.join(__dirname, '..', 'preset-selection.js');
  if (fs.existsSync(modulePath)) vm.runInContext(fs.readFileSync(modulePath, 'utf8'), sandbox);
  const start = POPUP.indexOf('const _PRESET_RECORDS_KEY');
  const end = POPUP.indexOf('// ─── 녹음 제어 ───', start);
  vm.runInContext(POPUP.slice(start, end), sandbox);
  sandbox._getLocalPresetRecords = async () => structuredClone(presets);
  sandbox._loadPresetRecordsFromBackend = async () => {};
  sandbox._syncHintPresetsWithDrive = async () => {};
  sandbox.initContextHint();
  const settle = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
  await settle();
  return { elements, events, settle };
}

test('팝업을 닫았다 다시 열면 같은 영상의 선택한 프리셋과 힌트를 복원합니다', async () => {
  const storage = {};
  const first = await openPopup(storage, { ...VIDEO, title: '제목 확인 중' });
  first.elements.presetSelect.value = 'swf';
  await first.elements.presetSelect.emit('change');
  await first.settle();
  const reopened = await openPopup(storage, { ...VIDEO, title: '제목 확인 중' });
  assert.equal(reopened.elements.presetSelect.value, 'swf');
  assert.equal(reopened.elements.contextHint.value, PRESETS[0].contextHint);
});

test('선택된 프리셋의 저장 전 수정과 라벨도 같은 영상에서 복원합니다', async () => {
  const storage = {};
  const first = await openPopup(storage);
  first.elements.presetSelect.value = 'swf';
  await first.elements.presetSelect.emit('change');
  first.elements.contextHint.value = '민수=ミンス\n추가 출연자=名前';
  first.elements.sessionLabels.value = '#수정';
  await first.elements.contextHint.emit('input');
  await first.settle();
  const reopened = await openPopup(storage);
  assert.equal(reopened.elements.contextHint.value, first.elements.contextHint.value);
  assert.equal(reopened.elements.sessionLabels.value, '#수정');
});

test('작품명과 일치하는 기존 프리셋 하나는 새 회차에 적용합니다', async () => {
  const popup = await openPopup({});
  assert.equal(popup.elements.presetSelect.value, 'swf');
  assert.equal(popup.elements.contextHint.value, PRESETS[0].contextHint);
});

test('직접 선택한 프리셋 없음은 다시 열거나 같은 시리즈 회차를 바꿔도 유지합니다', async () => {
  const storage = {};
  const first = await openPopup(storage);
  first.elements.presetSelect.value = '';
  await first.elements.presetSelect.emit('change');
  await first.settle();
  for (const tab of [VIDEO, { ...VIDEO, url: 'https://www.tving.com/player/E2', title: '7. 스트릿 월드 파이터 : 디렉터스 워 7화 | TVING' }]) {
    const popup = await openPopup(storage, tab);
    assert.equal(popup.elements.presetSelect.value, '');
    assert.equal(popup.elements.contextHint.value, '');
  }
});

test('다른 작품에 이전 영상의 프리셋이나 수정 내용을 넘기지 않습니다', async () => {
  const storage = {};
  const first = await openPopup(storage);
  first.elements.presetSelect.value = 'swf';
  await first.elements.presetSelect.emit('change');
  first.elements.contextHint.value = '임시 힌트';
  await first.elements.contextHint.emit('input');
  await first.settle();
  const other = await openPopup(storage, { ...VIDEO, url: 'https://www.tving.com/player/OTHER', title: '다른 작품 1화 | TVING' });
  assert.equal(other.elements.presetSelect.value, '');
  assert.equal(other.elements.contextHint.value, '');
});

test('일치하는 프리셋이 여러 개이면 자동으로 고르지 않습니다', async () => {
  const popup = await openPopup({}, VIDEO, [...PRESETS, { ...PRESETS[0], id: 'swf-other', name: '스트릿 월드 파이터 : 디렉터스 워' }]);
  assert.equal(popup.elements.presetSelect.value, '');
  assert.equal(popup.elements.contextHint.value, '');
});

test('삭제된 프리셋의 힌트를 복원하지 않습니다', async () => {
  const storage = {};
  const first = await openPopup(storage);
  first.elements.presetSelect.value = 'swf';
  await first.elements.presetSelect.emit('change');
  await first.settle();
  const popup = await openPopup(storage, VIDEO, [{ ...PRESETS[0], deletedAt: 2, updatedAt: 2 }]);
  assert.equal(popup.elements.presetSelect.value, '');
  assert.equal(popup.elements.contextHint.value, '');
});

test('다른 작품 이름의 일부만 같으면 자동으로 선택하지 않습니다', async () => {
  const popup = await openPopup({}, { ...VIDEO, title: 'Lost in Space EP3 | Netflix' }, [
    { ...PRESETS[0], id: 'lost', name: 'Lost', contextHint: '프로그램: Lost' },
  ]);
  assert.equal(popup.elements.presetSelect.value, '');
});

test('프리셋 이름이 달라도 힌트에 명시된 프로그램명으로 찾습니다', async () => {
  const popup = await openPopup({}, VIDEO, [{ ...PRESETS[0], name: '출연자 용어집' }]);
  assert.equal(popup.elements.presetSelect.value, 'swf');
});

test('프리셋 최신본 동기화는 저장 전 수정 내용을 덮어쓰지 않습니다', async () => {
  const storage = {};
  const popup = await openPopup(storage);
  popup.elements.contextHint.value = '수정 중인 힌트';
  await popup.elements.contextHint.emit('input');
  await popup.events['jimaku-presets-updated']();
  await popup.settle();
  assert.equal(popup.elements.contextHint.value, '수정 중인 힌트');
});

test('수정하지 않은 선택은 동기화된 최신 프리셋 내용을 사용합니다', async () => {
  const storage = {};
  const popup = await openPopup(storage);
  popup.elements.presetSelect.value = 'swf';
  await popup.elements.presetSelect.emit('change');
  const updated = [{ ...PRESETS[0], contextHint: '최신 출연자 용어집', updatedAt: 2 }];
  const reopened = await openPopup(storage, VIDEO, updated);
  assert.equal(reopened.elements.contextHint.value, updated[0].contextHint);
});

test('이름이 다른 수동 선택도 같은 시리즈의 다음 회차에서 유지합니다', async () => {
  const storage = {};
  const presets = [{ ...PRESETS[0], name: '사용자 프리셋', contextHint: '민수=ミンス' }];
  const popup = await openPopup(storage, VIDEO, presets);
  popup.elements.presetSelect.value = 'swf';
  await popup.elements.presetSelect.emit('change');
  const next = await openPopup(storage, { ...VIDEO, url: 'https://www.tving.com/player/E2', title: '7. 스트릿 월드 파이터 : 디렉터스 워 7화 | TVING' }, presets);
  assert.equal(next.elements.presetSelect.value, 'swf');
});

test('프라임 ref 접미사·쿼리가 달라도 같은 detail ID로 기억합니다', () => {
  const api = require('../preset-selection.js');
  const first = api.targetKeys({ url: 'https://www.primevideo.com/detail/ABC123', title: '작품' });
  const second = api.targetKeys({ url: 'https://www.primevideo.com/detail/ABC123/ref=atv_sr_fle_c_sr100?ref_=abc', title: '작품' });
  assert.equal(first.video, 'primevideo.com/detail/ABC123');
  assert.equal(second.video, first.video);
});
