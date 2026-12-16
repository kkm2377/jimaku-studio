const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

test('active subtitle panel checks the main frame, not an empty advertising iframe', async () => {
  const source = fs.readFileSync(path.join(__dirname, '../popup.js'), 'utf8');
  const start = source.indexOf('async function _restoreActiveSubtitleMarker()');
  const end = source.indexOf('\n/**', start);
  let shown = false;
  const sandbox = {
    resetAllSubtitleButtons(){}, _hideActiveSubtitlePanel(){},
    _getActiveSubtitleForTab: async () => ({subtitleKey:'edition', selectionMode:'auto'}),
    _showActiveSubtitlePanel: (active, count) => { assert.equal(count, 2620); shown = true; },
    document: {querySelectorAll: () => []},
    chrome: {tabs: {
      query: async () => [{id:1}],
      sendMessage: async (id, message, options) => options?.frameId === 0
        ? {loaded:true, subtitleKey:'edition', subtitleCount:2620}
        : {loaded:false},
    }},
  };
  vm.createContext(sandbox);
  await vm.runInContext(source.slice(start, end) + '\n_restoreActiveSubtitleMarker()', sandbox);
  assert.equal(shown, true);
});
