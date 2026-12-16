const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ext = path.join(__dirname, '..');
const source = fs.readFileSync(path.join(ext, 'engine-settings.js'), 'utf8');
const update = vm.runInNewContext(source + '\nengineSettingUpdate');

test('교정 켜기·끄기와 모델 변경은 선택된 번역 엔진을 보존한다', () => {
  let config = { translation_engine: 'google_cloud_nmt' };
  for (const [id, value] of [
    ['reviewProvider', 'opencode_go'], ['opencodeGoKoReviewModel', 'gpt-6-luna'],
    ['opencodeGoReviewModel', 'gpt-6-luna'],
  ]) Object.assign(config, update(id, value));
  assert.deepEqual(config, {
    translation_engine: 'google_cloud_nmt', review_enabled: true, review_mode: 'opencode_go',
    opencode_go_ko_review_model: 'gpt-6-luna', opencode_go_review_model: 'gpt-6-luna',
  });
  Object.assign(config, update('translationProvider', 'opencode_go'));
  assert.equal(config.review_enabled, true);
  Object.assign(config, update('reviewProvider', 'off'));
  assert.equal(config.review_enabled, false);
  assert.equal(config.translation_engine, 'opencode_go');
});

test('설정 화면은 STT·번역·한일 교정 엔진과 자동 전환 옵션을 표시한다', () => {
  const html = fs.readFileSync(path.join(ext, 'popup.html'), 'utf8');
  for (const id of [
    'sttProvider', 'toggleGcpSpeechAutoFallback', 'gcpSpeechMinCreditPercent',
    'translationProvider', 'reviewProvider', 'opencodeGoKoReviewModel', 'opencodeGoReviewModel', 'opencodeGoUsage',
  ]) {
    assert.ok(html.includes('id="' + id + '"'));
  }
  assert.deepEqual({ ...update('sttProvider', 'google_cloud_speech') }, { stt_engine: 'google_cloud_speech' });
  assert.deepEqual({ ...update('toggleGcpSpeechAutoFallback', true) }, { gcp_speech_auto_fallback_enabled: true });
  assert.deepEqual({ ...update('gcpSpeechMinCreditPercent', '20') }, { gcp_speech_min_credit_percent: 20 });
  assert.doesNotMatch(html, /id="toggle(?:CloudTranslation|OpencodeGoTranslation|Review)"/);
});

test('OpenCode Go 잔여량 포맷과 Astryx 다크 모드 가시성 토큰이 유지된다', () => {
  const formatUsage = vm.runInNewContext(source + '\nformatOpenCodeGoUsage');
  assert.equal(
    formatUsage({ available: true, rolling: { percent: 20 }, weekly: { percent: 13 }, monthly: { percent: 6 } }),
    'OpenCode Go 잔여 · 5h 80% · 주 87% · 월 94%',
  );
  assert.match(
    formatUsage({
      available: true,
      rolling: { percent: 1, resets_at: '2026-11-30T10:24:00.000Z' },
      weekly: { percent: 1 },
      monthly: { percent: 13 },
    }),
    /OpenCode Go 잔여 · 5h 99% \(\d{2}:\d{2}\) · 주 99% · 월 87%/,
  );
  const css = fs.readFileSync(path.join(ext, 'popup.css'), 'utf8');
  assert.ok(css.includes('color-scheme: light dark;'));
  assert.ok(css.includes('light-dark('));
  assert.ok(!css.includes('rgba(252, 253, 255'));
  assert.ok(!css.includes('rgba(226, 233, 244'));
  assert.ok(!css.includes('rgba(241, 245, 251'));
});

