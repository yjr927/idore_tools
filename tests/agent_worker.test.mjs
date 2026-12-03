import {test} from 'node:test';
import assert from 'node:assert/strict';
import worker from '../worker/index.mjs';

const id = '7704859708200389902';
const image = 'https://raw.githubusercontent.com/yjr927/idore_tools/' + 'a'.repeat(40) + '/site/characters/Elias/Elias%E6%95%B4%E4%BD%93.png';
function sample() {
  return {planner_contract_version:4,slot:'2026-11-22-evening', model:'openai/gpt-5.4-mini',
    trends:[{id:'tiktok-' + id, source_url:'https://www.tiktok.com/@example/video/' + id, title:'Glance back',
      mechanic:'Turns to the camera', notes:'A single cut', material_group:'male',cast_type:'solo',
      metrics:{likes:1000,views:20000}, other_creators:2, observed_at:'2026-11-22T17:02:00Z'}],
    photos:[{photo_id:'elias',name:'Matthew',character_group:'Matthew',role_id:'elias',ip:'Muyu',material_group:'male',cast_type:'solo',image_url:image}]};
}
function script() {
  return {decision:'render', trend_id:'tiktok-' + id,
    shots:['He saw the camera','One more turn','Caught again'].map((overlay,i) => ({photo_id:'elias', framing:['wide','close','medium'][i],overlay})),
    caption:'That last glance says everything.',hashtags:['#Elias','#glance']};
}
function call(endpoint, input, method = 'POST') {
  return worker.fetch(new Request('https://idore-tools.yjr927.workers.dev/agent/plan/' + endpoint,
    {method, headers:{'Content-Type':'application/json'}, body:method === 'POST' ? JSON.stringify(input) : undefined}), {});
}
test('compiles a fixed multimodal prompt with pinned images and no model host credentials', async t => {
  t.mock.method(globalThis,'fetch', () => { throw Error('unexpected external I/O'); });
  const s = sample();
  const res = await call('request',s);
  assert.equal(res.status,200);
  const payload = await res.json();
  assert.deepEqual(Object.keys(payload).sort(),['messages','model','photo_ids','planner_contract_version','response_format','source_ids']);
  assert.equal(payload.planner_contract_version,4);
  assert.deepEqual(payload.source_ids,['tiktok-'+id]);
  assert.deepEqual(payload.photo_ids,['elias']);
  assert.equal(payload.response_format.json_schema.strict,true);
  assert.equal(payload.messages[0].role,'system');
  assert.match(payload.messages[0].content,/No subtitles, on-screen text/);
  assert.deepEqual(payload.response_format.json_schema.schema.properties.shots.items.properties.overlay.enum,['']);
  assert.equal(payload.messages[1].content.at(-1).image_url.url,image);
  assert.equal(payload.model,s.model);
  assert.equal((await call('request',null,'GET')).status,405);
});
test('bounded requests and pinned input reject unrelated URLs and wrong source IDs', async () => {
  for (const bad of ['https://evil.example/pic.jpg',image.replace('a'.repeat(40),'main'),
    image.replace('/Elias/','/../'),image + '?foo=1',image.replace('/Elias/','/%2e%2e/')]) {
    const s = sample(); s.photos[0].image_url = bad;
    assert.equal((await call('request',s)).status,422);
  }
  const s = sample();
  s.trends[0].source_url += '0';
  assert.equal((await call('request',s)).status,422);
  assert.equal((await call('request',' '.repeat(270000))).status,413);
  s.model='x/other';
  assert.equal((await (await call('request',s)).json()).error,'missing_model');
});
test('only Matthew is admitted for new plans and archive references preserve unknown counts', async () => {
  const s=sample();
  s.photos[0].image_url='https://raw.githubusercontent.com/yjr927/idore_tools/'+'a'.repeat(40)+'/material-archive/2026-11-30/Matthew/图片/full.png';
  s.trends[0].metrics={views:null,likes:null};
  const res=await call('request',s);
  assert.equal(res.status,200);
  const payload=await res.json();
  assert.deepEqual(JSON.parse(payload.messages[1].content[0].text).qualified_trends[0].metrics,{views:null,likes:null});
  assert.equal(payload.messages[1].content.at(-1).image_url.url,new URL(s.photos[0].image_url).href);
  for (const group of ['Kai','Lumen']) {
    const changed=structuredClone(s);changed.photos[0].character_group=group;
    const blocked=await call('request',changed);
    assert.equal(blocked.status,422);
    assert.equal((await blocked.json()).error,'character_policy_mismatch');
  }
  const changed=structuredClone(s);changed.photos[0].image_url=changed.photos[0].image_url.replace('/Matthew/','/%252e%252e/');
  assert.equal((await call('request',changed)).status,422);
});
test('a single dated studio pick retains unobserved metrics and original casting', async () => {
  const s=sample();
  s.slot='2026-11-23-bay';
  const source=s.trends[0];
  Object.assign(source,{id:'tiktok-7709762212679683342',source_url:'https://www.tiktok.com/@mybaybie/video/7709762212679683342',
    selection_basis:'user_selected_reference',source_material_group:'unknown',source_transformation:'unknown',
    transformation:'none',metrics:{views:null,likes:4752},other_creators:0});
  const reply=await call('request',s);
  assert.equal(reply.status,200);
  const payload=await reply.json();
  const context=JSON.parse(payload.messages[1].content[0].text);
  assert.deepEqual(context.user_selected_reference.metrics,{views:null,likes:4752});
  assert.equal(context.user_selected_reference.source_material_group,'unknown');
  assert.equal(context.user_selected_reference.material_group,'male');
  assert.equal(context.user_selected_reference.source_transformation,'unknown');
  assert.equal(context.qualified_trends,undefined);
  const completed=script(); completed.trend_id=source.id;
  assert.equal((await call('accept',{slate:s,response:JSON.stringify(completed)})).status,200);
  for (const badSlot of ['2026-11-23-momoko','2026-11-24-bay','2026-11-22-evening']) {
    assert.equal((await call('request',{...s,slot:badSlot})).status,422);
  }
  const other={...source,source_url:source.source_url.replace('@mybaybie','@elsewhere')};
  assert.equal((await call('request',{...s,trends:[other]})).status,422);
  assert.equal((await call('request',{...s,trends:[source,source]})).status,422);
});
test('accepts only matched photo, valid copy and source, handles hold without side effects', async t => {
  t.mock.method(globalThis,'fetch', () => { throw Error('unexpected external I/O'); });
  const s = sample(), plan = script();
  const accept = value => call('accept', {slate:s, response:JSON.stringify(value)});
  const reply = await accept(plan);
  assert.deepEqual(await reply.json(),{...plan,shots:plan.shots.map(s=>({...s,overlay:''}))});
  assert.equal((await accept({...plan,shots:plan.shots.map(s=>({...s,overlay:''}))})).status,200);
  assert.equal((await accept({decision:'hold'})).status,422);
  for (const mutate of [
    x => {x.trend_id='other';},
    x => {x.shots[0].photo_id='unknown';},
    x => {x.shots[0].overlay={text:'invalid'};},
    x => {x.hashtags[0]='#viral';},
    x => {x.caption='';},
  ]) {
    const bad=script(); mutate(bad);
    assert.equal((await accept(bad)).status,422);
  }
  s.photos[0].cast_type = 'group';
  assert.equal((await accept(plan)).status,422);
  s.photos[0].cast_type = 'solo';
  s.trends[0].transformation = 'outfit';
  assert.equal((await accept(plan)).status,422);
  s.photos[0].styles_ready = true;
  assert.equal((await accept(plan)).status,200);
});
test('qualified motion instructions use the exact supplied source and exclude collector operation notes',async()=>{
  const s=sample();s.trends[0].transformation='none';s.photos[0].styles_ready=false;
  s.trends[0].notes='本Work只采集交接，不启动额外付费生成或TikTok投递。';
  const payload=await(await call('request',s)).json();
  const context=JSON.parse(payload.messages[1].content[0].text);
  assert.equal(context.qualified_trends[0].id,'tiktok-'+id);
  assert.equal(context.qualified_trends[0].notes,undefined);
  assert.doesNotMatch(JSON.stringify(payload),/不启动额外付费生成/);
  assert.match(payload.messages[0].content,/styles_ready=false is valid/);
  assert.match(payload.messages[0].content,/static identity photo is expected/);
  assert.match(payload.messages[0].content,/not deciding whether this work should be produced/);
  assert.ok(payload.response_format.json_schema.schema.required.includes('hold_reason'));
  assert.deepEqual(payload.response_format.json_schema.schema.properties.decision.enum,['render']);
  const stale={...s};delete stale.planner_contract_version;
  assert.deepEqual(await(await call('request',stale)).json(),{error:'planner_contract_mismatch'});
  assert.deepEqual(await(await call('request',{...s,planner_contract_version:3})).json(),{error:'planner_contract_mismatch'});
});
test('specific incompatibility reasons survive safely without returning URLs or credentials',async()=>{
  const s=sample();
  s.trends.push({...s.trends[0],id:'tiktok-7704859708200389903',source_url:'https://www.tiktok.com/@example/video/7704859708200389903'});
  const compiled=await(await call('request',s)).json();
  assert.deepEqual(compiled.response_format.json_schema.schema.properties.decision.enum,['render','hold']);
  for(const [reason,expected]of [['The identity photo is fully obscured.','The identity photo is fully obscured.'],
      ['https://private.invalid/ref?token=secret',''],['sk-or-abcdefghijklmnop',''],['x'.repeat(501),'']]){
    const response=await call('accept',{slate:s,response:JSON.stringify({decision:'hold',
      hold_reason_code:'identity_reference_unusable',hold_reason:reason})});
    assert.deepEqual(await response.json(),{decision:'hold',hold_reason_code:'identity_reference_unusable',hold_reason:expected});
  }
});
test('a qualified single suit dance with no transformation is render-only despite styles_ready=false',async()=>{
  const s=sample();s.trends[0].transformation='none';s.photos[0].styles_ready=false;
  s.trends[0].mechanic='One performer in a black suit, white shirt and blue tie shifts weight with hands at waist.';
  const compiled=await(await call('request',s)).json();
  const properties=compiled.response_format.json_schema.schema.properties;
  assert.deepEqual(properties.decision.enum,['render']);
  assert.deepEqual(properties.trend_id.enum,['tiktok-'+id]);
  assert.deepEqual(properties.shots.items.properties.photo_id.enum,['elias']);
  assert.deepEqual(properties.hold_reason.enum,['']);
  assert.match(compiled.messages[0].content,/Source clothing is observation data/);
  assert.match(compiled.messages[0].content,/only the explicit transformation field/);
  assert.match(compiled.messages[0].content,/For every new video/);
  assert.match(compiled.messages[0].content,/derived Seedream wardrobe reference supplies the final clothing/);
  assert.match(compiled.messages[0].content,/same original photo IDs/);
  assert.match(compiled.messages[0].content,/only on documented actions and the character name/);
  assert.match(compiled.messages[0].content,/invent fashion tags such as #CapeStyle/);
  assert.doesNotMatch(compiled.messages[0].content,/Preserve the approved character photo appearance/);
  assert.equal(compiled.messages[1].content.at(-1).image_url.url,image);
  assert.equal((await call('accept',{slate:s,response:JSON.stringify(script())})).status,200);
  const observedFailure={decision:'hold',hold_reason_code:'approved_styles_missing',
    hold_reason:'The approved identity photo is styles_ready=false, but this trend requires the documented suit outfit and no transformation support is available in the supplied image set.'};
  const rejected=await call('accept',{slate:s,response:JSON.stringify(observedFailure)});
  assert.equal(rejected.status,422);
  assert.deepEqual(await rejected.json(),{error:'invalid_output'});
  const incompatible=structuredClone(s);incompatible.trends[0].transformation='outfit';
  assert.equal((await call('request',incompatible)).status,422);
});
