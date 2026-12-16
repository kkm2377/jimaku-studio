const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const sandbox = { console, URL };
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(__dirname, '../gdrive.js'), 'utf8') +
  '\nglobalThis.drive = jimakuGDrive; globalThis.Drive = JimakuGDrive;', sandbox);
const url = 'https://www.tving.com/player/E004620232';
const entry = (title, updated_at, status = 'done') => ({
  title, updated_at, status, url, files: {ja: `https://example.test/${updated_at}.srt`},
});

test('same episode picks newest completed original or improved edition', () => {
  const metadata = {
    older: entry('디렉터스 워 4화 [개선판]', '2026-09-10T01:00:00Z'),
    latest: entry('디렉터스 워 4화', '2026-09-12T01:00:00Z'),
    running: entry('디렉터스 워 4화', '2026-09-13T01:00:00Z', 'stt_processing'),
  };
  assert.equal(sandbox.drive.findSubtitleByUrl(metadata, url, 'ja', '디렉터스 워 4화').sessionId, 'latest');
  metadata.improved = entry('디렉터스 워 4화 [개선판]', '2026-09-14T01:00:00Z');
  assert.equal(sandbox.drive.findSubtitleByUrl(metadata, url, 'ja', '디렉터스 워 4화').sessionId, 'improved');
});

test('newer wrong episode on a shared URL must not win', () => {
  const metadata = {four: entry('디렉터스 워 4화', '2026-09-10T01:00:00Z'),
    five: entry('디렉터스 워 5화', '2026-09-13T01:00:00Z')};
  assert.equal(sandbox.drive.findSubtitleByUrl(metadata, url, 'ja', '디렉터스 워 4화').sessionId, 'four');
});

test('timezone offsets sort by actual instant and KO-only is not Japanese completion', () => {
  const metadata = {older: entry('4화', '2026-09-12T10:00:00+09:00'),
    newer: entry('4화', '2026-09-12T02:00:00Z'),
    partial: entry('4화', '2026-09-13T02:00:00Z', 'done_ko_only')};
  assert.equal(sandbox.drive.findSubtitleByUrl(metadata, url, 'ja', '4화').sessionId, 'newer');
});

test('completed recorded subtitle takes priority over newer live_* instant translation cache', () => {
  const metadata = {
    '20261017_071507_aee426': entry('나는 SOLO 107화', '2026-10-17T08:00:00Z'),
    'live_netflix_81662817_ko_ja': entry('나는 SOLO 107화', '2026-10-17T09:30:00Z'),
  };
  const match = sandbox.drive.findSubtitleByUrl(metadata, url, 'ja', '나는 SOLO 107화');
  assert.equal(match.sessionId, '20261017_071507_aee426');
  // 반환된 titleAffinity 에는 +50000 보너스가 섞이지 않아야 로컬 후보와 공정하게 비교됩니다.
  assert.ok(match.titleAffinity < 20000);
});

test('wrong-episode recorded subtitle never beats matching-episode live_* subtitle on shared URL', () => {
  const metadata = {
    '20261017_071507_ep106': entry('나는 SOLO 106화', '2026-10-17T09:30:00Z'),
    'live_netflix_81662817_ko_ja': entry('나는 SOLO 107화', '2026-10-17T08:00:00Z'),
  };
  assert.equal(
    sandbox.drive.findSubtitleByUrl(metadata, url, 'ja', '나는 SOLO 107화').sessionId,
    'live_netflix_81662817_ko_ja',
  );
});

