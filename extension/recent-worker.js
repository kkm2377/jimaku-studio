import {blank, pageKey, record} from "./recent-core.mjs";

const key = "watchRecents", prefix = "jimaku:resume:", ttl = 120000;
let tail = Promise.resolve();
const run = fn => { const result = tail.then(fn); tail = result.catch(()=>{}); return result; };
const read = async () => (await chrome.storage.local.get(key))[key] ?? blank();
const fail = reason => ({ok:false,reason});
const pk = id => prefix + id;
async function active(tabId, windowId) {
  if (!Number.isInteger(tabId) || !Number.isInteger(windowId)) return false;
  const tab = await chrome.tabs.get(tabId).catch(()=>null);
  const win = await chrome.windows.getLastFocused({windowTypes:["normal"]}).catch(()=>null);
  return !!(tab?.active && !tab.incognito && tab.windowId === windowId && win?.id === windowId);
}
const installing = new Set();
async function deliver(tabId) {
  if (installing.has(tabId)) return;
  installing.add(tabId);
  try {
    const id=pk(tabId), intent=(await chrome.storage.session.get(id))[id];
    if (!intent) return;
    const s=await read();
    if (Date.now()>intent.expires || !s.enabled || (s.epoch || "")!==intent.epoch) {
      await chrome.storage.session.remove(id); return;
    }
    if (!await active(tabId,intent.windowId)) return;
    const row=s.rows.find(r=>r.url===intent.url && r.name===intent.name);
    if (!row) return;
    const [loaded] = await chrome.scripting.executeScript({target:{tabId},files:["tracker.js","overlay.js"]});
    const pref = await chrome.storage.local.get({size:24,position:10});
    // Navigation, defocus or a newer click while loading must not direct a different document.
    const current=(await chrome.storage.session.get(id))[id];
    if (current?.nonce!==intent.nonce || !await active(tabId,intent.windowId)) return;
    const [done] = await chrome.scripting.executeScript({
      target:{tabId,documentIds:[loaded.documentId]},
      func:data=>location.href===data.row.url && !document.hidden && globalThis.jimakuSrtOverlay("resume", data),
      args:[{row, pref, epoch:s.epoch || "", expires:intent.expires,nonce:intent.nonce}]
    });
    if (done?.result?.restored && (await chrome.storage.session.get(id))[id]?.nonce===intent.nonce) {
      await chrome.storage.session.remove(id);
    }
  } catch { /* Cross-origin activeTab permission may require opening the popup on the destination. */ }
  finally {installing.delete(tabId);}
}
chrome.runtime.onMessage.addListener((msg,sender,reply)=>{
  if (!msg?.type?.startsWith("jimaku:") || sender.id !== chrome.runtime.id) return;
  const popup=sender.url===chrome.runtime.getURL("popup.html");
  let task;
  if (msg.type==="jimaku:sample" && sender.frameId===0 && sender.tab?.id!=null && !sender.tab.incognito &&
      pageKey(sender.url) && pageKey(sender.url)===pageKey(msg.sample?.url)) {
    task=run(async()=>{
      const s=await read(), next=record(s,msg.sample);
      if (next===s) return fail("disabled");
      await chrome.storage.local.set({[key]:next}); return {ok:true};
    });
  } else if (msg.type==="jimaku:claim" && sender.frameId===0 && sender.tab?.id!=null && !sender.tab.incognito) {
    task=run(async()=>{
      const id=pk(sender.tab.id), intent=(await chrome.storage.session.get(id))[id], s=await read();
      if (!s.enabled || !intent || intent.nonce!==msg.nonce || Date.now()>intent.expires ||
          (s.epoch||"")!==intent.epoch || pageKey(sender.url)!==intent.url ||
          !await active(sender.tab.id,intent.windowId)) return fail("stale");
      await chrome.storage.session.remove(id);
      return {ok:true};
    });
  } else if (popup && msg.type==="jimaku:enable") {
    task=run(async()=>{
      const s=await read();
      if (msg.value===true && s.enabled) return {ok:true};
      if (msg.value!==true) {
        const keys=Object.keys(await chrome.storage.session.get(null)).filter(k=>k.startsWith(prefix));
        if(keys.length) await chrome.storage.session.remove(keys);
      }
      await chrome.storage.local.set({[key]:{...blank(),enabled:msg.value===true,epoch:crypto.randomUUID()}});
      return {ok:true};
    });
  } else if (popup && msg.type==="jimaku:open") {
    task=(async()=>{
      const {tabId,windowId,url,name}=msg;
      const s=await read();
      if (!s.enabled || !pageKey(url) || !s.rows.some(r=>r.url===url&&r.name===name)) return fail("missing");
      if (!await active(tabId,windowId)) return fail("tab");
      const id=pk(tabId), nonce=crypto.randomUUID(), initial=await chrome.tabs.get(tabId);
      await chrome.storage.session.set({[id]:{url,name,windowId,previousPending:pageKey(initial.pendingUrl)||"",epoch:s.epoch||"",expires:Date.now()+ttl,nonce}});
      if (!await active(tabId,windowId)) {await chrome.storage.session.remove(id);return fail("tab");}
      const tab=await chrome.tabs.get(tabId);
      if (tab.url===url && (!tab.pendingUrl || tab.pendingUrl===url)) {await deliver(tabId);}
      else { await chrome.tabs.update(tabId,{url}); }
      return {ok:true};
    })();
  } else if (popup && msg.type==="jimaku:ready") {
    task=deliver(msg.tabId).then(()=>({ok:true}));
  } else return;
  task.then(reply,()=>reply(fail("error"))); return true;
});
chrome.tabs.onUpdated.addListener((id,change)=>{
  if (change.url) {
    void run(async()=>{
      const k=pk(id), intent=(await chrome.storage.session.get(k))[k];
      if (intent && change.url!==intent.url && change.url!==intent.previousPending) await chrome.storage.session.remove(k);
    });
  }
  if (change.status==="complete") void deliver(id);
});
chrome.tabs.onRemoved.addListener(id=>{void chrome.storage.session.remove(pk(id));});
chrome.tabs.onActivated.addListener(({tabId,windowId})=>{
  void chrome.storage.session.get(null).then(items=>{
    const keys=Object.keys(items).filter(k=>k.startsWith(prefix)&&k!==pk(tabId)&&items[k]?.windowId===windowId);
    return keys.length && chrome.storage.session.remove(keys);
  });
});
