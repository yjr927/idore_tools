import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const context = vm.createContext({
  location: new URL('https://example.test/discovery.html'), URL, URLSearchParams,
  fetch: () => new Promise(() => {}),
  document: {
    querySelectorAll: () => [],
    querySelector: () => ({addEventListener() {}})
  }
});
vm.runInContext(readFileSync(new URL('../site/app.js', import.meta.url), 'utf8'), context);
const {castOf, currentCollectionScope, observedParticipantCount} =
  vm.runInContext('({castOf, currentCollectionScope, observedParticipantCount})', context);
const solo = {source_kind:'chatgpt_work', original_watched:true, kind:'hands',
  material_group:'male', checks:{solo:true}};

test('only an explicitly observed pair gets the duo label and scope', () => {
  const oldGroup = {...solo, checks:{solo:false}};
  assert.equal(castOf(oldGroup), 'group');
  assert.equal(currentCollectionScope(oldGroup), false);
  assert.equal(castOf({...oldGroup, participant_count:2}), 'duo');
  assert.equal(currentCollectionScope({...oldGroup, participant_count:2}), true);
  assert.equal(currentCollectionScope({...oldGroup, participant_count:3}), false);
  assert.equal(currentCollectionScope({...oldGroup, participant_count:2, kind:'transition'}), false);
});

test('male-role solo and two-person dances are independent of source gender', () => {
  for (const group of ['male', 'female', 'mixed', 'unknown']) {
    assert.equal(currentCollectionScope({...solo, material_group:group}), group === 'male');
    assert.equal(currentCollectionScope({...solo, material_group:group, checks:{solo:false}, participant_count:2}), true);
  }
  assert.equal(currentCollectionScope({...solo, original_watched:false}), false);
  assert.equal(currentCollectionScope({...solo, kind:'pov'}), false);
  assert.equal(observedParticipantCount({...solo, participant_count:2}), null);
  assert.equal(currentCollectionScope({...solo, participant_count:2}), false);
});

test('new watched counts supersede old classifications without changing historical records', () => {
  const historical = {...solo, checks:{solo:false}, observed_at:'2026-12-01T14:00:00Z'};
  const current = {...solo, checks:{solo:false}, participant_count:2,
    material_classification:{subject_group:'group', original_watched:true, observed_at:'2026-12-01T14:00:00Z'},
    observations:[historical, {...solo, checks:{solo:false}, participant_count:2, observed_at:'2026-12-02T14:00:00Z'}]};
  const before = JSON.stringify(current);
  assert.equal(castOf(current), 'duo');
  assert.equal(currentCollectionScope(current), true);
  assert.equal(castOf(historical), 'group');
  assert.equal(JSON.stringify(current), before);
  assert.equal(currentCollectionScope({...current, material_classification:{subject_group:'group', original_watched:true,
    observed_at:'2026-12-03T14:00:00Z'}}), false);
});

test('classification-only count reviews label pairs without rewriting capture evidence', () => {
  const current = {...solo, checks:{solo:false}, last_seen_at:'2026-12-01T15:00:00Z',
    material_classification:{subject_group:'group', participant_count:2, material_group:'unknown',
      original_watched:true, observed_at:'2026-12-02T10:00:00-05:00'}};
  const before = JSON.stringify(current);
  assert.equal(castOf(current), 'duo');
  assert.equal(currentCollectionScope(current), true);
  assert.equal(JSON.stringify(current), before);
  for (const participant_count of [3, null, undefined]) {
    const changed = {...current, material_classification:{...current.material_classification, participant_count}};
    assert.equal(castOf(changed), 'group');
    assert.equal(currentCollectionScope(changed), false);
  }
  assert.equal(currentCollectionScope({...current, material_classification:{...current.material_classification,
    subject_group:'solo', participant_count:2}}), false);
  assert.equal(currentCollectionScope({...current, material_classification:{...current.material_classification,
    original_watched:false}}), false);
  const newerCapture = {...current, last_seen_at:'2026-12-03T15:00:00Z', participant_count:3};
  assert.equal(castOf(newerCapture), 'group');
  assert.equal(currentCollectionScope(newerCapture), false);
});
