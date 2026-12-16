// Development-only browser smoke test. Chrome APIs/network are stubbed; no recording or upload.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const path = require('node:path');
(async () => {
  const browser = await chromium.launch({headless:true, channel:'chrome'});
  try {
    const page = await browser.newPage({viewport:{width:400,height:650},deviceScaleFactor:1});
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.addInitScript(() => {
      const storage = {};
      const event = {addListener(){}};
      const reply = {isRecording:false, subtitles:[],sessions:[],jobs:[],presets:[],loaded:false};
      window.chrome = {
        storage:{local:{get:async (_keys, cb)=>{cb?.(storage);return storage;},set:async()=>{},remove:async()=>{}},
          session:{get:async()=>({}),set:async()=>{},remove:async()=>{}},onChanged:event},
        tabs:{query:async()=>[{id:1,title:'스트릿 월드 파이터 : 디렉터스 워 4화 | TVING',url:'https://www.tving.com/player/test'}],sendMessage:async()=>reply,create:async()=>{}},
        runtime:{sendMessage:async (_message, cb)=>{cb?.(reply);return reply;}},
        scripting:{executeScript:async()=>[],insertCSS:async()=>{}},
      };
      window.fetch = async () => new Response(JSON.stringify({status:'healthy',sessions:[],jobs:[],presets:[],subtitles:[],ai_enabled:true}),
        {status:200,headers:{'content-type':'application/json'}});
    });
    await page.goto('file://' + path.resolve(__dirname,'../popup.html'));
    await page.locator('#recordingTargetTitle').filter({hasText:'디렉터스'}).waitFor();
    const button = await page.locator('#btnRecord').boundingBox();
    assert.ok(button && button.y + button.height < 600, 'record action must be visible without scrolling');
    assert.equal(await page.locator('.recording-options').getAttribute('open'), null);
    await page.locator('.recording-options summary').click();
    assert.equal(await page.locator('#contextHint').isVisible(), true);
    await page.locator('.recording-options summary').click();
    await page.screenshot({path:path.resolve(__dirname,'../../backend/data/stt_diagnostics/popup-recording.png'),fullPage:true});
    await page.locator('#tab-button-subtitles').click();
    assert.equal(await page.locator('#tab-subtitles').isVisible(), true);
    assert.equal(await page.locator('#tab-recording').isVisible(), false);
    assert.equal(await page.locator('#srtDropZone').isVisible(), false);
    await page.locator('.convert-subtitle-section summary').click();
    assert.equal(await page.locator('#srtDropZone').isVisible(), true);
    await page.locator('#tab-button-settings').click();
    assert.equal(await page.locator('#tab-settings').isVisible(), true);
    assert.deepEqual(errors, [], 'popup must initialize without script errors');
    console.log('Popup smoke: recording target, visible action, disclosures and tabs passed.');
  } finally { await browser.close(); }
})().catch(e => { console.error(e);process.exitCode=1; });
