"""Run the Studio form's real JS helpers under Node, with no browser or paid services."""
from pathlib import Path
import shutil
import subprocess

import pytest


APP = Path(__file__).resolve().parents[1] / "app"
SCRIPT = APP / "static/studio.js"
NODE = shutil.which("node")


def run_node(test):
    if not NODE:
        pytest.skip("Node.js is required to exercise dashboard JS")
    code = """
        const assert = require('node:assert/strict');
        const {supported, blocked, options, downloadURL, firstCue, upload, poll} = require(process.argv[1]);
        const id = '9'.repeat(32);
        const cfg = {mode:'local', stt:{ready:true}, translation:{ready:true}, review:{ready:true},
                     demucs_ready:true, vad_ready:true};
        const flags = {demucs:true, vad:true, review:true};
        (async () => {""" + test + """
        })().catch(e => {console.error(e); process.exitCode = 1;});
    """
    result = subprocess.run([NODE, "-e", code, str(SCRIPT)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_filter_folder_and_reject_wrong_task_size_or_empty_file():
    run_node("""
        const list = ['a.MP4','b.flac','c.SRT','d.txt','e.mp3.mov.png'].map(name => ({name, size:32}));
        assert.deepEqual(list.filter(f => supported(f,'media')), list.slice(0,2));
        assert.deepEqual(list.filter(f => supported(f,'srt')), list.slice(2,3));
        assert.equal(supported({name:'a.srt',size:0},'srt'),false);
        assert.equal(supported({name:'a.srt',size:10*1024**2+1},'srt'),false);
        assert.equal(supported({name:'a.mov',size:20*1024**3+1},'media'),false);
    """)


def test_chat_only_block_is_media_specific_and_keeps_mode_lock():
    run_node("""
        const api = {...cfg,mode:'api',stt:{ready:false}};
        assert.match(blocked(api,'media','ko','ja'),/채팅 API.*Whisper.*srt/);
        assert.equal(blocked(api,'srt','ko','ja'),'');
        assert.ok(blocked(api,'srt','ja','ja'));
        assert.ok(blocked({...api,translation:{ready:false}},'srt','ko','ja'));
        assert.deepEqual(options(api,'srt','ko','ja','',flags),{
            kind:'srt',source_lang:'ko',target_lang:'ja',expected_mode:'api',preset:'',
            demucs:false,vad:false,review:true
        });
        const fields = options(cfg,'media','en','ja','preset', flags);
        assert.equal(fields.expected_mode,'local');
        assert.equal(fields.demucs,true);
        assert.equal(fields.vad,true);
        assert.equal(fields.review,false);
        assert.equal(fields.preset,'preset');
        assert.equal(options({...api,review:{ready:false}},'srt','ko','ja','',flags).review,false);
    """)


def test_only_job_local_download_links_and_first_caption():
    run_node(r"""
        const path = '/api/studio/jobs/'+id+'/download/dual';
        for (const other of ['javascript:void(0)','//not-local/',path+'?x',path+'/../ja']) {
            assert.equal(downloadURL({id,downloads:{dual:other}},'dual'),null);
        }
        assert.equal(downloadURL({id,downloads:{dual:path}},'dual'),path);
        assert.equal(downloadURL({id},'ko'),null);
        assert.equal(firstCue('invalid'),null);
        assert.deepEqual(firstCue('\uFEFF1\r\n00:00:02,010 --> 00:00:03,123\r\nA\r\nB\r\n\r\n2\r\nC'),
          {time:'00:00:02,010',source:'B',target:'A'});
    """)


def test_one_outstanding_poll_recovers_after_two_network_errors():
    run_node("""
        let calls = 0, active = 0;
        const updates = [], waits = [];
        const result = await poll(id, job => updates.push(job.status), async url => {
            assert.equal(url,'/api/studio/jobs/'+id);
            assert.equal(++active,1);
            await Promise.resolve();
            --active;
            if (++calls < 3) throw new Error('transient');
            return {id,status:calls === 3 ? 'running' : 'done'};
        }, async ms => {waits.push(ms)});
        assert.equal(result.status,'done');
        assert.deepEqual(updates,['running','done']);
        assert.deepEqual(waits,[1000,2000,1200]);
    """)


def test_disconnected_and_expired_jobs_stop_polling():
    run_node("""
        for (const [status, expected] of [[503,3],[404,1]]) {
            let count = 0;
            await assert.rejects(poll(id,assert.fail,async () => {
                count++;
                throw Object.assign(new Error('network'), {status});
            }, async () => {}), /network/);
            assert.equal(count,expected);
        }
        const bad = async () => ({id:'0'.repeat(32),status:'done'});
        await assert.rejects(poll(id,assert.fail,bad), /상태/);
        const failure = await poll(id,()=>{},async () => ({id,status:'error'}));
        assert.equal(failure.status,'error');
    """)


def test_failed_upload_is_not_automatically_retried():
    run_node("""
        let sends = 0;
        global.FormData = class {
            fields = {};
            append(key, value) { this.fields[key] = value; }
        };
        global.XMLHttpRequest = class {
            upload = {};
            open(method,url) { assert.equal(method,'POST'); assert.equal(url,'/api/studio/jobs'); }
            send(body) {
                sends++;
                assert.equal(body.fields.expected_mode,'local');
                assert.equal(body.fields.review,'true');
                assert.equal(body.fields.file.name,'example.srt');
                this.onabort();
            }
        };
        const fields = options(cfg,'srt','ko','ja','',flags);
        await assert.rejects(upload({name:'example.srt'},fields,()=>{}),/전송이 중단/);
        assert.equal(sends,1);
    """)
