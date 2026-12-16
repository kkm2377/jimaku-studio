"""Exercise the actual v3 form, queue and recovery flow without installing a browser."""
from pathlib import Path
import shutil
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "app/static/studio.js"
NODE = shutil.which("node")


HARNESS = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const source = fs.readFileSync(process.argv[1], 'utf8');
const els = new Map(), pending = [], sent = [], calls = [];
class Element {
  constructor(text = '', value = '') {
    this.value = value; this.textContent = text; this.dataset = {}; this.style = {};
    this.children = []; this.handlers = {}; this.files = []; this.checked = false;
  }
  get options() { return this.children; }
  append(node) { this.children.push(node); }
  replaceChildren(...nodes) { this.children = nodes; }
  addEventListener(event, fn) { this.handlers[event] = fn; }
  fire(event) { return this.handlers[event]({preventDefault(){}}); }
  setAttribute(k, v) { this[k] = v; }
  removeAttribute(k) { delete this[k]; }
  focus() {}
}
const el = id => {
  if (!els.has(id)) els.set(id,new Element());
  return els.get(id);
};
const trigger = () => el('studio').fire('submit');
function select(...names) {
  el('files').files = names.map(name => ({name,size:100}));
  el('files').fire('change');
}
function chooseSrt() {
  el('srt').checked = true;
  el('srt').fire('change');
}
el('steps').children = Array.from({length:5}, () => new Element());
el('from').value = 'ko'; el('to').value = 'ja';
const jobs = '/api/studio/jobs';
let currentStatus = 'done', uploadFailure = 0, observed = [], pause;
let ready = {
  mode:'local',stt:{ready:true,engine:'mlx'},translation:{ready:true,engine:'ollama'},
  review:{ready:true,engine:'ollama'},presets:[],demucs_ready:true,vad_ready:true,
};
const response = (data,status=200) => ({ok:status < 400,status,json:async () => data});
const sandbox = {
  AbortController, URLSearchParams, setTimeout, clearTimeout, console,
  document:{
    documentElement:new Element(),getElementById:el,createElement:()=>new Element(),
    querySelector:el, addEventListener(){}
  },
  matchMedia:()=>({matches:false}), Option:Element,
  FormData:class {
    data = {};
    append(name, value){this.data[name] = value;}
  },
  XMLHttpRequest:class {
    upload = {};
    open(method,url){assert.equal(method,'POST'); assert.equal(url,jobs);}
    send(body) {
      sent.push(body.data);
      this.status = uploadFailure || 202;
      this.response = uploadFailure ? {detail:'전송 실패'} : {id:sent.length.toString(16).padStart(32,'0')};
      this.onload();
    }
  },
  fetch: async (url,init={}) => {
    calls.push([url,init.method || 'GET']);
    if (url === '/api/studio') return response(ready,ready ? 200 : 503);
    if (url === jobs) return response({jobs:[]});
    if (url.endsWith('/download/dual')) return {ok:false};
    if (url.endsWith('/retry')) {
      assert.equal(init.method,'POST');
      assert.equal(init.body.get('expected_mode'),ready.mode);
      currentStatus = 'done';
      return response({id:url.split('/')[4]});
    }
    if (pause) await pause;
    const id = url.split('/').pop();
    const filename = sent[parseInt(id,16)-1].file.name;
    observed.push(filename);
    const downloads = currentStatus === 'done'
      ? {ko:url+'/download/ko',ja:url+'/download/ja',dual:url+'/download/dual'} : {};
    return response({
      id,status:currentStatus,filename,downloads,mode:ready.mode,kind:'srt',
      stage:currentStatus === 'done'?5:3,progress:currentStatus === 'done'?100:50,
      source_lang:'ko',target_lang:'ja',message:'test',logs:['test']
    });
  }
};
const settle = () => new Promise(resolve => setImmediate(resolve));
vm.runInNewContext(source,sandbox);
"""


def run_ui(test):
    if not NODE:
        pytest.skip("Dashboard requires Node.js")
    code = HARNESS + "(async () => {await settle();\n" + test + "\n})().catch(e=>{console.error(e);process.exitCode=1});"
    result = subprocess.run([NODE, "-e", code, str(SCRIPT)], capture_output=True, text=True, timeout=15)
    assert not result.returncode, result.stderr


def test_refresh_lost_server_and_chat_only_mode():
    run_ui("""
        ready = null;
        el('refresh').fire('click');
        await settle();
        assert.equal(el('start').disabled,true);
        assert.equal(el('connection').hidden,false);
        ready = {mode:'api',stt:{ready:false,engine:'none'},translation:{ready:true,engine:'openai'},
                 review:{ready:true,engine:'openai'},presets:[]};
        el('refresh').fire('click');
        await settle();
        select('film.mp4');
        assert.equal(el('connection').hidden,true);
        assert.equal(el('mode').textContent,'API 모드');
        assert.match(el('guidance').textContent,/Whisper/);
        trigger();
        assert.equal(sent.length,0);
        chooseSrt();
        select('original.srt');
        trigger();
        await settle();
        assert.equal(sent.length,1);
        assert.equal(sent[0].expected_mode,'api');
        assert.equal(el('downloads').children.filter(node => node.href).length,3);
    """)


def test_duplicate_submit_keeps_one_active_job():
    run_ui("""
        let release;
        pause = new Promise(resolve => { release = resolve; });
        select('a.mp4');
        trigger();
        trigger();
        await settle();
        assert.equal(sent.length,1);
        assert.equal(el('inputs').disabled,true);
        release();
        await settle();
        assert.equal(el('percent').textContent,'100%');
        assert.equal(el('inputs').disabled,false);
        assert.equal(el('start').disabled,true);
        assert.equal(el('recent').children.length,1);
    """)


def test_srt_queue_stops_on_error_and_only_continues_on_explicit_retry():
    run_ui("""
        el('demucs').checked = true;
        chooseSrt();
        select('a.srt','b.srt','unrelated.mov');
        assert.equal(el('queue-files').children.length,2);
        assert.equal(el('file-error').hidden,false);
        currentStatus = 'error';
        trigger();
        await settle();
        assert.deepEqual(observed,['a.srt']);
        assert.equal(sent[0].demucs,'false');
        assert.equal(el('retry').hidden,false);
        el('retry').fire('click');
        await settle();
        assert.deepEqual(observed,['a.srt','a.srt','b.srt']);
        assert.equal(sent.length,2);
        assert.equal(calls.filter(([url]) => url.endsWith('/retry')).length,1);
        assert.equal(el('recent').children.length,2);
        assert.equal(el('retry').hidden,true);
        assert.equal(el('failure').hidden,true);
    """)


def test_upload_failure_preserves_selection_and_releases_form():
    run_ui("""
        chooseSrt();
        select('input.srt');
        uploadFailure = 422;
        trigger();
        await settle();
        assert.equal(sent.length,1);
        assert.equal(el('inputs').disabled,false);
        assert.equal(el('start').disabled,false);
        assert.equal(el('selection').hidden,false);
        assert.equal(el('names').textContent,'input.srt');
        assert.match(el('failure').textContent,/전송 실패/);
    """)


def test_named_preset_forwards_definition_but_never_passes_it_to_google_nmt():
    run_ui("""
        chooseSrt();
        ready.presets = [{name:'Sample',description:'name=이름'}];
        el('refresh').fire('click');
        await settle();
        el('preset').value = 'preset:Sample';
        el('preset').fire('change');
        select('example.srt');
        trigger();
        await settle();
        assert.equal(sent[0].preset,'name=이름');
        ready.translation.engine = 'google_cloud_nmt';
        ready.mode = 'api';
        el('refresh').fire('click');
        await settle();
        assert.equal(el('preset').disabled,true);
        select('sample.srt');
        trigger();
        await settle();
        assert.equal(sent[1].preset,'');
    """)
