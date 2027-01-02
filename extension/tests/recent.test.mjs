import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import { blank, cachedCues, pageKey, record, stamp } from "../recent-core.mjs";

const one = {epoch:"current", name:"lesson.srt", url:"https://example.test/watch/one", position:34, duration:100};
const enabled = () => ({...blank(), enabled:true, epoch:"current"});
test("history is opt-in, local, limited to five meaningful unique subtitle watches",()=>{
  const off=blank(); assert.equal(record(off,one),off);
  let s=enabled();
  assert.equal(record(s,{...one,epoch:"old"}),s);
  for(let i=0;i<7;i++) s=record(s,{...one,url:one.url+i},i);
  assert.equal(s.rows.length,5); assert.equal(s.rows[0].url,one.url+6);
  s=record(s,{...one,url:one.url+4, position:99},8);
  assert.equal(s.rows[0].completed,true);assert.equal(s.rows[0].url,one.url+4);
  assert.equal(s.rows.filter(r=>r.url===one.url+4).length,1);
  assert.equal(stamp(3723),"1:02:03");
});
test("exact safe page identities only; no credentials, arbitrary query strings or hidden routing",()=>{
  assert.equal(pageKey("https://example.test/a?id=episode-a"),"https://example.test/a?id=episode-a");
  for(const url of ["data:text/plain,no","file:///lesson.mp4","https://example.test/lesson#episode2",
    "https://example.test/?auth=sensitive","https://user:pass@example.test/","https://example.test/?v=a&v=b",
    "https://example.test/?id=hello%3Fkey"]) assert.equal(pageKey(url),"");
});
test("bounded subtitle cache, metadata-only fallback and later snapshot without duplicate cues",()=>{
  const cues=[{start:0,end:1000,text:"Lesson"}];
  let s=record(enabled(),{...one,cues});
  s=record(s,{...one,position:36});assert.deepEqual(s.rows[0].cues,cues);
  s=record(s,{...one,cues:[{start:0,end:1,text:"x".repeat(150000)}]});
  assert.equal(s.rows[0].cues,null);assert.equal(s.rows[0].position,34);
  assert.equal(cachedCues([{start:5,end:4,text:"bad"}]),null);
});
function tracker() {
  const fn=readFileSync(new URL("../tracker.js",import.meta.url),"utf8"), writes=[];
  const video=Object.assign(new EventTarget(),{duration:100,currentTime:0,playbackRate:1,paused:false,ended:false,seeking:false,readyState:4});
  let t=0; const doc=Object.assign(new EventTarget(),{hidden:false,hasFocus:()=>true});
  const ctx=vm.createContext({performance:{now:()=>t*1000},location:{href:one.url},document:doc,window:new EventTarget(),
    chrome:{runtime:{sendMessage:async m=>(writes.push(m.sample),{ok:true})}}});
  vm.runInContext(fn,ctx);
  ctx.jimakuCreateTracker(video,{historyEpoch:"current",name:one.name,visible:true,offsetMs:0},[],new AbortController().signal);
  return {video,doc,writes, step(n){for(let i=0;i<n;i++){t++;video.currentTime++;video.dispatchEvent(new Event("timeupdate"));}}};
}
test("accidental opens, background time, stalls and seek jumps do not qualify",()=>{
  const f=tracker();f.step(4);f.video.currentTime=65;f.video.dispatchEvent(new Event("seeked"));
  f.doc.hidden=true;f.step(35);assert.equal(f.writes.length,0);
  f.doc.hidden=false;f.video.currentTime=5;f.step(27);
  assert.ok(f.writes.length);assert.equal(f.writes[0].position,32);
  f.step(2);f.video.paused=true;f.video.dispatchEvent(new Event("pause"));
  assert.equal(f.writes.at(-1).position,34);
});
