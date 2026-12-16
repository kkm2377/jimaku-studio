import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const script = readFileSync(new URL("../overlay.js", import.meta.url), "utf8");

class Element extends EventTarget {
  style = { setProperty(key, value) { this[key] = value; } };
  append(el) { this.child = el; el.parentNode = this; }
  remove() { if (this.parentNode) this.parentNode.child = null; this.parentNode = null; }
  attachShadow({ mode }) { assert.equal(mode, "closed"); return this.shadow = new Element(); }
  set innerHTML(_) { throw new Error("Unexpected HTML rendering"); }
}

function page() {
  const video = Object.assign(new Element(), {
    paused: true, currentTime: 1, isConnected: true,
    getBoundingClientRect: () => ({ left: 10, top: 12, width: 640, height: 360 }),
  });
  const videos = [video];
  const root = new Element();
  const document = Object.assign(new Element(), {
    documentElement: root, createElement: () => new Element(),
    querySelectorAll: selector => { assert.equal(selector, "video"); return videos; },
  });
  const ctx = vm.createContext({
    document, window: new Element(), AbortController,
    ResizeObserver: class { observe() {} disconnect() {} },
    requestAnimationFrame() { return 1; }, cancelAnimationFrame() {},
  });
  const inject = () => vm.runInContext(script, ctx);
  inject();
  const send = ctx.jimakuSrtOverlay;
  const load = () => send("load", {
    videoId: 1, name: "movie.srt", size: 24, position: 10,
    cues: [{ start: 1000, end: 4000, text: "<script>hello</script>" }, { start: 2000, end: 3000, text: "B" }],
  });
  const seek = time => { video.currentTime = time; video.dispatchEvent(new Event("seeked")); };
  return { document, video, videos, send, inject, load, root, label: () => root.child.shadow.child, seek };
}

test("inspection never adds UI; reopening the popup keeps one active overlay", () => {
  const { root, inject, load, label } = page();
  assert.equal(inject().state, null);
  assert.equal(root.child, undefined);
  load();
  const original = root.child;
  assert.equal(inject().state.count, 2);
  assert.equal(root.child, original);
  assert.equal(root.child.style.left, "10px");
  assert.equal(label().textContent, "<script>hello</script>");
});

test("boundaries, overlap, backward seek and positive delay follow media time", () => {
  const { load, seek, label, send } = page();
  load();
  seek(2.1);
  assert.equal(label().textContent, "<script>hello</script>\nB");
  seek(3);
  assert.equal(label().textContent, "<script>hello</script>");
  seek(4);
  assert.equal(label().hidden, true);
  seek(1);
  send("set", { offsetMs: 500 });
  assert.equal(label().hidden, true);
  seek(1.5);
  assert.equal(label().hidden, false);
  send("set", { offsetMs: -500 });
  assert.match(label().textContent, /\nB$/);
  send("set", { offsetMs: 0 });
  assert.doesNotMatch(label().textContent, /\nB$/);
});

test("toggle, placement, manual unload and cleanup when media is replaced", () => {
  const { video, root, send, label, load, seek } = page();
  load();
  send("set", { visible: false });
  assert.equal(root.child, null);
  send("set", { visible: true, position: 18, size: 32 });
  assert.equal(label().style.bottom, "18%");
  assert.equal(label().style.fontSize, "32px");
  send("unload");
  seek(2);
  assert.equal(root.child, null);
  load();
  video.dispatchEvent(new Event("emptied"));
  assert.equal(send("inspect").state, null);
  assert.equal(root.child, null);
});

test("explicit selection across players, preserving sync but never silently switching", () => {
  const { send, load, video, videos, root } = page();
  const playing = Object.assign(new Element(), {
    paused: false,
    currentTime: 2.1,
    isConnected: true,
    getBoundingClientRect: video.getBoundingClientRect,
  });
  videos.push(playing);
  assert.equal(send("inspect").videos[0].id, 2);
  load();
  send("set", { offsetMs: 500 });
  assert.equal(send("move", { videoId: 2 }).state.offsetMs, 500);
  video.dispatchEvent(new Event("emptied"));
  assert.equal(send("inspect").state.videoId, 2);
  assert.ok(send("move", { videoId: 88 }).error);
  playing.isConnected = false;
  assert.equal(send("inspect").state, null);
  assert.equal(root.child, null);
});
