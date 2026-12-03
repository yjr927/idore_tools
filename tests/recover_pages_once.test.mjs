import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { recoverPagesOnce } from '../scripts/recover_pages_once.mjs';

const options = { repository: 'yjr927/idore_tools', ref: 'refs/heads/main', token: 'never-log-secret' };
const target = 'https://api.github.com/repos/yjr927/idore_tools/pages/deployments/bcd571ac231d147f29487bd36eeb75cf28c07323';
const run = { id: 46996233480, status: 'completed', conclusion: 'cancelled',
  head_sha:'bcd571ac231d147f29487bd36eeb75cf28c07323', workflow_id:415329261 };
const progress = { body: { status: 'deployment_in_progress' } };
function fixture(responses, repeatProgress = false) {
  const calls = [], logs = [];
  let clock = 0;
  return { calls, logs, deps: {
    now: () => clock, sleep: async ms => { clock += ms; }, log: value => logs.push(value),
    fetchImpl: async (url, init) => {
      calls.push({ url, ...init });
      const response = responses.shift() || (repeatProgress && progress);
      assert.ok(response, 'Unexpected request');
      if (response.throw) throw new Error('never-log-secret private transport data');
      return { ok: (response.http || 200) < 400, status: response.http || 200,
        json: async () => response.body };
    },
  } };
}

test('fixed incident is cancelled once only after observing progress and confirming its workflow was cancelled', async () => {
  const f = fixture([progress, { body: run }, { http: 204 }, progress, { body: { status: 'deployment_cancelled' } }]);
  assert.deepEqual(await recoverPagesOnce(options, f.deps), { status: 'deployment_cancelled', cancelled: true });
  assert.deepEqual(f.calls.map(c => [c.method, c.url]), [
    ['GET', target], ['GET', 'https://api.github.com/repos/yjr927/idore_tools/actions/runs/46996233480'],
    ['POST', target + '/cancel'], ['GET', target], ['GET', target],
  ]);
  assert.ok(f.calls.every(c => c.redirect === 'error'));
  assert.ok(f.logs.every(line => !line.includes(options.token)));
});

test('already terminal incident is safe to rerun and never cancels anything', async () => {
  for (const status of ['succeed', 'deployment_failed', 'deployment_cancelled', 'deployment_content_failed',
    'deployment_perms_error', 'deployment_lost']) {
    const f = fixture([{ body: { status } }]);
    assert.deepEqual(await recoverPagesOnce(options, f.deps), { status, cancelled: false });
    assert.equal(f.calls.length, 1);
    assert.equal(f.calls[0].method, 'GET');
  }
});

test('the observed empty legacy status requires exact cancelled workflow ownership and is never success', async () => {
  const empty = {body:{status:''}};
  const f = fixture([empty,{body:run},{http:204},empty,{body:{status:'deployment_cancelled'}}]);
  assert.deepEqual(await recoverPagesOnce(options,f.deps),{status:'deployment_cancelled',cancelled:true});
  assert.equal(f.calls.filter(c=>c.method==='POST').length,1);
  for (const patch of [{head_sha:'f'.repeat(40)},{workflow_id:1}]) {
    const denied=fixture([empty,{body:{...run,...patch}}]);
    await assert.rejects(recoverPagesOnce(options,denied.deps),/not confirmed cancelled/);
    assert.ok(denied.calls.every(c=>c.method==='GET'));
  }
});

test('unknown, missing, or unreadable deployment cannot be cancelled or treated as recovered', async () => {
  for (const response of [{ body: {} }, { body: { status: 'unknown_status' } }, { http: 404 }, { throw: true }]) {
    const f = fixture([response]);
    await assert.rejects(recoverPagesOnce(options, f.deps), error => !error.message.includes('never-log-secret'));
    assert.equal(f.calls.length, 1);
    assert.equal(f.calls[0].method, 'GET');
  }
});

test('a still-running workflow, different run, or other conclusion cannot be cancelled', async () => {
  for (const patch of [{ id: 1 }, { status: 'in_progress' }, { conclusion: 'success' }, { conclusion: 'failure' }]) {
    const f = fixture([progress, { body: { ...run, ...patch } }]);
    await assert.rejects(recoverPagesOnce(options, f.deps), /not confirmed cancelled/);
    assert.equal(f.calls.length, 2);
    assert.ok(f.calls.every(c => c.method === 'GET'));
  }
});

test('ambiguous cancellation is never retried and cannot authorize a new publication', async () => {
  for (const failure of [{ throw: true }, { http: 500 }]) {
    const f = fixture([progress, { body: run }, failure]);
    await assert.rejects(recoverPagesOnce(options, f.deps), error => !error.message.includes('never-log-secret'));
    assert.equal(f.calls.filter(c => c.method === 'POST').length, 1);
    assert.equal(f.calls.length, 3);
  }
});

test('cancellation must reach a known terminal state within the bounded polling window', async () => {
  const f = fixture([progress, { body: run }, { http: 204 }], true);
  await assert.rejects(recoverPagesOnce(options, f.deps), /timed out/);
  assert.equal(f.calls.filter(c => c.method === 'POST').length, 1);
  assert.ok(f.calls.length <= 63);
  assert.ok(f.calls.every(c => c.url === target || c.url === target + '/cancel' || c.url.endsWith('/actions/runs/46996233480')));
});

test('repository, branch, and authentication restrictions precede any request', async () => {
  for (const patch of [{ repository: 'other/repo' }, { ref: 'refs/heads/other' }, { token: '' }]) {
    const f = fixture([]);
    await assert.rejects(recoverPagesOnce({ ...options, ...patch }, f.deps), /restricted/);
    assert.equal(f.calls.length, 0);
  }
});

test('one-incident workflow only publishes saved site after recovery and cannot start paid generation', () => {
  const workflow = readFileSync(new URL('../.github/workflows/recover-pages-once.yml', import.meta.url), 'utf8');
  assert.match(workflow, /paths: \['\.github\/workflows\/recover-pages-once\.yml'\]/);
  assert.match(workflow, /group: pages\s+cancel-in-progress: false/);
  assert.match(workflow, /contents: read/);
  assert.doesNotMatch(workflow, /schedule:|workflow_run:|contents: write|secrets\.|run_agent|run_pipeline|run_duo|openrouter|seedance/i);
  assert.ok(workflow.indexOf('run: node scripts/recover_pages_once.mjs') < workflow.indexOf('Check out the latest saved website after recovery'));
  assert.ok(workflow.indexOf('Check out the latest saved website after recovery') < workflow.indexOf('actions/upload-pages-artifact'));
  assert.match(workflow, /uses: \.\/\.github\/actions\/deploy-pages/);
});
