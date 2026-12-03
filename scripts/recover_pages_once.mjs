// One incident only: creation is recorded in job 143876297843 of cancelled run 46996233480.
// REST contract: https://docs.github.com/en/rest/pages/pages#get-the-status-of-a-github-pages-deployment
import { pathToFileURL } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';

const REPOSITORY = 'yjr927/idore_tools';
const DEPLOYMENT = 'bcd571ac231d147f29487bd36eeb75cf28c07323';
const SOURCE_RUN = 46996233480;
const BASE = `https://api.github.com/repos/${REPOSITORY}`;
const STATUS_PATH = `/pages/deployments/${DEPLOYMENT}`;
const TERMINAL = new Set(['succeed', 'deployment_failed', 'deployment_content_failed',
  'deployment_perms_error', 'deployment_cancelled', 'deployment_lost']);

export async function recoverPagesOnce(options, deps = {}) {
  if (options.repository !== REPOSITORY || options.ref !== 'refs/heads/main' || !options.token) {
    throw new Error('Recovery is restricted to the authorized repository and main branch.');
  }
  const fetchImpl = deps.fetchImpl || fetch;
  const sleep = deps.sleep || delay;
  const now = deps.now || Date.now;
  const log = deps.log || console.log;
  const deadline = now() + 180000;
  const remaining = () => {
    if (now() >= deadline) throw new Error('Recovery timed out; no new Pages deployment is permitted.');
    return deadline - now();
  };
  async function request(path, method = 'GET') {
    let response;
    try {
      response = await fetchImpl(BASE + path, {
        method, redirect: 'error', signal: AbortSignal.timeout(Math.min(30000, remaining())),
        headers: { Authorization: `Bearer ${options.token}`, Accept: 'application/vnd.github+json',
          'X-GitHub-Api-Version': '2022-11-28' },
      });
    } catch { throw new Error('Pages recovery request failed; no retry or new deployment was submitted.'); }
    if (!response.ok) throw new Error(`Pages recovery request failed (HTTP ${response.status}); stopped.`);
    if (response.status === 204) return {};
    try { return await response.json(); }
    catch { throw new Error('Invalid recovery response; stopped.'); }
  }
  function statusOf(result) {
    const status = result?.status;
    if (status !== '' && status !== 'deployment_in_progress' && !TERMINAL.has(status)) {
      const label = typeof status === 'string' && /^[a-z_]{1,80}$/.test(status) ? status : 'unavailable';
      const keys = result && typeof result === 'object' ? Object.keys(result).filter(key => /^[a-z_]{1,50}$/.test(key)).slice(0,20) : [];
      log('Deployment response shape: ' + JSON.stringify({keys, status_type: typeof status,
        status_is_null: status === null, status_string_length: typeof status === 'string' ? status.length : null,
        nested_keys: status && typeof status === 'object' ? Object.keys(status).filter(key => /^[a-z_]{1,50}$/.test(key)).slice(0,10) : []}));
      throw new Error(`Unrecognized Pages deployment state (${label}); no further action is permitted.`);
    }
    log(`Known incident deployment status: ${status || 'empty legacy status'}.`);
    return status;
  }

  // The target is not configurable. Missing/unknown deployments fail closed, including HTTP 404.
  let status = statusOf(await request(STATUS_PATH));
  if (TERMINAL.has(status)) return { status, cancelled: false };
  const run = await request(`/actions/runs/${SOURCE_RUN}`);
  if (run?.id !== SOURCE_RUN || run.head_sha !== DEPLOYMENT || run.workflow_id !== 415329261
      || run.status !== 'completed' || run.conclusion !== 'cancelled') {
    throw new Error('The incident workflow is not confirmed cancelled; deployment was not cancelled.');
  }
  // Exactly one cancellation attempt, only for the fixed deployment that this incident created.
  await request(`${STATUS_PATH}/cancel`, 'POST');
  log('Requested cancellation of the known interrupted Pages deployment.');
  while (true) {
    await sleep(Math.min(3000, remaining()));
    remaining();
    status = statusOf(await request(STATUS_PATH));
    if (TERMINAL.has(status)) return { status, cancelled: true };
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const result = await recoverPagesOnce({ repository: process.env.GITHUB_REPOSITORY,
      ref: process.env.GITHUB_REF, token: process.env.PAGES_GITHUB_TOKEN });
    console.log(`Known incident is terminal (${result.status}); the workflow may publish latest main.`);
  } catch (error) {
    console.error(`::error::${error.message}`);
    process.exitCode = 1;
  }
}
