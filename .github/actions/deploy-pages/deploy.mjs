// Protocol and terminal states follow actions/deploy-pages/src/internal/{api-client,deployment}.js.
// Use the upload output ID so the eventually consistent Twirp list cannot lose the artifact.
import { appendFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';

const API = 'https://api.github.com';
const MAX_TIMEOUT = 600000;
const TERMINAL_ERRORS = new Set(['deployment_failed', 'deployment_perms_error',
  'deployment_content_failed', 'deployment_cancelled', 'deployment_lost']);

class RequestError extends Error {
  constructor(phase, status = 0, detail = '') {
    super(`${phase} failed${status ? ` (HTTP ${status})` : ' (network or invalid response)'}.${detail ? ` ${detail}` : ''}`);
    this.status = status;
  }
}

function safeErrorDetail(body, secrets) {
  // Only these diagnostic fields may leave the API response; never stringify the body.
  const clean = value => {
    if (typeof value !== 'string') return '';
    let text = value.replace(/[\p{Cc}\p{Cf}]/gu, ' ');
    for (const secret of secrets) {
      if (typeof secret === 'string' && secret) text = text.split(secret).join('[redacted]');
    }
    return text
      .replace(/(?:https?:\/\/|www\.)\S+/gi, '[url removed]')
      .replace(/\bBearer\s+\S+/gi, 'Bearer [redacted]')
      .replace(/\b(?:github_pat_|gh[pousr]_)[A-Za-z0-9_]+\b/g, '[redacted]')
      .replace(/\b[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b/g, '[redacted]')
      .replace(/\b[A-Za-z0-9_-]{40,}\b/g, '[redacted]')
      .replace(/\s+/g, ' ').trim();
  };
  const fields = [body?.code, body?.error?.code, body?.message, body?.error?.message];
  return [...new Set(fields.map(clean).filter(Boolean))].join(' — ').slice(0, 300);
}

function positiveInteger(value, label) {
  if (!/^[1-9]\d*$/.test(String(value)) || !Number.isSafeInteger(Number(value))) {
    throw new Error(`Invalid ${label}.`);
  }
  return Number(value);
}

export async function deployPages(options, deps = {}) {
  const artifactId = positiveInteger(options.artifactId, 'artifact ID');
  const runId = positiveInteger(options.runId, 'workflow run ID');
  if (!/^[a-f0-9]{40}$/i.test(options.buildVersion || '')) throw new Error('Invalid build commit SHA.');
  if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(options.repository || '')) throw new Error('Invalid repository.');
  if (!options.token) throw new Error('Missing GitHub token.');
  if (options.apiUrl && options.apiUrl !== API) throw new Error('This action supports GitHub.com only.');
  const timeout = Math.min(positiveInteger(options.timeout ?? MAX_TIMEOUT, 'timeout'), MAX_TIMEOUT);
  const fetchImpl = deps.fetchImpl || fetch;
  const sleep = deps.sleep || delay;
  const now = deps.now || Date.now;
  const log = deps.log || console.log;
  const deadline = now() + timeout;
  const base = `/repos/${options.repository}`;
  const signal = options.signal;
  const secrets = [options.token, options.oidcRequestToken];
  let deploymentId;
  let pending = false;

  const remaining = () => {
    if (signal?.aborted) throw new Error('Pages deployment interrupted.');
    if (now() >= deadline) throw new Error('Pages deployment timed out.');
    return Math.max(1, deadline - now());
  };
  async function request(path, { method = 'GET', body, phase, cleanup = false } = {}) {
    const requestTimeout = cleanup ? 10000 : Math.min(30000, remaining());
    try {
      const requestSignal = AbortSignal.timeout(requestTimeout);
      const response = await fetchImpl(`${API}${path}`, {
        method, redirect: 'error', signal: !cleanup && signal ? AbortSignal.any([signal, requestSignal]) : requestSignal,
        headers: { Authorization: `Bearer ${options.token}`, Accept: 'application/vnd.github+json',
          'X-GitHub-Api-Version': '2022-11-28', 'Content-Type': 'application/json' },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      });
      if (!response.ok) {
        let detail = '';
        try { detail = safeErrorDetail(await response.json(), secrets); } catch { /* Keep the HTTP status. */ }
        throw new RequestError(phase, response.status, detail);
      }
      if (response.status === 204) return {};
      return await response.json();
    } catch (error) {
      // Only pre-sanitized diagnostic fields may be printed, never bodies/headers/fetch exceptions.
      if (error instanceof RequestError) throw error;
      throw new RequestError(phase);
    }
  }
  async function pause(ms) {
    await sleep(Math.min(ms, remaining()));
    remaining();
  }

  let artifact;
  for (let attempt = 0; attempt < 6; attempt++) {
    try {
      artifact = await request(`${base}/actions/artifacts/${artifactId}`, { phase: 'Artifact verification' });
      break;
    } catch (error) {
      const transient = error.status === 0 || error.status === 404 || error.status === 429 || error.status >= 500;
      if (!transient || attempt === 5) throw error;
      await pause(Math.min(1000 * 2 ** attempt, 10000));
    }
  }
  if (artifact?.id !== artifactId || artifact.workflow_run?.id !== runId || artifact.expired !== false) {
    throw new Error('Artifact does not belong to this workflow run or has expired.');
  }
  if (!Number.isSafeInteger(artifact.size_in_bytes) || artifact.size_in_bytes <= 0 || artifact.size_in_bytes > 10 * 1024 ** 3) {
    throw new Error('Invalid or oversized Pages artifact.');
  }
  if (artifact.size_in_bytes > 1024 ** 3) log('Warning: Pages artifact exceeds the recommended 1 GB size.');
  log(`Verified artifact ${artifactId} in workflow run ${runId}.`);

  let oidcToken;
  try {
    if (deps.getIdToken) oidcToken = await deps.getIdToken();
    else {
      const oidcUrl = new URL(options.oidcUrl || '');
      if (oidcUrl.protocol !== 'https:' || !options.oidcRequestToken) throw new Error();
      const response = await fetchImpl(oidcUrl.href, {
        redirect: 'error', signal: AbortSignal.timeout(Math.min(30000, remaining())),
        headers: { Authorization: `Bearer ${options.oidcRequestToken}` },
      });
      if (!response.ok) throw new Error();
      oidcToken = (await response.json()).value;
    }
    if (typeof oidcToken !== 'string' || !oidcToken || /[\r\n]/.test(oidcToken)) throw new Error();
    secrets.push(oidcToken);
  } catch {
    throw new Error('Could not obtain Pages OIDC token; ensure job permission id-token: write.');
  }

  try {
    // Deliberately one POST. A lost response must not create a second deployment.
    const created = await request(`${base}/pages/deployments`, {
      method: 'POST', phase: 'Pages deployment creation',
      body: { artifact_id: artifactId, pages_build_version: options.buildVersion, oidc_token: oidcToken },
    });
    deploymentId = String(created.id || created.status_url?.split('/').pop() || options.buildVersion);
    if (!/^[A-Za-z0-9_-]+$/.test(deploymentId)) throw new Error('Invalid Pages deployment ID.');
    pending = true;
    let pageUrl;
    try {
      pageUrl = new URL(created.page_url);
      if (pageUrl.protocol !== 'https:' || pageUrl.username || pageUrl.password) throw new Error();
    } catch { throw new Error('Missing or invalid deployed Pages URL.'); }
    log(`Created Pages deployment ${deploymentId} for ${options.buildVersion}.`);
    let errors = 0;
    while (true) {
      await pause(5000);
      let status, detail;
      try {
        const result = await request(`${base}/pages/deployments/${encodeURIComponent(deploymentId)}`, {
          phase: 'Pages deployment status',
        });
        status = result.status;
        if (TERMINAL_ERRORS.has(status)) detail = safeErrorDetail(result, secrets);
        errors = 0;
      } catch (error) {
        if (++errors >= 10 || [401, 403].includes(error.status)) throw error;
        continue;
      }
      if (status === 'succeed') {
        pending = false;
        log('Pages deployment succeeded.');
        return { page_url: pageUrl.href, deployment_id: deploymentId };
      }
      if (TERMINAL_ERRORS.has(status)) {
        pending = false;
        throw new Error(`Pages deployment ended: ${status}.${detail ? ` ${detail}` : ''}`);
      }
      log('Pages deployment is still processing.');
    }
  } catch (error) {
    if (pending && deploymentId) {
      try {
        await request(`${base}/pages/deployments/${encodeURIComponent(deploymentId)}/cancel`, {
          method: 'POST', phase: 'Pages deployment cancellation', cleanup: true,
        });
        log('Cancelled unfinished Pages deployment.');
      } catch { log('Could not confirm cancellation of unfinished Pages deployment.'); }
    }
    throw error;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const controller = new AbortController();
  process.once('SIGINT', () => controller.abort());
  process.once('SIGTERM', () => controller.abort());
  try {
    const result = await deployPages({
      artifactId: process.env.PAGES_ARTIFACT_ID, buildVersion: process.env.PAGES_BUILD_VERSION,
      repository: process.env.GITHUB_REPOSITORY, runId: process.env.GITHUB_RUN_ID,
      token: process.env.PAGES_GITHUB_TOKEN, timeout: process.env.PAGES_TIMEOUT || MAX_TIMEOUT,
      apiUrl: process.env.GITHUB_API_URL, oidcUrl: process.env.ACTIONS_ID_TOKEN_REQUEST_URL,
      oidcRequestToken: process.env.ACTIONS_ID_TOKEN_REQUEST_TOKEN, signal: controller.signal,
    });
    if (process.env.GITHUB_OUTPUT) appendFileSync(process.env.GITHUB_OUTPUT, `page_url=${result.page_url}\n`);
  } catch (error) {
    console.error(`::error::${error.message.replace(/[\r\n]/g, ' ')}`);
    process.exitCode = 1;
  }
}
