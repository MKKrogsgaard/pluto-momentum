// tools/fetch_prices_node.mjs  (strategy B, cloud runner for data fetch v1)
// Runs tools/fetch_prices.js UNCHANGED under Node (>= 22.21) instead of in a browser, so the
// price logic, the payload format and the SHA-256 stay exactly as backtested and as pinned.
//
//   NODE_USE_ENV_PROXY=1 node tools/fetch_prices_node.mjs YYYY-MM
//
// Writes runs/YYYY-MM/A/prices.sha256 and runs/YYYY-MM/A/prices.json (byte for byte the
// string fetchB returns, split at the first newline), then prints the SHA line and a count of
// tickers with data. Exits 1 if the month argument is malformed or fetchB returns no result.
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const month = process.argv[2];
if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(month || '')) {
  console.error('usage: node tools/fetch_prices_node.mjs YYYY-MM');
  process.exit(1);
}

// User-Agent: Yahoo answers 429 to script user agents (node, curl) and to full browser strings
// sent without its cookies; the bare "Mozilla/5.0" is served (tested Dec 2026). Only this request
// header changes; URLs, retries and parsing are fetch_prices.js's own.
const UA = 'Mozilla/5.0';
const nodeFetch = globalThis.fetch;
const sandbox = {
  fetch: (url, opts = {}) => nodeFetch(url, { ...opts, headers: { 'User-Agent': UA, ...(opts.headers || {}) } }),
  crypto: globalThis.crypto, TextEncoder, Uint8Array, Date, Math, Number, String, JSON, Array,
  Promise, setTimeout, encodeURIComponent, console,
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(readFileSync(join(ROOT, 'tools', 'fetch_prices.js'), 'utf8'), sandbox);

const out = await sandbox.window.fetchB(month);
const nl = typeof out === 'string' ? out.indexOf('\n') : -1;
if (nl < 0 || !out.startsWith('SHA256:')) {
  console.error('fetchB returned no usable result');
  process.exit(1);
}
const shaLine = out.slice(0, nl), payload = out.slice(nl + 1);
const dir = join(ROOT, 'runs', month, 'A');
mkdirSync(dir, { recursive: true });
writeFileSync(join(dir, 'prices.sha256'), shaLine + '\n');
writeFileSync(join(dir, 'prices.json'), payload);
const rows = JSON.parse(payload).rows;
const have = Object.values(rows).filter(r => r !== null).length;
console.log(shaLine);
console.log(`tickers with data: ${have} of ${Object.keys(rows).length}`);
