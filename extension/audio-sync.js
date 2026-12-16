// 브라우저 안에서만 탭과 녹음의 20ms 음량 패턴을 비교합니다.
(function initAudioSync(root) {
  "use strict";

  function correlation(a, b, offset, from, to) {
    let x = 0, y = 0, xx = 0, xy = 0, yy = 0;
    for (let i = from; i < to; i++) {
      const left = a[i], right = b[offset + i];
      x += left;
      y += right;
      xx += left * left;
      xy += left * right;
      yy += right * right;
    }
    const count = to - from;
    const vx = xx - x * x / count;
    const vy = yy - y * y / count;
    // 거의 일정한 음량과 무음에는 기준점이 없습니다.
    if (vx < 4 * count || vy < 4 * count) return 0;
    return (xy - x * y / count) / Math.sqrt(vx * vy);
  }

  function matchAudio(reference, sample, endTime, baseOffset) {
    const levels = reference?.levels;
    if (sample?.length !== 350 || !levels || levels.length < sample.length
        || ![reference.start, endTime, baseOffset].every(Number.isFinite)) return null;
    const scores = [];
    let best = 0;
    for (let i = 0; i <= levels.length - sample.length; i++) {
      scores.push(correlation(sample, levels, i, 0, sample.length));
      if (scores[i] > scores[best]) best = i;
    }
    // 두 절반이 모두 맞고, 인접한 봉우리 이외에 비슷한 후보가 없어야 합니다.
    if (!(scores[best] >= 0.84)
        || correlation(sample, levels, best, 0, 175) < 0.75
        || correlation(sample, levels, best, 175, 350) < 0.75
        || scores.some((score, i) => Math.abs(i - best) > 10 && score > scores[best] - 0.10)) return null;
    const recordedEnd = reference.start + (best + sample.length) / 50;
    return Math.round((recordedEnd - endTime - baseOffset) * 10) / 10;
  }

  async function captureLevels(tabId) {
    const context = new AudioContext();
    let stream, timer;
    try {
      await context.resume();
      await context.audioWorklet.addModule(chrome.runtime.getURL("sync-meter.js"));
      const id = await chrome.tabCapture.getMediaStreamId({ targetTabId: tabId });
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { mandatory: { chromeMediaSource: "tab", chromeMediaSourceId: id } },
      });
      const source = context.createMediaStreamSource(stream);
      // 탭 캡처 중에도 원래 소리가 들리도록 출력은 별도 경로로 연결합니다.
      source.connect(context.destination);
      const meter = new AudioWorkletNode(context, "jimaku-sync-meter", {
        channelCount: 1, channelCountMode: "explicit", numberOfOutputs: 0,
      });
      return await new Promise((resolve, reject) => {
        const fail = () => reject(new Error("탭 소리를 읽지 못했습니다. 재생 상태를 확인해 주세요."));
        timer = setTimeout(fail, 9500);
        meter.onprocessorerror = fail;
        meter.port.onmessage = event => resolve({ sample: event.data, endedAt: Date.now() });
        source.connect(meter);
      });
    } finally {
      clearTimeout(timer);
      stream?.getTracks().forEach(track => track.stop());
      await context.close().catch(() => {});
    }
  }

  async function syncTab(tabId, fetchReference, onCapture) {
    const send = message => chrome.tabs.sendMessage(tabId, message, { frameId: 0 });
    const snapshot = await send({ type: "GET_AUDIO_SYNC_STATE" });
    if (!snapshot?.ok) throw new Error(snapshot?.error || "먼저 녹음 자막을 표시해 주세요.");
    const reference = await fetchReference(snapshot.sessionId,
      Math.max(0, snapshot.time + snapshot.base + snapshot.offset));
    onCapture();
    const { sample, endedAt } = await captureLevels(tabId);
    const endTime = snapshot.time + (endedAt - snapshot.at) / 1000;
    const offset = matchAudio(reference, sample, endTime, snapshot.base);
    if (offset === null) throw new Error("소리가 뚜렷하게 일치하지 않습니다. 다른 대사 구간에서 다시 시도해 주세요.");
    return send({ type: "APPLY_AUDIO_SYNC", snapshot, offset });
  }

  root.JimakuAudioSync = { syncTab, matchAudio };
  if (typeof module !== "undefined") module.exports = root.JimakuAudioSync;
})(globalThis);
