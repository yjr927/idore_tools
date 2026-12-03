import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {webcrypto} from 'node:crypto';
import test from 'node:test';
import vm from 'node:vm';

function harness(data = {schema_version:1, items:[], updated_at:'2026-12-02T23:00:00Z'}) {
  const requests = [], values = new Map();
  const context = vm.createContext({URL, URLSearchParams, TextEncoder, crypto:webcrypto,
    location:new URL('https://yjr927.github.io/idore_tools/create.html'),
    navigator:{locks:{request:async (_name, _options, fn) => fn({})}},
    localStorage:{getItem:key => values.get(key), setItem:(key, value) => values.set(key, value)},
    fetch:async (url, options) => { requests.push({url, ...options}); return options.method === 'POST'
      ? {ok:true, status:204} : {ok:true, status:200, url, headers:{get:() => null}, text:async () => JSON.stringify(data)}; },
    window:{addEventListener() {}},
    document:{readyState:'loading', body:{dataset:{page:'production'}}, addEventListener() {},
      querySelector:() => null, querySelectorAll:() => []}});
  const source = readFileSync(new URL('../site/workspace.js', import.meta.url), 'utf8').replace(/\}\)\(\);\s*$/, `
    window.productionTests = {productionItems, loadPipeline, dispatch, github, connect() { githubToken = 'test-session'; }};
  })();`);
  vm.runInContext(source, context);
  return {api:context.window.productionTests, requests, context};
}

const sourceId = '7708009813573209351';
const queued = {id:'source-'+sourceId, production_item_id:'agent-source-'+sourceId,
  source_id:'tiktok-'+sourceId, source_url:'https://www.tiktok.com/@shob777/video/'+sourceId,
  source_title:'手势舞', participant_count:1, character:'Matthew', status:'queued', created_at:'2026-12-02T23:00:00Z'};

test('every source has a visible task before planning; the real production row replaces its placeholder', () => {
  const {api} = harness();
  const rows = api.productionItems({items:[], source_queue:[queued, queued]});
  assert.equal(rows.length, 1);
  assert.equal(rows[0].source_id, sourceId);
  assert.equal(rows[0].character, 'Matthew');
  assert.equal(rows[0].revision, '');
  const actual = {id:queued.production_item_id, status:'agent_planning', title:'已绑定的制作任务', revision:'a'.repeat(64)};
  const merged = api.productionItems({items:[actual], source_queue:[queued]});
  assert.equal(merged.length, 1);
  assert.equal(merged[0].title, actual.title);
  assert.equal(merged[0].status, 'agent_planning');
});

test('queue placeholders cannot supply actions, media or unrelated source URLs', () => {
  const {api} = harness();
  const [row] = api.productionItems({items:[], source_queue:[{...queued,
    source_url:'https://www.tiktok.com/@shob777/video/9999999999999999999',
    revision:'a'.repeat(64), video_path:'generated/video.mp4', message:'sk-or-secretcredential1234567'}]});
  assert.equal(row.source_url, '');
  assert.equal(row.revision, '');
  assert.equal(row.video, '');
  assert.ok(!row.message.includes('secretcredential'));
});

test('old unbound slot holds do not appear as extra source jobs; bound or paid video jobs stay visible', () => {
  const {api} = harness();
  const legacy = {id:'agent-old-morning', generation_method:'agent_motion', status:'needs_attention', error_code:'no_fit', plan_reserved_at:'2026-12-02T14:00:00Z'};
  const rows = api.productionItems({source_queue:[queued], items:[legacy,
    {...legacy, id:'bound-hold', source_id:'tiktok-'+sourceId}, {...legacy, id:'remote-job', remote_id:'provider-job'}]});
  assert.equal(rows.length, 3);
  assert.ok(!rows.some(row => row.id === legacy.id));
  assert.equal(api.productionItems({items:[legacy]}).length, 1);
});

test('continue production dispatches the source workflow once, never the recovery-only workflow', async () => {
  const {api, requests} = harness(); api.connect();
  await api.dispatch('sync', null, {consent:true});
  await api.dispatch('sync', null, {consent:true});
  const posts = requests.filter(row => row.method === 'POST');
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, 'https://api.github.com/repos/yjr927/idore_tools/actions/workflows/agent-motion.yml/dispatches');
  assert.deepEqual(JSON.parse(posts[0].body), {ref:'main'});
  assert.ok(requests.filter(row => row.method !== 'POST').every(row => row.url === 'https://raw.githubusercontent.com/yjr927/idore_tools/main/site/data/pipeline.json'));
  await assert.rejects(api.github('/repos/other/repo/actions/workflows/agent-motion.yml/dispatches', {method:'POST'}));
});

test('live checkpoints fall back to Pages without replacing newer progress with an older snapshot', async () => {
  const data = {schema_version:1, items:[], source_queue:[queued], updated_at:'2026-12-02T23:00:00Z'};
  const {api, context} = harness(data);
  assert.equal((await api.loadPipeline()).items.length, 1);
  const requested = [];
  context.fetch = async url => {
    requested.push(url);
    if (url.startsWith('https://raw.githubusercontent.com/')) throw new Error('temporary network failure');
    return {ok:true, status:200, url, headers:{get:() => null},
      text:async () => JSON.stringify({...data, source_queue:[], updated_at:'2026-12-02T22:00:00Z'})};
  };
  const preserved = await api.loadPipeline();
  assert.equal(preserved.items.length, 1);
  assert.equal(preserved.updated_at, data.updated_at);
  assert.equal(requested[1], 'https://yjr927.github.io/idore_tools/data/pipeline.json');
});


test('wardrobe checkpoints stay visible and only expose archived local image references', () => {
  const {api} = harness();
  const rows = api.productionItems({items:[{...queued, id:queued.production_item_id,
    status:'generating_wardrobe', wardrobe_references:[
      {name:'Matthew', image_path:'generated/wardrobe-matthew.png'},
      {name:'untrusted', image_path:'https://example.com/private.png'}]}]});
  assert.equal(rows.length, 1);
  assert.equal(rows[0].wardrobe.length, 1);
  assert.equal(rows[0].wardrobe[0].name, 'Matthew');
  assert.equal(rows[0].wardrobe[0].image, 'https://yjr927.github.io/idore_tools/generated/wardrobe-matthew.png');
  assert.equal(rows[0].status, 'generating_wardrobe');
});
