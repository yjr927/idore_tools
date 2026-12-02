import test from 'node:test';
import assert from 'node:assert/strict';
import { deployPages } from '../.github/actions/deploy-pages/deploy.mjs';

const options = { artifactId: '15626084204', runId: '46918518706', buildVersion: 'a'.repeat(40),
  repository: 'yjr927/idore_tools', token: 'never-log-token', timeout: 60000 };
const artifact = { id: 15626084204, workflow_run: { id: 46918518706 }, expired: false, size_in_bytes: 385006635 };
function fixture(responses) {
  const calls = [], logs = [];
  let clock = 0, oidcCalls = 0;
  return { calls, logs, get oidcCalls() { return oidcCalls; }, deps: {
    now: () => clock, sleep: async ms => { clock += ms; }, log: value => logs.push(value),
    getIdToken: async () => { oidcCalls++; return 'never-log-oidc'; },
    fetchImpl: async (url, init) => {
      calls.push({ url, ...init });
      const response = responses.shift();
      assert.ok(response, `Unexpected request ${init.method} ${url}`);
      if (response.throw) throw new Error('never-log-token never-log-oidc');
      return { ok: response.status === undefined || response.status < 400,
        status: response.status || 200, json: async () => response.body };
    },
  } };
}
const created = { id: 'deployment-1', page_url: 'https://yjr927.github.io/idore_tools/' };
const posts = f => f.calls.filter(x => x.method === 'POST' && !x.url.endsWith('/cancel'));

test('invalid IDs or build SHA cannot make requests', async () => {
  for (const patch of [{ artifactId: '1\nfoo' }, { artifactId: '9007199254740992' }, { runId: '0' },
    { buildVersion: 'main' }, { repository: '../other/repo' }, { apiUrl: 'https://evil.invalid' }]) {
    const f = fixture([]);
    await assert.rejects(deployPages({ ...options, ...patch }, f.deps));
    assert.equal(f.calls.length, 0);
  }
});

test('exact REST artifact retries visibility, one create POST, actual build SHA and final URL', async () => {
  const f = fixture([{ status: 404 }, { body: artifact }, { body: created },
    { body: { status: 'deployment_in_progress' } }, { body: { status: 'succeed' } }]);
  const result = await deployPages(options, f.deps);
  assert.equal(result.page_url, created.page_url);
  assert.equal(f.oidcCalls, 1);
  assert.equal(posts(f).length, 1);
  assert.deepEqual(JSON.parse(posts(f)[0].body), { artifact_id: artifact.id,
    pages_build_version: options.buildVersion, oidc_token: 'never-log-oidc' });
  assert.ok(f.calls.slice(0, 2).every(c => c.url.endsWith(`/actions/artifacts/${artifact.id}`)));
  assert.ok(f.calls.every(c => !c.url.includes('twirp') && !c.url.includes('/artifacts?')));
  assert.ok(f.logs.every(x => !x.includes('never-log')));
});

test('artifact from other run, expired, empty or oversized is rejected before OIDC/create', async () => {
  for (const patch of [{ workflow_run: { id: 1 } }, { expired: true }, { size_in_bytes: 0 },
    { size_in_bytes: 11 * 1024 ** 3 }, { id: 1 }]) {
    const f = fixture([{ body: { ...artifact, ...patch } }]);
    await assert.rejects(deployPages(options, f.deps));
    assert.equal(posts(f).length, 0);
    assert.equal(f.oidcCalls, 0);
  }
});

test('ambiguous create failure never repeats POST or exposes response credentials', async () => {
  for (const fail of [{ throw: true }, { status: 503, body: { message: 'never-log-token' } }]) {
    const f = fixture([{ body: artifact }, fail]);
    await assert.rejects(deployPages(options, f.deps), error => !error.message.includes('never-log'));
    assert.equal(posts(f).length, 1);
    assert.equal(f.calls.length, 2);
  }
});

test('status transport error only retries GET; terminal failure stays failed', async () => {
  const f = fixture([{ body: artifact }, { body: created }, { throw: true }, { body: { status: 'succeed' } }]);
  await deployPages(options, f.deps);
  assert.equal(posts(f).length, 1);
  const failed = fixture([{ body: artifact }, { body: created }, { body: { status: 'deployment_content_failed' } }]);
  await assert.rejects(deployPages(options, failed.deps), /deployment_content_failed/);
  assert.equal(failed.calls.length, 3);
});

test('timeout cancels exactly the already-created deployment and does not return success', async () => {
  const f = fixture([{ body: artifact }, { body: created }, { body: { status: 'deployment_in_progress' } }, { status: 204 }]);
  await assert.rejects(deployPages({ ...options, timeout: 10000 }, f.deps), /timed out/);
  assert.equal(posts(f).length, 1);
  assert.equal(f.calls.filter(c => c.url.endsWith('/deployment-1/cancel') && c.method === 'POST').length, 1);
});

test('runner OIDC flow sends token only to its request endpoint and masks failure details', async () => {
  const f = fixture([{ body: artifact }, { body: { value: 'oidc-runtime-secret' } }, { body: created }, { body: { status: 'succeed' } }]);
  delete f.deps.getIdToken;
  await deployPages({ ...options, oidcUrl: 'https://token.actions.githubusercontent.com/request',
    oidcRequestToken: 'runner-secret' }, f.deps);
  assert.equal(f.calls[1].headers.Authorization, 'Bearer runner-secret');
  assert.equal(JSON.parse(posts(f)[0].body).oidc_token, 'oidc-runtime-secret');
  assert.ok(f.logs.every(x => !/secret|never-log/.test(x)));
});
