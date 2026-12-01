import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

class Element {
  constructor(tag) { this.tagName = tag; this.children = []; this.attributes = {}; this.listeners = {}; this.dataset = {}; this.hidden = false; }
  set textContent(value) { this.ownText = String(value); this.children = []; }
  get textContent() { return (this.ownText || '') + this.children.map(c => c.textContent || '').join(''); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.ownText = ''; this.children = nodes; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  querySelectorAll(selector) {
    const tags = selector.split(',').map(tag => tag.trim());
    return this.children.flatMap(child => [...(tags.includes(child.tagName) ? [child] : []), ...(child.querySelectorAll?.(selector) || [])]);
  }
  pause() { this.paused = true; }
}

function harness(query = '') {
  const root = new Element('main');
  const context = vm.createContext({
    URL, URLSearchParams, location:new URL('https://yjr927.github.io/idore_tools/materials.html' + query),
    window:{addEventListener() {}},
    document:{readyState:'loading', body:{dataset:{page:'materials'}}, addEventListener() {},
      createElement:tag => new Element(tag), createTextNode:text => ({textContent:text}),
      querySelector:selector => selector === '#materials-root' ? root : null},
  });
  const source = readFileSync(new URL('../site/workspace.js', import.meta.url), 'utf8').replace(/\}\)\(\);\s*$/, `
    window.materialTests = {mediaUrl, materialMedia, renderMaterials,
      setRows(rows) { characters = rows; charactersLoaded = true; charactersError = false; }};
  })();`);
  vm.runInContext(source, context);
  return {api:context.window.materialTests, root};
}

const revision = '1'.repeat(40);
const archive = (name, ext, character = 'Mori', category = '图片') =>
  'https://raw.githubusercontent.com/yjr927/idore_tools/' + revision + '/material-archive/' +
  [character, category, name + '.' + ext].map(encodeURIComponent).join('/');
const row = (media_type, name, category, ext, extras = {}) => ({
  id:name, folder_type:'character', ip:'Mori', character_group:'Mori', collection:category,
  name, filename:name + '.' + ext, media_type,
  [media_type === 'image' ? 'image_url' : 'media_url']:archive(name, ext, 'Mori', category),
  enabled:false, material_group:'male', cast_type:'solo', ...extras,
});

test('archive URLs are pinned to the exact repository, content kind and safe filename', () => {
  const {api} = harness();
  for (const [kind, ext] of [['image','png'], ['image','webp'], ['video','mp4'], ['audio','mp3']]) {
    const uri = archive('005_头像_原始名', ext);
    assert.equal(api.mediaUrl(uri, kind), uri);
  }
  const uri = archive('sample', 'mp4');
  const invalid = [uri.replace(revision, 'main'), uri.replace('yjr927', 'other'),
    uri.replace('material-archive', 'unapproved'), uri + '?token=x', uri + '#fragment',
    uri.replace('https:', 'http:'), uri.replace('Mori', '%2e%2e'),
    uri.replace('Mori', 'Mori%2f..'), uri.replace('Mori', 'Mori%252f..'),
    uri.replace('Mori', 'Mori%5c..'), 'javascript:alert(1)', 'data:video/mp4;base64,x'];
  for (const value of invalid) assert.equal(api.mediaUrl(value, 'video'), '', value);
  assert.equal(api.mediaUrl(uri, 'audio'), '');
  assert.equal(api.mediaUrl(archive('script', 'html'), 'image'), '');
  assert.equal(api.materialMedia(row('unsupported', 'bad', '图片', 'png')), null);
  const prism = 'https://raw.githubusercontent.com/yjr927/idore_tools/' + revision + '/site/characters/Prism/角色01.png';
  assert.equal(api.materialMedia({image_url:prism}).kind, 'image');
});

test('each character is one folder and its original categories remain inside it', () => {
  const rows = [row('image', '头像', '图片', 'png'), row('audio', '音色样本', '音色', 'mp3'),
    row('video', '全天', '引导视频', 'mp4'),
    row('image', '立绘', '图片', 'png', {ip:'Lumen', character_group:'Lumen'}),
    row('image', '角色01', '日常图', 'png', {folder_type:undefined, ip:'Prism_Academy_人物原图'})];
  const top = harness(); top.api.setRows(rows); top.api.renderMaterials();
  const cards = top.root.querySelectorAll('a').filter(a => a.className === 'ip-card');
  assert.equal(cards.length, 3);
  assert.deepEqual(cards.map(a => a.querySelectorAll('h3')[0].textContent), ['Mori','Lumen','Prism_Academy_人物原图']);
  const mori = harness('?ip=Mori'); mori.api.setRows(rows); mori.api.renderMaterials();
  const categories = mori.root.querySelectorAll('a').filter(a => a.className === 'variant-card');
  assert.deepEqual(categories.map(a => a.querySelectorAll('h3')[0].textContent), ['图片','引导视频','音色']);
  for (const link of categories) assert.equal(new URL(link.href, 'https://example.test').searchParams.get('ip'), 'Mori');
  assert.equal(mori.root.querySelectorAll('img').length, 0);
});

test('mixed media keep original names and load video/audio only after a user starts playback', () => {
  const {api, root} = harness('?ip=Mori&collection=轻互动');
  const rows = [row('image', '001_原图_UUID', '轻互动', 'webp'),
    row('video', '002_动作_UUID', '轻互动', 'mp4'), row('audio', '003_音色_UUID', '轻互动', 'mp3')];
  api.setRows(rows); api.renderMaterials();
  assert.deepEqual(root.querySelectorAll('h3').map(h => h.textContent), rows.map(r => r.name));
  const [image] = root.querySelectorAll('img');
  assert.equal(image.loading, 'lazy');
  const media = root.querySelectorAll('audio, video');
  assert.equal(media.length, 2);
  for (const player of media) { assert.equal(player.preload, 'none'); assert.equal(player.controls, true); assert.ok(!player.autoplay); }
  const [video] = root.querySelectorAll('video'); const [audio] = root.querySelectorAll('audio');
  video.listeners.play(); assert.equal(audio.paused, true);
  const links = root.querySelectorAll('a').filter(a => a.className === 'text-link');
  assert.equal(links.length, 3); assert.equal(links[2].href, rows[2].media_url);
  assert.ok(root.textContent.includes('仅展示'));
});
