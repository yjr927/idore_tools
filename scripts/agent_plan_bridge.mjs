// Pure compiler/validator bridge. Reads bounded JSON on stdin; never calls HTTP.
import {planRequest} from '../worker/agent.mjs';

const LIMIT = 256 * 1024;
globalThis.fetch = async () => { throw new Error('network_disabled'); };
function reply(status, body) {
  const output = JSON.stringify({status,body});
  if (Buffer.byteLength(output) > LIMIT) process.stdout.write(JSON.stringify({status:413,body:{error:'result_too_large'}}));
  else process.stdout.write(output);
}
try {
  const stage = process.argv[2];
  if (!['request','accept'].includes(stage) || process.argv.length !== 3) throw new Error();
  const chunks = []; let size = 0;
  for await (const chunk of process.stdin) {
    size += chunk.length;
    if (size > LIMIT) throw new Error();
    chunks.push(chunk);
  }
  const body = new TextDecoder('utf-8', {fatal:true}).decode(Buffer.concat(chunks));
  const request = new Request('https://idore.local.invalid/agent/plan/' + stage,
    {method:'POST',headers:{'Content-Type':'application/json'},body});
  const response = await planRequest(request);
  reply(response.status, await response.json());
} catch {
  reply(400,{error:'invalid_bridge_input'});
}
