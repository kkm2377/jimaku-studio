import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync, existsSync } from "node:fs";
import { parseSrt, readSrt } from "../srt.mjs";

test("MV3 grants only current-tab injection and local storage", () => {
  const manifest = JSON.parse(readFileSync(new URL("../manifest.json", import.meta.url)));
  assert.equal(manifest.manifest_version, 3);
  assert.equal(manifest.version, "3.1.0");
  assert.deepEqual(manifest.permissions.sort(), ["activeTab", "scripting", "storage"]);
  for (const key of ["host_permissions", "content_scripts", "optional_host_permissions"]) {
    assert.equal(Object.hasOwn(manifest, key), false);
  }
  assert.ok(existsSync(new URL("../" + manifest.action.default_popup, import.meta.url)));
  assert.equal(manifest.background.service_worker, "recent-worker.js");
});

test("UTF-8 BOM, Windows line endings and two-language Studio output", async () => {
  const file = new File(["\uFEFF1\r\n00:00:00,041 --> 00:00:01,812\r\n안녕하세요.\r\nこんにちは。\r\n"], "film.SRT");
  assert.deepEqual(await readSrt(file), [{ start: 41, end: 1812, text: "안녕하세요.\nこんにちは。" }]);
});

test("decimal points, optional cue IDs, ordering and simple formatting", () => {
  const cues = parseSrt("1:05:04.020 --> 1:05:06.320\n<i>hello</i>\n\n2\n00:00:01,000 --> 00:00:02,000\nhi");
  assert.deepEqual(cues, [
    { start: 1000, end: 2000, text: "hi" },
    { start: 3904020, end: 3906320, text: "hello" },
  ]);
});

test("empty, reversed, invalid and broken second cues are rejected as a whole", () => {
  for (const bad of [
    "", "not an SRT", "00:00:00,000 --> 00:00:01,200\n",
    "00:00:02,000 --> 00:00:01,999\nhello", "00:60:00,000 --> 00:61:01,000\nhi",
    "00:00:01,000 --> 00:00:02,000\nhello\n2\n00:00:05,000 --> 00:00:06,000\nworld",
  ]) assert.throws(() => parseSrt(bad));
  assert.throws(() => parseSrt("00:00:01,000 --> 00:00:02,000\nhello\n\nbad"), /2번째/);
});

test("rejects wrong type, oversize and non UTF-8 without attempting to display", async () => {
  await assert.rejects(readSrt(new File([], "film.vtt")), /srt/);
  await assert.rejects(readSrt({ name: "film.srt", size: 5 * 1024 * 1024 + 1 }), /5 MB/);
  await assert.rejects(readSrt(new File([Uint8Array.of(0xff, 0xfe, 0x00)], "film.srt")), /UTF-8/);
});
