const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// ─── 원문·번역 언어 선택 ───

function extractPopupFunction(name) {
  const source = fs.readFileSync(path.join(__dirname, '..', 'popup.js'), 'utf8');
  const match = new RegExp(`function ${name}\\(`).exec(source);
  assert.ok(match, name);
  const start = source.indexOf('{', match.index);
  let depth = 0;
  for (let index = start; index < source.length; index += 1) {
    if (source[index] === '{') depth += 1;
    if (source[index] === '}') {
      depth -= 1;
      if (depth === 0) return source.slice(match.index, index + 1);
    }
  }
  throw new Error(name);
}

function resolveChoice(preview, storedPrefs) {
  const sandbox = {};
  vm.createContext(sandbox);
  const helpers = ['_liveTargetLanguageLabel', '_resolveLiveLanguageChoice']
    .map(extractPopupFunction).join('\n');
  return vm.runInContext(
    `${helpers}; _resolveLiveLanguageChoice(${JSON.stringify(preview)}, ${JSON.stringify(storedPrefs)});`,
    sandbox,
  );
}

test('저장된 서비스별 선호가 트랙에 있으면 그대로 씁니다', () => {
  const preview = {
    service: 'netflix', sourceLanguage: 'ko', suggestedSource: 'ko',
    targetLanguage: 'ja', sourceOptions: ['ko', 'en', 'ja'], targetOptions: ['ja', 'ko'],
  };
  const choice = resolveChoice(preview, { liveTranslatePrefs: { netflix: { source: 'ja', target: 'ko' } } });
  assert.equal(choice.source, 'ja');
  assert.equal(choice.target, 'ko');
});

test('저장값이 트랙에 없으면 제안값으로 돌아갑니다', () => {
  const preview = {
    service: 'prime', sourceLanguage: 'ja', suggestedSource: 'ja',
    targetLanguage: 'ko', sourceOptions: ['en', 'ja'], targetOptions: ['ja', 'ko'],
  };
  const choice = resolveChoice(preview, { liveTranslatePrefs: { prime: { source: 'ko', target: 'zh' } } });
  assert.equal(choice.source, 'ja');
  assert.equal(choice.target, 'ko');
});

test('저장값이 없으면 서비스 기본 제안을 씁니다', () => {
  const preview = {
    service: 'tving', sourceLanguage: 'ko', suggestedSource: 'ko',
    targetLanguage: 'ja', sourceOptions: ['ko'], targetOptions: ['ja', 'ko'],
  };
  const choice = resolveChoice(preview, {});
  assert.equal(choice.source, 'ko');
  assert.equal(choice.target, 'ja');
});
