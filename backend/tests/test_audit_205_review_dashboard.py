"""대시보드 스크립트를 가짜 화면(DOM)에서 실제로 실행해 확인한다."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

TEMPLATE = Path(__file__).resolve().parents[1] / "app" / "templates" / "video_dashboard.html"
NODE = shutil.which("node")

HARNESS = r"""
const fs = require('fs');
const html = fs.readFileSync(process.argv[2], 'utf8');
const script = /<script>([\s\S]*)<\/script>/.exec(html)[1];
const scenario = process.argv[3];
const els = {};
function makeEl(id) {
  const el = {
    id, style: {}, dataset: {}, value: '', textContent: '', innerHTML: '', className: '', disabled: false,
    children: [], files: [], checked: false,
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener() {}, appendChild() {}, setAttribute() {}, removeAttribute() {},
    scrollIntoView() {}, click() {}, querySelector() { return null; },
  };
  return el;
}
const document = {
  getElementById(id) { return els[id] || (els[id] = makeEl(id)); },
  createElement() { return makeEl('x'); },
  createDocumentFragment() { return makeEl('frag'); },
  createTextNode() { return makeEl('t'); },
};
let domReady = null;
const timers = [];
const sandbox = {
  document, console: { error() {}, warn() {}, log() {} },
  window: { addEventListener(n, f) { if (n === 'DOMContentLoaded') domReady = f; }, location: { search: '' }, matchMedia: () => ({ matches: false }) },
  localStorage: { getItem() { return 'vid_x'; }, setItem() {}, removeItem() {} },
  URLSearchParams, setTimeout(f) { timers.push(f); return 1; }, clearTimeout() {},
  setInterval() { return 2; }, clearInterval() {}, alert() {}, prompt() {}, confirm() {},
  FormData: class {}, XMLHttpRequest: class {},
};
sandbox.window.document = document;
let responses;
sandbox.fetch = async (url) => {
  const r = responses(String(url));
  if (r instanceof Error) throw r;
  return { ok: r.status >= 200 && r.status < 300, status: r.status, json: async () => r.body || {} };
};
if (scenario === 'status404') {
  responses = (u) => u.includes('/api/video/status') ? { status: 404 } : { status: 200, body: {} };
} else {
  responses = (u) => u.includes('/api/config') ? { status: 503 } : { status: 200, body: [] };
}
const vm = require('vm');
vm.createContext(sandbox);
vm.runInContext(script.replace(/\bconst /g, 'var ').replace(/\blet /g, 'var '), sandbox);
(async () => {
  document.getElementById('upload-panel').style.opacity = '0.6';
  document.getElementById('upload-panel').style.pointerEvents = 'none';
  document.getElementById('btn-start').innerHTML = '만드는 중';
  document.getElementById('status-panel').style.display = 'block';
  if (scenario === 'status404') {
    vm.runInContext("startPolling('vid_x')", sandbox);
  } else if (scenario === 'nosession') {
    vm.runInContext("startPolling('')", sandbox);
  } else {
    await vm.runInContext('loadConfig()', sandbox);
  }
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  console.log(JSON.stringify({
    opacity: document.getElementById('upload-panel').style.opacity,
    pointer: document.getElementById('upload-panel').style.pointerEvents,
    button: document.getElementById('btn-start').innerHTML,
    detail: document.getElementById('detail-message').textContent,
    serverText: document.getElementById('server-status-text').textContent,
    retryScheduled: timers.length,
  }));
})();
"""


def _run(tmp_path, scenario):
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    out = subprocess.run([NODE, str(harness), str(TEMPLATE), scenario],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


pytestmark = pytest.mark.skipif(NODE is None, reason="node 가 필요합니다")


def test_폴링이_404를_받으면_폼과_버튼을_되돌린다(tmp_path):
    result = _run(tmp_path, "status404")
    assert result["opacity"] == "1" and result["pointer"] == "auto"
    assert result["button"] == "자막 만들기 시작"
    assert "찾을 수 없습니다" in result["detail"]


def test_작업_번호가_없으면_폼과_버튼을_되돌린다(tmp_path):
    result = _run(tmp_path, "nosession")
    assert result["opacity"] == "1" and result["button"] == "자막 만들기 시작"
    assert "작업 번호" in result["detail"]


def test_설정_조회가_503이면_연결_끊김으로_알리고_다시_확인한다(tmp_path):
    result = _run(tmp_path, "config503")
    assert result["serverText"] == "서버 연결 끊김"
    assert result["retryScheduled"] == 1

