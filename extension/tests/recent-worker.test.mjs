import test from "node:test";
import assert from "node:assert/strict";
const row={name:"lesson.srt",url:"https://example.test/episode/2",position:40,duration:90,updatedAt:10};
const popup={id:"extension",url:"chrome-extension://extension/popup.html"};
function store(seed={}) {
  const entries=structuredClone(seed);
  return {entries,
    async get(k){if(k==null)return {...entries};return typeof k==="string"?{[k]:entries[k]}:{...k,...entries};},
    async set(obj){Object.assign(entries,obj);},
    async remove(keys){for(const k of [keys].flat()) delete entries[k];}
  };
}
async function fixture(t) {
  const events={};const event=k=>({addListener:fn=>{events[k]=fn;}});
  const local=store({watchRecents:{version:1,enabled:true,epoch:"x",rows:[row]}}),session=store(),updates=[];
  const tab={id:7,windowId:9,active:true,incognito:false,url:"https://example.test/old",pendingUrl:"https://example.test/loading"};
  globalThis.chrome={windows:{getLastFocused:async()=>({id:9,focused:false})},tabs:{
    get:async()=>tab,update:async(id,to)=>{updates.push({id,...to});},onUpdated:event("updated"),onRemoved:event("removed"),onActivated:event("activated")
  },runtime:{id:"extension",getURL:path=>"chrome-extension://extension/"+path,onMessage:event("message")},
  scripting:{executeScript:async()=>{throw Error("No grant");}},storage:{local,session}};
  t.after(()=>{delete globalThis.chrome;});
  await import("../recent-worker.js?"+encodeURIComponent(t.name));
  const msg=(data,sender=popup)=>new Promise(resolve=>{
    const accepted=events.message(data,sender,resolve);
    if(accepted!==true)resolve({ok:false});
  });
  const click=()=>msg({type:"jimaku:open",tabId:7,windowId:9,url:row.url,name:row.name});
  return {msg,click,tab,local,session,events,updates};
}
test("click navigates the same existing tab despite normal loading or popup focus, never a new tab",async t=>{
  const f=await fixture(t);assert.equal((await f.click()).ok,true);assert.deepEqual(f.updates,[{id:7,url:row.url}]);
  assert.deepEqual(f.local.entries.watchRecents.rows,[row]);
  const p=f.session.entries["jimaku:resume:7"];assert.equal(p.url,row.url);assert.ok(p.expires>Date.now());
  const sender={id:"extension",frameId:0,tab:f.tab,url:row.url};
  assert.equal((await f.msg({type:"jimaku:claim",nonce:p.nonce},sender)).ok,true);
  assert.equal((await f.msg({type:"jimaku:claim",nonce:p.nonce},sender)).ok,false);
});
test("actual tab changes, unknown rows, and incognito are rejected",async t=>{
  const f=await fixture(t);f.tab.active=false;assert.equal((await f.click()).ok,false);
  f.tab.active=true;f.tab.incognito=true;assert.equal((await f.click()).ok,false);
  f.tab.incognito=false;f.local.entries.watchRecents.rows=[];assert.equal((await f.click()).ok,false);
  assert.deepEqual(f.updates,[]);
});
test("opt-out removes both local records and pending resumes, stale writers cannot recreate them",async t=>{
  const f=await fixture(t);await f.click();
  assert.equal((await f.msg({type:"jimaku:enable",value:false})).ok,true);
  assert.deepEqual(f.local.entries.watchRecents.rows,[]);assert.deepEqual(f.session.entries,{});
  await f.msg({type:"jimaku:enable",value:true});
  const r=await f.msg({type:"jimaku:sample",sample:{...row,epoch:"x"}},
    {id:"extension",frameId:0,tab:f.tab,url:row.url});
  assert.equal(r.ok,false);assert.deepEqual(f.local.entries.watchRecents.rows,[]);
});
test("wrong document, expired request, and navigation to an unrelated URL cannot claim a pending seek",async t=>{
  const f=await fixture(t);await f.click();
  let p=f.session.entries["jimaku:resume:7"],sender={id:"extension",frameId:0,tab:f.tab,url:"https://example.test/no"};
  assert.equal((await f.msg({type:"jimaku:claim",nonce:p.nonce},sender)).ok,false);
  p.expires=1;sender.url=row.url;assert.equal((await f.msg({type:"jimaku:claim",nonce:p.nonce},sender)).ok,false);
  await f.click();f.events.updated(7,{url:"https://example.test/not-the-chosen-page"});
  await new Promise(r=>setTimeout(r,0));assert.deepEqual(f.session.entries,{});
});
