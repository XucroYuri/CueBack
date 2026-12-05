'use strict';

// Compare the production formatter and parser with independent arithmetic.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../cueback/web/app.js'), 'utf8');
const begin = source.indexOf('  function code(');
const end = source.indexOf('  function evidence(', begin);
assert.ok(begin >= 0 && end > begin, 'time functions must be present');
const api = vm.createContext({});
vm.runInContext(source.slice(begin, end), api);
const parse = raw => JSON.parse(JSON.stringify(api.parseTimeInput(raw)));

function format(ms, input) {
  const value = BigInt(ms);
  const hours = value / 3600000n;
  const min = value / 60000n % 60n;
  const sec = value / 1000n % 60n;
  const milli = value % 1000n;
  return `${hours ? `${String(hours).padStart(input ? 2 : 1, '0')}:` : ''}`
    + `${String(min).padStart(2, '0')}:${String(sec).padStart(2, '0')}.${String(milli).padStart(3, '0')}`;
}

test('format and parse retain every generated safe millisecond', () => {
  const cases = [0, 1, 999, 1000, 59999, 60000, 3599999, 3600000,
    99*3600000+123456, 100*3600000+123456, 250*3600000+456789,
    Number.MAX_SAFE_INTEGER-1, Number.MAX_SAFE_INTEGER];
  let seed = 0x10203040n;
  for (let i = 0; i < 10000; i++) {
    seed = (seed*1664525n+1013904223n) & ((1n<<53n)-1n);
    cases.push(Number(seed));
  }
  for (const ms of cases) {
    assert.equal(api.code(ms), format(ms, false));
    assert.equal(api.code(ms, true), format(ms, true));
    assert.deepEqual(parse(api.code(ms, true)), {ms});
  }
});

test('literal fractions, range and unsafe integers are rejected or normalized', () => {
  for (const [raw, ms] of [['00:01.2', 1200], ['00:01.23', 1230], ['00:01.234', 1234],
    [' 1:02:03.004 ', 3723004], ['100:02:03.456', 360123456], ['000:00:01', 1000]]) {
    assert.deepEqual(parse(raw), {ms});
  }
  for (const raw of ['', '12', '12:60', '60:01', '00:01.', '00:01.0001', '-1:00',
    '9999999999:59:59.999', '00000000000:00:00', '1:00:00.0.0']) {
    assert.ok(parse(raw).error, raw);
  }
});
