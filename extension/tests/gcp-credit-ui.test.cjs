const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const EXT_DIR = path.join(__dirname, '..');
const readExt = (name) => fs.readFileSync(path.join(EXT_DIR, name), 'utf8');

test('manifest.json은 GCP Billing Credits 동기화 콘텐츠 스크립트와 UI 요소를 선언합니다', () => {
  const manifest = JSON.parse(readExt('manifest.json'));
  const gcpSync = manifest.content_scripts.find(
    (cs) => Array.isArray(cs.js) && cs.js.includes('gcp-credits-sync.js'),
  );
  assert.ok(gcpSync, 'gcp-credits-sync.js content script missing');
  assert.deepEqual(gcpSync.matches, ['https://console.cloud.google.com/billing*']);
  assert.equal(gcpSync.run_at, 'document_idle');

  const html = readExt('popup.html');
  for (const id of [
    'gcpCreditPill',
    'gcpCreditPillText',
    'gcpCreditCard',
    'gcpProjectLabel',
    'gcpDdayBadge',
    'gcpRemainingUsd',
    'gcpSpentUsd',
    'gcpCreditBar',
    'gcpEndDate',
    'btnEditGcpTrial',
    'gcpTrialEditor',
    'inputGcpTrialEndDate',
    'inputGcpCreditBudget',
    'btnGcpTrialPlus90',
    'btnSaveGcpTrial',
    'gcpCreditAuthState',
    'gcpSyncMeta',
    'gcpUsageBreakdown',
    'btnSyncGcpCredits',
    'btnOpenGcpBilling',
    'linkGcpCredits',
    'linkGcpCostBreakdown',
    'linkGcpManageBilling',
    'gcpChecklistDetails',
    'gcpChecklistProgress',
    'gcpCancelChecklist',
  ]) {
    assert.match(html, new RegExp(`id="${id}"`), `Missing DOM id: ${id}`);
  }
});

test('_renderGcpCreditSummary는 다중 통화(JPY) 실시간 동기화 및 D-Day 배지를 반영합니다', () => {
  const popupSource = readExt('popup.js');
  const start = popupSource.indexOf('function _gcpPhaseClass');
  const end = popupSource.indexOf('async function refreshGcpStatus', start);
  const helperStart = popupSource.indexOf('function _isGoogleHttpsUrl');
  const helperEnd = popupSource.indexOf('\n}\n', helperStart) + 3;
  const slice = popupSource.slice(helperStart, helperEnd) + popupSource.slice(start, end);

  const makeEl = () => ({ className: '', textContent: '', innerHTML: '', href: '', style: {} });
  const elements = Object.fromEntries([
    'gcpCreditPill', 'gcpCreditPillText', 'gcpDdayBadge', 'gcpProjectLabel',
    'gcpRemainingUsd', 'gcpSpentUsd', 'gcpCreditBar', 'gcpEndDate',
    'gcpCreditAuthState', 'gcpSyncMeta', 'gcpUsageBreakdown', 'gcpCancelChecklist', 'gcpChecklistProgress',
    'linkGcpCredits', 'linkGcpCostBreakdown', 'linkGcpManageBilling', 'linkCloudBilling',
  ].map((id) => [id, makeEl()]));

  const sandbox = {
    document: { getElementById: (id) => elements[id] || null },
    escapeHtml: (s) => String(s ?? ''),
    _gcpBillingConsoleUrl: '',
  };
  vm.createContext(sandbox);
  vm.runInContext(slice, sandbox);

  sandbox._renderGcpCreditSummary({
    lifecycle: {
      project_label: 'project-315ba820-5cae-400a-924',
      days_remaining: 89,
      phase: 'healthy',
      display_remaining_formatted: '¥47,462',
      display_original_formatted: '¥49,124',
      display_spent_formatted: '¥1,662',
      remaining_percent: 97,
      synced_credit_name: 'Welcome credit',
      last_synced_at: '2026-11-26T06:00:00.000Z',
      trial_end_date: '2027-02-24',
      tracked_translation_input_chars: 12000,
      tracked_translation_output_chars: 11500,
      tracked_translation_spent_usd: 0.24,
      lifecycle_links: {
        credits_url: 'https://console.cloud.google.com/billing/01AAAA-BBBBBB-CCCCCC/credits',
        cost_breakdown_url: 'https://console.cloud.google.com/billing/01AAAA-BBBBBB-CCCCCC/reports',
        manage_billing_url: 'https://console.cloud.google.com/billing/01AAAA-BBBBBB-CCCCCC/manage',
      },
      checklist_steps: [
        { id: 'open_billing', title: '결제 콘솔', desc: '확인' },
        { id: 'disable_billing_or_close', title: '결제 닫기', desc: '중지' },
      ],
      cancel_checklist_done: ['open_billing'],
    },
    credentials: {
      auth_mode: 'gcp_adc',
      nmt_available: true,
    },
  });

  assert.equal(elements.gcpCreditPill.className, 'gcp-pill is-healthy');
  assert.equal(elements.gcpCreditPillText.textContent, 'GCP D-89 · 97%');
  assert.equal(elements.gcpDdayBadge.textContent, 'D-89');
  assert.equal(elements.gcpEndDate.textContent, '만료일: 2027-02-24 (D-89)');
  assert.equal(elements.gcpRemainingUsd.textContent, '¥47,462');
  assert.equal(elements.gcpSpentUsd.textContent, '사용 ¥1,662 / ¥49,124');
  assert.equal(elements.gcpCreditBar.style.width, '97%');
  assert.equal(elements.gcpCreditAuthState.textContent, 'GCP ADC 연결됨');
  assert.equal(elements.gcpChecklistProgress.textContent, '1/2');
  assert.match(elements.gcpSyncMeta.textContent, /실시간 동기화됨 · Welcome credit \(97% 남음\)/);
  assert.match(elements.gcpUsageBreakdown.textContent, /자동 집계 · 번역 입력 12,000자 · 출력 11,500자 \(\$0\.24\)/);
  assert.equal(elements.linkGcpCredits.href, 'https://console.cloud.google.com/billing/01AAAA-BBBBBB-CCCCCC/credits');
});
