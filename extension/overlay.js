// Runs in the extension's isolated world, only in the document chosen by the user.
(() => {
  if (globalThis.jimakuSrtOverlay) return globalThis.jimakuSrtOverlay("inspect");

  const ids = new WeakMap();
  let sequence = 0;
  let current = null;

  function candidates() {
    return [...document.querySelectorAll("video")].map(video => {
      if (!ids.has(video)) ids.set(video, ++sequence);
      const { width, height } = video.getBoundingClientRect();
      return {
        id: ids.get(video), video, width: Math.round(width), height: Math.round(height),
        playing: !video.paused && !video.ended,
      };
    }).filter(item => item.width && item.height)
      .sort((a, b) => Number(b.playing) - Number(a.playing) || b.width * b.height - a.width * a.height);
  }

  function lookup(cues) {
    // Prefix maximum keeps long, overlapping cues visible even after a short cue ends.
    const lastEnd = [];
    for (const cue of cues) lastEnd.push(Math.max(lastEnd.at(-1) ?? 0, cue.end));
    return ms => {
      let lo = 0, hi = cues.length;
      while (lo < hi) {
        const mid = (lo + hi) >>> 1;
        if (cues[mid].start <= ms) lo = mid + 1;
        else hi = mid;
      }
      const active = [];
      for (let i = lo - 1; i >= 0 && lastEnd[i] > ms; --i) {
        if (cues[i].end > ms) active.push(cues[i].text);
      }
      return active.reverse().join("\n");
    };
  }

  function detach() {
    current?.dispose();
    current = null;
  }

  function attach(video, cues, state) {
    const textAt = lookup(cues);
    const host = document.createElement("div");
    host.style.cssText = "all:initial!important;position:fixed!important;pointer-events:none!important;"
      + "z-index:2147483647!important;overflow:hidden!important;user-select:none!important";
    const root = host.attachShadow({ mode: "closed" });
    const label = document.createElement("div");
    label.dir = "auto";
    label.style.cssText = "position:absolute;left:50%;transform:translateX(-50%);"
      + "width:max-content;max-width:92%;box-sizing:border-box;white-space:pre-line;"
      + "overflow-wrap:anywhere;text-align:center;padding:.12em .46em;border-radius:.24em;"
      + "color:white;background:rgba(0,0,0,.78);font:600 24px/1.35 system-ui,sans-serif";
    root.append(label);

    let frame;
    const events = new AbortController();
    function paint() {
      if (events.signal.aborted) return;
      cancelAnimationFrame(frame);
      if (!video.isConnected) return detach();
      const full = document.fullscreenElement;
      if (!state.visible || (full && (full === video || !full.contains(video)))) {
        host.remove();
        return;
      }
      const parent = full || document.documentElement;
      if (host.parentNode !== parent) parent.append(host);
      const ms = Math.floor(video.currentTime * 1000 + 1e-6) - state.offsetMs;
      const text = textAt(ms);
      if (label.textContent !== text) label.textContent = text;
      label.hidden = !text;
      if (text) {
        const rect = video.getBoundingClientRect();
        for (const prop of ["left", "top", "width", "height"]) {
          const value = rect[prop] + "px";
          if (host.style[prop] !== value) host.style.setProperty(prop, value, "important");
        }
        label.style.bottom = state.position + "%";
        label.style.fontSize = state.size + "px";
      }
      if (!video.paused && !video.ended) frame = requestAnimationFrame(paint);
    }

    globalThis.jimakuCreateTracker?.(video, state, cues, events.signal);
    const opts = { signal: events.signal };
    for (const type of ["play", "pause", "seeked", "seeking", "ended", "timeupdate"]) {
      video.addEventListener(type, paint, opts);
    }
    video.addEventListener("emptied", detach, opts);
    document.addEventListener("fullscreenchange", paint, opts);
    window.addEventListener("scroll", paint, { ...opts, capture: true, passive: true });
    window.addEventListener("resize", paint, opts);
    window.addEventListener("pagehide", detach, opts);
    const observer = new ResizeObserver(paint);
    observer.observe(video);
    current = {
      video, state, cues, paint,
      dispose() {
        events.abort();
        observer.disconnect();
        cancelAnimationFrame(frame);
        host.remove();
      },
    };
    paint();
  }

  function dispatch(action, data = {}) {
    if (current && !current.video.isConnected) detach();
    if (action === "resume") return restore(data);
    if (action === "tracking" && current) {
      const {video,state,cues} = current;
      detach(); attach(video,cues,{...state,historyEpoch:data.epoch});
    }
    if (action === "unload") detach();
    if (action === "load" || action === "move") {
      const item = candidates().find(item => item.id === data.videoId);
      if (!item) return { error: "동영상이 바뀌었습니다. 팝업을 다시 여세요." };
      if (action === "move" && !current) return { error: "자막을 다시 선택하세요." };
      const moving = action === "move" ? current : null;
      detach();
      attach(item.video, moving?.cues ?? data.cues, moving ? { ...moving.state, videoId: item.id } : {
        videoId: item.id, name: data.name, count: data.cues.length,
        visible: true, offsetMs: 0, size: data.size, position: data.position, historyEpoch:data.historyEpoch,
      });
    }
    if (action === "set") {
      if (!current) return { error: "동영상이 바뀌었습니다. 자막을 다시 선택하세요." };
      Object.assign(current.state, data);
      current.paint();
    }
    return {
      state: current?.state ?? null,
      videos: candidates().map(({ id, width, height, playing }) => ({ id, width, height, playing })),
    };
  }

  async function restore({row, pref, epoch, expires, nonce}) {
    const end = Math.min(Date.now()+9000, expires);
    let seen;
    while (Date.now()<end && location.href===row.url && !document.hidden) {
      const all=candidates();
      if (all.length>1) return {restored:false};
      const item=all[0], v=item?.video;
      if (seen && seen!==v) return {restored:false};
      if (v) seen=v;
      if (v?.readyState>=1 && Number.isFinite(v.duration) && v.duration>0) {
        if (Math.abs(v.duration-row.duration)>Math.max(2,row.duration*.01)) return {restored:false};
        if (current && (current.video!==v || current.state.name!==row.name)) return {restored:false};
        const grant=await chrome.runtime.sendMessage({type:"jimaku:claim",nonce});
        if (!grant?.ok || document.hidden || Date.now()>end || location.href!==row.url ||
            !v.isConnected || candidates().length!==1 || (current && (current.video!==v || current.state.name!==row.name))) return {restored:false};
        if (row.cues?.length && !current) {
          dispatch("load",{...pref,cues:row.cues,name:row.name,videoId:item.id,historyEpoch:epoch});
          dispatch("set",{offsetMs:row.offsetMs || 0});
        }
        if (!row.completed) v.currentTime=Math.min(v.duration,Math.max(0,row.position));
        return {restored:true};
      }
      await new Promise(resolve=>setTimeout(resolve,150));
    }
    return {restored:false};
  }

  globalThis.jimakuSrtOverlay = dispatch;
  return dispatch("inspect");
})();
