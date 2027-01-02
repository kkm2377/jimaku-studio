// Count verified foreground playback only; opening a file or dragging the seek bar is not a watch.
globalThis.jimakuCreateTracker = (video, state, cues, signal) => {
  const epoch = state.historyEpoch, url = location.href;
  if (!epoch) return;
  let anchor, elapsed = 0, lastWrite = -Infinity, position, savedPosition, sentCues = false;
  const opts = {signal};
  function flush(force, ended = false) {
    const now = performance.now(), duration = video.duration;
    if (location.href !== url || !Number.isFinite(position) || !Number.isFinite(duration) ||
        duration <= 0 || elapsed < Math.min(30, duration * .95) ||
        (savedPosition === position && !ended) || (!force && now - lastWrite < 5000)) return;
    lastWrite = now;
    savedPosition = position;
    const sample = {epoch, url, name:state.name, position, duration, offsetMs:state.offsetMs, ended};
    if (!sentCues) sample.cues = cues;
    chrome.runtime.sendMessage({type:"jimaku:sample", sample}).then(reply=>{
      if (reply?.ok) sentCues = true;
    }).catch(()=>{});
  }
  function reset() { anchor = undefined; }
  function stop() { flush(true); reset(); }
  function tick(event) {
    const now = performance.now(), pos = video.currentTime;
    if (location.href !== url || document.hidden || !document.hasFocus() || !state.visible ||
        (video.paused && !video.ended) || video.seeking || video.readyState < 2 ||
        !Number.isFinite(pos) || !Number.isFinite(video.duration)) { reset(); return; }
    if (anchor) {
      const wall = (now - anchor.now) / 1000, delta = pos - anchor.pos;
      if (wall > 0 && wall <= 5 && delta > 0 && delta <= wall * Math.max(1,video.playbackRate) + .35) {
        elapsed += Math.min(delta,wall);
        position = pos;
        flush(false);
      }
    }
    if (event?.type === "ended") flush(true, Math.abs(pos-position) < .5 && video.duration-pos < 1);
    anchor = {now,pos};
  }
  for (const e of ["play","timeupdate","ended"]) video.addEventListener(e,tick,opts);
  for (const e of ["seeking","seeked","waiting","emptied"]) video.addEventListener(e,reset,opts);
  video.addEventListener("pause",stop,opts);
  document.addEventListener("visibilitychange",stop,opts);
  window.addEventListener("blur",stop,opts);
  window.addEventListener("pagehide",stop,opts);
  signal.addEventListener("abort",stop,{once:true});
  tick();
};
