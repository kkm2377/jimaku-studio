const test = require('node:test');
const assert = require('node:assert/strict');
const { matchAudio } = require('../audio-sync.js');

function levels(n, seed = 11) {
  return Array.from({length:n}, () => {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return -55 + seed % 40;
  });
}

test('소리 크기와 기존 기준값이 달라도 6.5초 양방향을 절대 조절값으로 계산한다', () => {
  const reference = { start: 50, levels: levels(5000) };
  for (const offset of [-6.5, 6.5, 0, 32]) {
    const index = (100 - 8 + offset - reference.start) * 50;
    const sample = reference.levels.slice(index, index + 350).map((x, i) => x - 7 + i % 3);
    assert.equal(matchAudio(reference, sample, 107, -8), offset);
  }
});

test('무음, 다른 내용, 같은 소리가 반복된 경우와 반쪽만 일치한 경우는 보정하지 않는다', () => {
  const reference = { start: 0, levels: levels(5000) };
  const sample = reference.levels.slice(250,600);
  for (const bad of [[], Array(350).fill(-60), levels(350, 123), sample.slice(0, 175).concat(levels(175, 560))]) {
    assert.equal(matchAudio(reference, bad, 12, 0), null);
  }
  reference.levels.splice(3000, 350, ...sample);
  assert.equal(matchAudio(reference, sample, 12, 0), null);
});

test('음량 측정기는 44.1kHz와 48kHz에서 7초 후 끝나며 원음 대신 음량만 전달한다', () => {
  const source = require('node:fs').readFileSync(require('node:path').join(__dirname, '../sync-meter.js'), 'utf8');
  for (const sampleRate of [44100, 48000]) {
    let meter;
    require('node:vm').runInNewContext(source, {
      sampleRate, AudioWorkletProcessor: class {},
      registerProcessor: (name, Meter) => {
        assert.equal(name, 'jimaku-sync-meter');
        meter = new Meter();
      },
    });
    const messages = [];
    meter.port = {postMessage: data => messages.push(data)};
    const chunk = new Float32Array(128).fill(0.5);
    for (let index = 0; index < 7 * sampleRate; index += chunk.length) {
      assert.equal(meter.process([[chunk]]), index + chunk.length < 7 * sampleRate);
    }
    assert.equal(messages.length, 1);
    assert.equal(messages[0].length, 350);
    assert.ok(messages[0].every(level => level === -6));
  }
});
