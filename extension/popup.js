import { readSrt } from "./srt.mjs";

const $ = id => document.getElementById(id);
const prefs = { size: 24, position: 10 };
let target;
let state;
let pending = Promise.resolve();

function message(text, isError = false) {
  $("status").textContent = text;
  $("status").classList.toggle("error", isError);
}

function unavailable(reason) {
  $("workspace").hidden = true;
  $("retry").hidden = false;
  $("connection").textContent = "연결 대기";
  $("connection").classList.remove("ready");
  message(reason, true);
}

function render(snapshot) {
  if (!snapshot || snapshot.error) {
    unavailable(snapshot?.error || "동영상 탭을 다시 확인하세요.");
    return;
  }
  const { videos } = snapshot;
  state = snapshot.state;
  if (!state && !videos.length) {
    unavailable("동영상을 먼저 열고 다시 찾아보세요. 다른 페이지 안에 삽입된 플레이어는 지원하지 않습니다.");
    return;
  }

  $("retry").hidden = true;
  $("workspace").hidden = false;
  $("connection").textContent = state ? "자막 연결됨" : "동영상 감지";
  $("connection").classList.add("ready");
  $("target").hidden = videos.length < 2;
  const selected = Number($("video").value);
  $("video").replaceChildren(...videos.map(({ id, width, height, playing }) =>
    new Option("#" + id + " · " + width + "×" + height + (playing ? " · 재생 중" : ""), id)));
  const preferred = state?.videoId ?? selected;
  if (videos.some(v => v.id === preferred)) $("video").value = preferred;
  $("source").hidden = $("controls").hidden = !state;
  $("chooseText").textContent = state ? "다른 SRT 열기" : "SRT 파일 열기";
  if (!state) {
    message("내 컴퓨터나 Studio에서 내려받은 SRT 파일을 선택하세요.");
    return;
  }

  message(state.visible ? "동영상의 재생 시간에 맞춰 자막이 표시됩니다." : "자막을 잠시 숨겼습니다.");
  $("filename").textContent = $("filename").title = state.name;
  $("count").textContent = state.count.toLocaleString("ko") + "개 자막";
  $("visible").checked = state.visible;
  $("offset").textContent = (state.offsetMs > 0 ? "+" : "") + (state.offsetMs / 1000).toFixed(1) + "초";
  $("reset").disabled = state.offsetMs === 0;
  for (const key of Object.keys(prefs)) {
    prefs[key] = state[key];
    $(key).value = state[key];
    displayValue(key);
  }
}

function displayValue(key) {
  $(key + "Value").textContent = $(key).value + (key === "size" ? "px" : "%");
}

async function connect() {
  $("retry").disabled = true;
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const [injected] = await chrome.scripting.executeScript({
      target: { tabId: tab.id }, files: ["overlay.js"],
    });
    // Pin all file transfers to that exact top-level document, even after navigation.
    target = { tabId: tab.id, documentIds: [injected.documentId] };
    const saved = await chrome.storage.local.get(prefs);
    for (const key of Object.keys(prefs)) {
      const value = saved[key];
      if (Number.isInteger(value) && value >= Number($(key).min) && value <= Number($(key).max)) {
        prefs[key] = value;
      }
    }
    render(injected.result);
  } catch {
    unavailable("이 페이지에 연결할 수 없습니다. 일반 웹페이지에서 동영상을 연 뒤 다시 시도하세요.");
  } finally {
    $("retry").disabled = false;
  }
}

function send(action, getData = () => ({})) {
  // Compute relative offsets in order, not against a possibly stale popup value.
  pending = pending.then(async () => {
    if ($("workspace").hidden) return;
    const [reply] = await chrome.scripting.executeScript({
      target,
      func: (method, data) => globalThis.jimakuSrtOverlay(method, data),
      args: [action, getData()],
    });
    render(reply.result);
  }).catch(() => unavailable("탭이 변경되었습니다. 동영상을 다시 찾으세요."));
  return pending;
}

$("retry").onclick = connect;
$("choose").onclick = () => $("file").click();
$("file").onchange = async event => {
  const [file] = event.target.files;
  if (!file) return;
  event.target.value = "";
  const videoId = Number($("video").value);
  $("choose").disabled = true;
  try {
    const cues = await readSrt(file);
    await send("load", () => ({ ...prefs, videoId, name: file.name, cues }));
  } catch (error) {
    message(error instanceof DOMException ? "파일을 읽지 못했습니다. 다시 선택하세요." : error.message, true);
  } finally {
    $("choose").disabled = false;
  }
};

$("video").onchange = () => {
  const videoId = Number($("video").value);
  if (state) send("move", () => ({ videoId }));
};
$("unload").onclick = () => send("unload");
$("visible").onchange = () => {
  const visible = $("visible").checked;
  send("set", () => ({ visible }));
};
$("earlier").onclick = () => send("set", () => ({ offsetMs: state.offsetMs - 500 }));
$("later").onclick = () => send("set", () => ({ offsetMs: state.offsetMs + 500 }));
$("reset").onclick = () => send("set", () => ({ offsetMs: 0 }));
for (const key of Object.keys(prefs)) {
  $(key).oninput = () => displayValue(key);
  $(key).onchange = async () => {
    const value = Number($(key).value);
    await send("set", () => ({ [key]: value }));
    try {
      await chrome.storage.local.set({ [key]: value });
    } catch {
      message("다음 탭을 위한 표시 설정을 저장하지 못했습니다.", true);
    }
  };
}
connect();
