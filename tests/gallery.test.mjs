import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

function element(tag) {
  return {tagName:tag.toUpperCase(), children:[], attributes:{},
    addEventListener() {}, querySelector() { return null; },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    setAttribute(name, value) { this.attributes[name] = value; },
    removeAttribute(name) { delete this.attributes[name]; }};
}

const context = vm.createContext({
  location: new URL('https://example.test/gallery.html'),
  URL, AbortSignal, fetch: () => new Promise(() => {}),
  document: {
    addEventListener() {},
    createElement:element,
    querySelector: () => ({addEventListener() {}, setAttribute() {}})
  },
  window: {addEventListener() {}}, setInterval() {}
});
vm.runInContext(readFileSync(new URL('../site/gallery.js', import.meta.url), 'utf8'), context);
const {dailyOutput, validFilms, referenceBlocker, validNamedSchedule, namedStatus, filmDeliveryLink} =
  vm.runInContext('({dailyOutput, validFilms, referenceBlocker, validNamedSchedule, namedStatus, filmDeliveryLink})', context);

function film(char, stamp, method = 'agent_motion') {
  const sha256 = char.repeat(64);
  const id = 'video-' + sha256.slice(0, 24);
  return {id, sha256, kind: 'character', generation_method: method,
    video_path: 'generated/' + id + '.mp4', generated_at: stamp};
}

test('manual delivery opens a fixed single-film preview only for a valid character film', () => {
  const record = film('a', '2026-11-22T05:00:00Z', 'original_character_edit');
  const action = filmDeliveryLink(record, null);
  const url = new URL(action.href);
  assert.equal(url.origin, 'https://idore-tools.yjr927.workers.dev');
  assert.equal(url.pathname, '/sandbox/tiktok');
  assert.deepEqual([...url.searchParams], [['film', record.sha256]]);
  assert.equal(action.label, '发送到 TikTok 草稿');
  for (const state of ['processing', 'reserved', 'uncertain', 'rejected', 'failed']) {
    assert.equal(filmDeliveryLink(record, {state}).label, '查看投递状态');
  }
  for (const state of ['delivered', 'published']) {
    assert.equal(filmDeliveryLink(record, {state}).label, '查看投递回执');
  }
  assert.equal(filmDeliveryLink({...record, kind:'api_test'}, null), null);
  assert.equal(filmDeliveryLink({...record, video_path:'https://untrusted.test/video.mp4'}, null), null);
  assert.equal(filmDeliveryLink({...record, id:'video-wrong'}, null), null);
  assert.equal(filmDeliveryLink({...record, sha256:'a'.repeat(63)}, null), null);
});

test('daily goal counts distinct completed films on the New York day and only confirmed delivery', () => {
  const day = Date.parse('2026-11-23T02:00:00Z');
  const received = film('a', '2026-11-22T05:00:00Z');
  const processing = film('b', '2026-11-23T02:00:00Z', 'original_character_edit');
  const previous = film('c', '2026-11-22T04:59:59Z');
  const archive = {...film('d', '2026-11-23T00:00:00Z'), timestamp_basis: 'workflow_artifact'};
  const legacy = film('e', '2026-11-22T21:00:00Z', 'photo_sequence');
  const invalid = {...film('f', '2026-11-22T21:00:00Z'), video_path: 'elsewhere.mp4'};
  const films = validFilms([received, received, processing, previous, archive, legacy, invalid]);
  const feed = {connected: true, receipts:{
    [received.sha256]: {state: 'delivered'}, [processing.sha256]: {state: 'processing'},
    [previous.sha256]: {state: 'published'}
  }};
  assert.equal(dailyOutput(films, feed, day).generated, 2);
  assert.equal(dailyOutput(films, feed, day).delivered, 1);
  assert.equal(dailyOutput(films, {connected: false}, day).delivered, null);
  assert.equal(dailyOutput(null, feed, day).generated, null);
});

test('older references show the exact missing classification and preserve material blockers', () => {
  const known = {status:'waiting_classification', material_group:'female', cast_type:'solo', transformation:'unknown'};
  assert.equal(referenceBlocker(known), '待核实换装或妆容变化');
  assert.equal(referenceBlocker({...known, material_group:'unknown'}), '待核实素材分组');
  assert.equal(referenceBlocker({...known, material_group:'unknown', cast_type:'unknown'}), '待核实素材分组和人数');
  assert.equal(referenceBlocker({status:'waiting_material', message:'等待同分组、同人数的角色素材。'}), '等待同分组、同人数的角色素材。');
});

test('a commissioned character remake counts as a film without claiming a verified trend', () => {
  const record = {...film('b', '2026-12-01T17:00:00Z', 'character_remake'),
    selection_basis:'user_requested_remake', trend_verified:false,
    source_url:'https://www.tiktok.com/@bizzyboom/video/7706633304702848276'};
  const {filmNotes} = vm.runInContext('({filmNotes})', context);
  const notes = filmNotes(record);
  assert.equal(notes.remake, true);
  assert.equal(notes.trend, false);
  assert.equal(dailyOutput(validFilms([record]), {connected:false}, Date.parse(record.generated_at)).generated, 1);
});

test('duo films count on ordinary dates and remain downloadable while pending review; clay is not a finished film', () => {
  const stamp = '2026-12-02T16:00:00Z';
  const record = {...film('d', stamp, 'duo_motion'), title:'Matthew + Lumen · Duo dance',
    participant_count:2, source_roles:['Matthew', 'Lumen'], material_group:'male',
    caption:'Two steps, one beat.', hashtags:['#Matthew', '#Lumen', '#DuetDance'],
    status:'pending_review', approval:{status:'pending'}};
  const clayPath = 'generated/clay-duo-7712632646970494222.mp4';
  const clay = {...film('e', stamp, 'duo_motion'), kind:'clay', video_path:clayPath};
  const inProgress = {...film('f', stamp, 'duo_motion'), video_path:clayPath,
    status:'rendering_clay', clay_path:clayPath};
  const visible = validFilms([record, record, clay, inProgress]);
  assert.equal(visible.length, 1);
  assert.equal(visible[0].sha, record.sha256);
  assert.equal(dailyOutput(visible, {connected:false}, Date.parse(stamp), null).generated, 1);
  assert.equal(dailyOutput(visible, {connected:true, receipts:{}}, Date.parse(stamp), null).delivered, 0);
  assert.equal(filmDeliveryLink(clay, null), null);
  assert.equal(filmDeliveryLink(inProgress, null), null);
  context.pendingDuo = record;
  try {
    vm.runInContext('queue = [pendingDuo]; feed = {connected:false};', context);
    const {cardFor, filmStatus} = vm.runInContext('({cardFor, filmStatus})', context);
    assert.equal(filmStatus(visible[0])[0], '已生成 · 待审核');
    const card = cardFor(visible[0]);
    const descendants = node => [node, ...(node.children || []).flatMap(descendants)];
    const nodes = descendants(card);
    const download = nodes.find(node => node.tagName === 'A' && node.download);
    assert.equal(download.textContent, '下载 MP4');
    assert.equal(download.download, record.id + '.mp4');
    assert.equal(download.href, new URL(record.video_path, context.location).href);
    assert.equal(nodes.find(node => node.tagName === 'VIDEO').src, download.href);
    assert.ok(nodes.some(node => node.textContent === '已生成 · 待审核'));
    assert.ok(!nodes.some(node => node.textContent === '已送达 TikTok 收件箱'));
  } finally {
    vm.runInContext('queue = null; feed = null; cardCache.clear();', context);
    delete context.pendingDuo;
  }
});

test('replaced captioned exports are excluded from gallery, counts and delivery', () => {
  const stamp = '2026-12-02T15:00:00Z';
  const old = {...film('a', stamp, 'character_remake'), hidden:true, superseded_by:'video-'+'b'.repeat(24)};
  const replacement = {...film('b', stamp, 'character_remake'), supersedes:old.id, subtitles:false};
  const visible = validFilms([old, replacement]);
  assert.equal(visible.length, 1);
  assert.equal(visible[0].sha, replacement.sha256);
  assert.equal(filmDeliveryLink(old, null), null);
  assert.equal(dailyOutput(visible, {connected:false}, Date.parse(stamp)).generated, 1);
});

test('a named date counts only the scheduled sources and distinct slots, with true inbox receipts', () => {
  const date = '2026-11-23', stamp = date + 'T15:30:00Z';
  const ref = (label, id) => ({title: label, slot: date + '-' + label, source_id: 'tiktok-' + id, url: 'https://www.tiktok.com/@demo/video/' + id});
  const [first, second] = [ref('one', '12345678901'), ref('two', '12345678902')];
  const schedule = validNamedSchedule({date, start_hour:9, references:[first, second]});
  const named = (char, ref) => ({...film(char, stamp, 'named_reference_motion'), sequence_slot:ref.slot,
    trend_id:ref.source_id, selection_basis:'user_selected_reference'});
  const recorded = named('a', first);
  const films = validFilms([recorded, named('b', first), {...named('c', second), trend_id:first.source_id}, film('d', stamp)]);
  const account = {connected:true, receipts:{[recorded.sha256]:{state:'delivered'}}};
  assert.equal(dailyOutput(films, account, Date.parse(stamp), schedule).generated, 1);
  assert.equal(dailyOutput(films, account, Date.parse(stamp), schedule).delivered, 1);
  assert.equal(namedStatus(first, films, [], account), '已送达 TikTok 收件箱');
  assert.equal(namedStatus(second, films, [], account), '已排期');
  assert.equal(namedStatus(second, films, [{...named('c', second),status:'preparing_motion'}], account), '提取动作中');
  assert.throws(() => validNamedSchedule({...schedule, references:[first, first]}));
  const next = '2026-11-24T15:30:00Z';
  const delayed = validFilms([{...named('e', second), generated_at:next}, film('f', next)]);
  assert.equal(dailyOutput(delayed, account, Date.parse(next), schedule).generated, 2);
});
