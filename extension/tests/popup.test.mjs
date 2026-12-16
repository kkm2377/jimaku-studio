import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

async function popup(t, videos = [{ id: 4, width: 640, height: 360, playing: true }]) {
  const html = readFileSync(new URL("../popup.html", import.meta.url), "utf8");
  const ui = {};
  for (const [tag, id] of html.matchAll(/<[^<>]+ id="(\w+)"[^<>]*>/g)) {
    ui[id] = {
      hidden: tag.includes("hidden"), value: "", classList: { add() {}, remove() {}, toggle() {} },
      replaceChildren(first) { this.value = first?.value || ""; },
    };
  }
  const writes = [];
  const targets = [];
  let state = null;
  const chrome = {
    tabs: { query: async () => [{ id: 42 }] },
    storage: { local: { get: async initial => initial, set: async value => writes.push(value) } },
    scripting: {
      async executeScript({ target, files, args }) {
        targets.push(target);
        if (files) return [{ documentId: "initial-document", result: { state, videos } }];
        const [action, data] = args;
        if (action === "load") {
          state = { ...data, visible: true, offsetMs: 0, count: data.cues.length };
        } else if (action === "set") {
          state = { ...state, ...data };
        }
        return [{ result: { state, videos } }];
      },
    },
  };
  Object.assign(globalThis, {
    chrome, document: { getElementById: id => ui[id] },
    Option: class { constructor(_, value) { this.value = String(value); } },
  });
  t.after(() => { for (const k of ["chrome", "document", "Option"]) delete globalThis[k]; });
  await import("../popup.js?" + encodeURIComponent(t.name));
  const choose = async () => {
    ui.file.files = [new File(["00:00:00,000 --> 00:00:03,000\nテスト"], "lesson.srt")];
    await ui.file.onchange({ target: ui.file });
  };
  return { ui, choose, writes, targets, chrome };
}

test("popup refuses a tab without a top-level video", async t => {
  const { ui, targets } = await popup(t, []);
  assert.equal(ui.workspace.hidden, true);
  assert.equal(ui.retry.hidden, false);
  assert.deepEqual(targets, [{ tabId: 42 }]);
});

test("popup pins the active document, serializes quick taps and persists only appearance", async t => {
  const { ui, choose, writes, targets } = await popup(t);
  assert.equal(ui.controls.hidden, true);
  await choose();
  assert.equal(ui.filename.textContent, "lesson.srt");
  assert.equal(ui.controls.hidden, false);
  await Promise.all([ui.later.onclick(), ui.later.onclick(), ui.later.onclick()]);
  assert.equal(ui.offset.textContent, "+1.5초");
  await ui.reset.onclick();
  assert.equal(ui.offset.textContent, "0.0초");
  ui.size.value = "32";
  await ui.size.onchange();
  assert.deepEqual(writes, [{ size: 32 }]);
  assert.equal(targets.length, 7);
  for (const target of targets.slice(1)) {
    assert.deepEqual(target, { tabId: 42, documentIds: ["initial-document"] });
  }
});

test("navigation while the file picker is open never retries against a different page", async t => {
  const { ui, chrome, choose, writes } = await popup(t);
  let attempts = 0;
  chrome.scripting.executeScript = async () => { ++attempts; throw new Error("Lost document"); };
  await choose();
  assert.equal(attempts, 1);
  assert.equal(ui.workspace.hidden, true);
  assert.equal(ui.retry.hidden, false);
  assert.deepEqual(writes, []);
});
