'use strict';

// Exercise the production grouping code against a deliberately simple reference.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../cueback/web/app.js'), 'utf8');
function extract(start, end) {
  const first = source.indexOf(start), last = source.indexOf(end, first);
  assert.ok(first >= 0 && last > first, start);
  return source.slice(first, last);
}
const api = vm.createContext({});
vm.runInContext(`
  const state = {groups: new Map(), clips: new Map(), favorites: new Set(), onlySaved: false};
  const selectionByFilm = new Map();
  let preparation = null;
  ${extract('  function clipRecord(', '  function search(')}
  ${extract('  function allowedHits(', '  function filmMeta(')}
  ${extract('  function addManualClip(', '  function trimFailure(')}
  globalThis.subject = {state, selectionByFilm, groupResults, allowedHits, representative, addManualClip};
`, api);
const impl = api.subject;
const plain = value => JSON.parse(JSON.stringify(value));

function reference(items) {
  const groups = new Map(), seen = new Set();
  for (const item of items) {
    const key = String(item.id);
    if (seen.has(key)) continue;
    seen.add(key);
    const film = JSON.stringify([String(item.library_id), String(item.asset_id), String(item.revision)]);
    const clip = {...item, key, film};
    if (!groups.has(film)) groups.set(film, {key: film, first: clip, hits: []});
    groups.get(film).hits.push(clip);
  }
  for (const group of groups.values()) group.hits.sort((a, b) => a.start_ms - b.start_ms || a.end_ms - b.end_ms);
  return [...groups.values()];
}

function makeItem(i, seed) {
  const start = (seed * 31 + i * 19) % 200;
  return {id: `clip-${(i*11+seed)%43}`, library_id: `library-${(i+seed)%4}`,
    asset_id: `asset-${(i*3+seed)%12}`, revision: `rev-${(i+seed)%3}`,
    title: `film-${i}`, play_start_ms: start, start_ms: start, end_ms: start + 1 + i%7,
    duration_ms: 1000, evidence: `evidence-${i}`, kind: 'window'};
}

test('group order, duplicate clips, selections, and favorites match the reference', () => {
  for (let seed = 0; seed < 240; seed++) {
    impl.state.favorites = new Set();
    impl.state.onlySaved = false;
    impl.selectionByFilm.clear();
    const clips = Array.from({length: seed % 75}, (_, i) => makeItem(i, seed));
    impl.groupResults(clips);
    const expected = reference(clips);
    assert.deepEqual(plain([...impl.state.groups.values()]), expected);
    assert.equal(impl.state.clips.size, new Set(clips.map(item => String(item.id))).size);
    for (const group of impl.state.groups.values()) {
      assert.equal(impl.representative(group).key, group.first.key);
      const selected = group.hits.at(-1);
      impl.selectionByFilm.set(group.key, selected.key);
      assert.equal(impl.representative(group).key, selected.key);
      if (seed % 2 === 0) impl.state.favorites.add(group.hits[0].key);
    }
    impl.state.onlySaved = true;
    for (const group of impl.state.groups.values()) {
      const expectedHits = group.hits.filter(hit => impl.state.favorites.has(hit.key));
      assert.deepEqual(plain(impl.allowedHits(group)), plain(expectedHits));
      const representative = impl.representative(group);
      assert.equal(representative?.key, expectedHits[0]?.key);
    }
  }
});

test('replacing and adding manual clips preserve group order and remembered selection', () => {
  const original = [makeItem(0, 0), makeItem(12, 0)];
  // Place the two distinct clips into one source revision.
  Object.assign(original[1], {library_id: original[0].library_id, asset_id: original[0].asset_id, revision: original[0].revision});
  impl.state.onlySaved = false;
  impl.groupResults(original);
  const group = [...impl.state.groups.values()][0];
  const first = group.hits[0];
  const extra = {...first, id:'manual', key:'manual', start_ms: first.start_ms + 3, end_ms: first.end_ms + 3};
  impl.addManualClip(extra, group.key);
  assert.equal(group.hits.length, 3);
  assert.equal(impl.selectionByFilm.get(group.key), 'manual');
  const replacement = {...extra, start_ms: first.start_ms + 1, end_ms: first.end_ms + 1};
  impl.addManualClip(replacement, group.key);
  assert.equal(group.hits.length, 3);
  assert.equal(impl.state.clips.get('manual'), replacement);
  const starts = Array.from(group.hits, item => item.start_ms);
  assert.deepEqual(starts, [...starts].sort((a, b) => a - b));
  assert.throws(() => impl.addManualClip(extra, 'missing film'));
});
