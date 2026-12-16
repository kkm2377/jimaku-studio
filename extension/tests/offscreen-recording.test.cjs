const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../offscreen.js'), 'utf8');

function harness(fetchImpl = async () => ({ ok: true })) {
  let now = 0;
  let nextId = 0;
  const timers = new Map();
  const messages = [];
  const context = vm.createContext({
    Blob, FormData, AbortController,
    console: { log() {}, warn() {}, error() {} },
    fetch: fetchImpl,
    Date: { now: () => now },
    chrome: { runtime: {
      onMessage: { addListener() {} },
      sendMessage: async message => { messages.push(message); },
    } },
    setTimeout(callback, delay) {
      timers.set(++nextId, { callback, at: now + delay });
      return nextId;
    },
    clearTimeout(id) { timers.delete(id); },
  });
  vm.runInContext(source, context);
  const run = code => vm.runInContext(code, context);
  run('currentSessionId = "session-1"; currentApiBase = "http://localhost:8000";');
  async function flush() {
    for (let i = 0; i < 20; i++) await Promise.resolve();
  }
  async function tick(ms) {
    const end = now + ms;
    await flush();
    while (true) {
      const due = [...timers].filter(([, timer]) => timer.at <= end)
        .sort((a, b) => a[1].at - b[1].at)[0];
      if (!due) break;
      const [id, timer] = due;
      now = timer.at;
      timers.delete(id);
      timer.callback();
      await flush();
    }
    now = end;
    await flush();
  }
  return { context, run, tick, flush, timers, messages };
}

function waitForAbort(signal) {
  return new Promise((resolve, reject) => {
    signal?.addEventListener('abort', () => reject(signal.reason), { once: true });
  });
}

test('a stalled upload times out and retries the same chunk before advancing', async () => {
  const indices = [];
  const h = harness(async (_url, options) => {
    indices.push(options.body.get('chunk_index'));
    if (indices.length === 1) return waitForAbort(options.signal);
    return { ok: true };
  });
  h.run('uploadChunkAndRelease(new Blob(["first"]), 0); uploadChunkAndRelease(new Blob(["second"]), 1);');
  await h.tick(21000);
  assert.deepEqual(indices, ['0', '0', '1']);
  assert.equal(h.run('pendingUploads.length'), 0);
  assert.equal(h.run('uploadFatalError'), null);
  assert.equal(h.timers.size, 0);
});

test('an error response with a stalled body is also bounded by the upload deadline', async () => {
  const h = harness(async (_url, options) => ({
    ok: false, status: 503, json: () => waitForAbort(options.signal),
  }));
  const result = h.run('doUpload(new Blob(["audio"]), 0)').catch(error => error);
  await h.tick(20000);
  assert.equal(h.timers.size, 0);
  assert.match((await result).message, /시간.*초과/);
  assert.equal(h.messages.length, 0);
});

test('persistent upload stalls stop recording only after the long retry window', async () => {
  let attempts = 0;
  const h = harness((_url, options) => {
    attempts++;
    return waitForAbort(options.signal);
  });
  h.run('uploadChunkAndRelease(new Blob(["audio"]), 7);');
  await h.tick(160000);
  assert.ok(attempts >= 6, '2분 40초 안에 포기하면 안 됩니다');
  assert.equal(h.run('uploadFatalError'), null);
  await h.tick(11 * 60 * 1000);
  assert.equal(h.run('uploadFatalError.code'), 'chunk_upload_failed');
  assert.equal(h.run('pendingUploads[0].index'), 7);
  assert.equal(h.messages.filter(message => message.type === 'CHUNK_UPLOAD_FAILED').length, 1);
  assert.equal(h.timers.size, 0);
});

test('an inactive session is rejected immediately without retries', async () => {
  let attempts = 0;
  const h = harness(async () => {
    attempts++;
    return { ok: false, status: 409, json: async () => ({ detail: { message: 'inactive' } }) };
  });
  h.run('uploadChunkAndRelease(new Blob(["audio"]), 0);');
  await h.flush();
  assert.equal(attempts, 1);
  assert.equal(h.run('uploadFatalError.code'), 'recording_session_rejected');
  assert.equal(h.timers.size, 0);
});

function attachRecorder(h, stopDelay) {
  const recorder = new EventTarget();
  recorder.state = 'recording';
  recorder.stop = () => {
    recorder.state = 'inactive';
    if (stopDelay === null) return;
    h.context.setTimeout(() => {
      h.run('handleRecorderData({ data: new Blob(["last chunk"]) });');
      recorder.dispatchEvent(new Event('stop'));
    }, stopDelay);
  };
  h.context.recorder = recorder;
  h.context.track = { stopped: false, stop() { this.stopped = true; } };
  h.run('mediaRecorder = recorder; mediaStream = { getTracks: () => [track] };');
}

test('stop waits for a delayed final data event and its upload', async () => {
  const uploaded = [];
  const h = harness(async (_url, options) => {
    uploaded.push(options.body.get('chunk_index'));
    await new Promise(resolve => h.context.setTimeout(resolve, 500));
    return { ok: true };
  });
  attachRecorder(h, 750);
  let finished = false;
  const result = h.run('handleStopRecording()').then(value => { finished = true; return value; });
  await h.tick(300);
  assert.equal(finished, false, 'must not finalize before the final dataavailable event');
  await h.tick(450);
  assert.equal(finished, false, 'must wait until the final chunk is uploaded');
  await h.tick(500);
  assert.equal((await result).ok, true);
  assert.deepEqual(uploaded, ['0']);
  assert.equal(h.context.track.stopped, true);
  assert.equal(h.timers.size, 0);
});

test('a missing recorder stop event fails instead of reporting a complete recording', async () => {
  const h = harness();
  attachRecorder(h, null);
  const result = h.run('handleStopRecording()');
  await h.tick(10000);
  const stopped = await result;
  assert.equal(stopped.ok, false);
  assert.equal(stopped.error.code, 'recorder_stop_failed');
  assert.equal(h.context.track.stopped, true);
  assert.equal(h.timers.size, 0);
});

test('stopping with no recorder is harmless', async () => {
  const h = harness();
  const result = h.run('handleStopRecording()');
  await h.tick(300);
  assert.equal((await result).ok, true);
  assert.equal(h.timers.size, 0);
});

test('user stop during automatic restart waits for the same final chunk without restarting', async () => {
  const h = harness();
  attachRecorder(h, 750);
  h.run('currentStreamId = "stream-1";');
  const restart = h.run('restartMediaRecorder()');
  let finished = false;
  const result = h.run('handleStopRecording()').then(value => { finished = true; return value; });
  await h.tick(300);
  assert.equal(finished, false);
  await h.tick(450);
  assert.equal((await result).ok, true);
  await restart;
  assert.equal(h.run('mediaRecorder'), null);
  assert.equal(h.run('restartTimer'), null);
  assert.equal(h.messages.filter(message => message.type === 'CHUNK_UPLOADED').length, 1);
  assert.equal(h.timers.size, 0);
});

test('automatic restart flushes the old recorder and creates only one replacement', async () => {
  const h = harness();
  attachRecorder(h, 750);
  let created = 0;
  h.context.MediaRecorder = class {
    static isTypeSupported() { return true; }
    constructor() { created++; this.state = 'inactive'; }
    start() { this.state = 'recording'; }
  };
  h.run('currentStreamId = "stream-1"; mediaStream.active = true;');
  const restart = h.run('restartMediaRecorder()');
  await h.run('restartMediaRecorder()');
  await h.tick(500);
  assert.equal(created, 0);
  await h.tick(250);
  await restart;
  assert.equal(created, 1);
  assert.equal(h.run('mediaRecorder.state'), 'recording');
  assert.equal(h.messages.filter(message => message.type === 'CHUNK_UPLOADED').length, 1);
  assert.equal(h.context.track.stopped, false);
  h.run('clearRestartTimer();');
  assert.equal(h.timers.size, 0);
});

test('ad break pauses and resumes MediaRecorder while suspending restartTimer', async () => {
  const h = harness();
  attachRecorder(h, 500);
  h.context.recorder.pause = () => { h.context.recorder.state = 'paused'; };
  h.context.recorder.resume = () => { h.context.recorder.state = 'recording'; };
  h.run('scheduleRecorderRestart();');
  assert.equal(h.timers.size, 1);

  const paused = h.run('handlePauseRecordingForAd({ sessionId: "session-1" })');
  assert.equal(paused.ok, true);
  assert.equal(paused.paused, true);
  assert.equal(h.run('mediaRecorder.state'), 'paused');
  assert.equal(h.run('isPausedForAd'), true);
  assert.equal(h.timers.size, 0);

  const wrongSession = h.run('handleResumeRecordingFromAd({ sessionId: "other-session" })');
  assert.equal(wrongSession.ok, false);
  assert.equal(wrongSession.reason, 'session_mismatch');

  const resumed = h.run('handleResumeRecordingFromAd({ sessionId: "session-1" })');
  assert.equal(resumed.ok, true);
  assert.equal(resumed.paused, false);
  assert.equal(h.run('mediaRecorder.state'), 'recording');
  assert.equal(h.run('isPausedForAd'), false);
  assert.equal(h.timers.size, 1);
  h.run('clearRestartTimer();');
});

test('cleanupRecorder detaches handlers before stopping so old session chunks do not leak into a new session', () => {
  const h = harness();
  let handlerDuringStop = null;
  const recorder = {
    state: 'recording',
    ondataavailable: () => {},
    onerror: () => {},
    onstop: () => {},
    stop() {
      handlerDuringStop = this.ondataavailable;
      this.state = 'inactive';
    },
  };
  h.context.recorder = recorder;
  h.run('mediaRecorder = recorder; cleanupRecorder();');
  assert.equal(handlerDuringStop, null);
});
