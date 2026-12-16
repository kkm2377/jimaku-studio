const test = require('node:test');
const assert = require('node:assert/strict');

const {
  extractBillingContextFromUrl,
  parseMoneyText,
  parseCreditDate,
  parseCreditsTableFromRows,
} = require('../gcp-credits-sync.js');

test('extractBillingContextFromUrl은 결제 계정 ID, 프로젝트 ID, authuser 및 credits 페이지 여부를 추출합니다', () => {
  const ctx = extractBillingContextFromUrl(
    'https://console.cloud.google.com/billing/01AAAA-BBBBBB-CCCCCC/credits/all?authuser=1&project=demo-gcp-project-123456',
  );
  assert.deepEqual(ctx, {
    billing_account_id: '01AAAA-BBBBBB-CCCCCC',
    project_id: 'demo-gcp-project-123456',
    authuser: '1',
    is_credits_page: true,
  });

  const nonCredits = extractBillingContextFromUrl(
    'https://console.cloud.google.com/billing/01AAAA-BBBBBB-CCCCCC/overview?project=my-proj',
  );
  assert.equal(nonCredits.billing_account_id, '01AAAA-BBBBBB-CCCCCC');
  assert.equal(nonCredits.project_id, 'my-proj');
  assert.equal(nonCredits.is_credits_page, false);
});

test('parseMoneyText는 JPY, USD, KRW, EUR 금액과 통화 코드를 정확히 파싱합니다', () => {
  assert.deepEqual(parseMoneyText('¥25,397.04'), {
    currency_code: 'JPY',
    currency_symbol: '¥',
    amount: 25397.04,
  });
  assert.deepEqual(parseMoneyText('￥49,124.00'), {
    currency_code: 'JPY',
    currency_symbol: '¥',
    amount: 49124,
  });
  assert.deepEqual(parseMoneyText('$156.20'), {
    currency_code: 'USD',
    currency_symbol: '$',
    amount: 156.2,
  });
  assert.deepEqual(parseMoneyText('US$300.00'), {
    currency_code: 'USD',
    currency_symbol: '$',
    amount: 300,
  });
  assert.deepEqual(parseMoneyText('₩310,000'), {
    currency_code: 'KRW',
    currency_symbol: '₩',
    amount: 310000,
  });
  assert.deepEqual(parseMoneyText('€120.50'), {
    currency_code: 'EUR',
    currency_symbol: '€',
    amount: 120.5,
  });
  assert.equal(parseMoneyText('-'), null);
});

test('parseCreditDate는 영어·한국어·일본어·ISO 날짜를 YYYY-MM-DD로 정규화합니다', () => {
  assert.equal(parseCreditDate('August 28, 2026'), '2026-08-28');
  assert.equal(parseCreditDate('Nov 27, 2026'), '2026-11-27');
  assert.equal(parseCreditDate('November 27, 2026'), '2026-11-27');
  assert.equal(parseCreditDate('2026-11-27'), '2026-11-27');
  assert.equal(parseCreditDate('2026년 11월 27일'), '2026-11-27');
  assert.equal(parseCreditDate('2026年11月27日'), '2026-11-27');
  assert.equal(parseCreditDate('2026. 11. 27.'), '2026-11-27');
  assert.equal(parseCreditDate('invalid-date'), null);
});

test('parseCreditsTableFromRows는 실제 GCP Credits 스크린샷 행을 파싱하고 Expired 행을 건너뜁니다', () => {
  const url = 'https://console.cloud.google.com/billing/01AAAA-BBBBBB-CCCCCC/credits/all?authuser=1&project=demo-gcp-project-123456';
  const headers = [
    'Credit name',
    'Status',
    'Percent remaining',
    'Remaining value',
    'Original value',
    'Start date',
    'End date',
    'Credit ID',
  ];
  const rows = [
    ['Previous promo', 'Expired', '0%', '¥0.00', '¥10,000.00', 'May 1, 2026', 'August 1, 2026', 'CR-0001'],
    ['Welcome credit', 'Expiring in 3 days', '52%', '¥25,397.04', '¥49,124.00', 'August 28, 2026', 'November 27, 2026', 'CR-9999'],
  ];

  const snapshot = parseCreditsTableFromRows(headers, rows, url);
  assert.ok(snapshot);
  assert.equal(snapshot.billing_console_url, url);
  assert.equal(snapshot.billing_account_id, '01AAAA-BBBBBB-CCCCCC');
  assert.equal(snapshot.project_label, 'demo-gcp-project-123456');
  assert.equal(snapshot.synced_credit_name, 'Welcome credit');
  assert.equal(snapshot.synced_status_text, 'Expiring in 3 days');
  assert.equal(snapshot.currency_code, 'JPY');
  assert.equal(snapshot.currency_symbol, '¥');
  assert.equal(snapshot.synced_remaining_amount, 25397.04);
  assert.equal(snapshot.synced_original_amount, 49124);
  assert.equal(snapshot.synced_percent_remaining, 52);
  assert.equal(snapshot.trial_start_date, '2026-08-28');
  assert.equal(snapshot.trial_end_date, '2026-11-27');
  assert.ok(Date.parse(snapshot.last_synced_at));
});

test('parseCreditsTableFromRows는 한국어 헤더·KRW 통화·무료 체험 우선순위 및 컬럼 위치 폴백을 지원합니다', () => {
  const koSnapshot = parseCreditsTableFromRows(
    ['크레딧 이름', '상태', '남은 비율', '남은 금액', '원래 금액', '시작일', '종료일'],
    [
      ['일반 프로모션', '활성', '80%', '₩80,000', '₩100,000', '2026. 9. 1.', '2026. 12. 1.'],
      ['구 만료 크레딧', '만료됨', '0%', '₩0', '₩50,000', '2026년 1월 1일', '2026년 4월 1일'],
      ['무료 체험 크레딧', '3일 후 만료', '62%', '₩310,000', '₩500,000', '2026년 8월 28일', '2026년 11월 27일'],
    ],
    'https://console.cloud.google.com/billing/AAAAAA-BBBBBB-CCCCCC/credits',
  );
  assert.ok(koSnapshot);
  assert.equal(koSnapshot.synced_credit_name, '무료 체험 크레딧');
  assert.equal(koSnapshot.currency_code, 'KRW');
  assert.equal(koSnapshot.currency_symbol, '₩');
  assert.equal(koSnapshot.synced_remaining_amount, 310000);
  assert.equal(koSnapshot.synced_original_amount, 500000);
  assert.equal(koSnapshot.synced_percent_remaining, 62);
  assert.equal(koSnapshot.trial_start_date, '2026-08-28');
  assert.equal(koSnapshot.trial_end_date, '2026-11-27');

  // 헤더가 비어 있어도 표준 GCP Credits 컬럼 위치 폴백 + USD 파싱 동작
  const fallbackSnapshot = parseCreditsTableFromRows(
    [],
    [
      ['Free Trial', 'Active', '52%', 'US$156.20', '$300.00', '2026-08-28', 'Nov 27, 2026'],
    ],
    'https://console.cloud.google.com/billing/111111-222222-333333/credits',
  );
  assert.ok(fallbackSnapshot);
  assert.equal(fallbackSnapshot.currency_code, 'USD');
  assert.equal(fallbackSnapshot.currency_symbol, '$');
  assert.equal(fallbackSnapshot.synced_remaining_amount, 156.2);
  assert.equal(fallbackSnapshot.synced_original_amount, 300);
  assert.equal(fallbackSnapshot.synced_percent_remaining, 52);
  assert.equal(fallbackSnapshot.trial_end_date, '2026-11-27');

  // 모든 행이 만료됨이면 null 반환
  const allExpired = parseCreditsTableFromRows(
    ['クレジット名', 'ステータス', '残高の割合', '残額', '元の金額', '開始日', '終了日'],
    [
      ['無料トライアル', '期限切れ', '0%', '¥0', '¥40,000', '2026年1月1日', '2026年4月1日'],
    ],
    'https://console.cloud.google.com/billing/111111-222222-333333/credits',
  );
  assert.equal(allExpired, null);
});
