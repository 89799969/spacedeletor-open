// Trusted npm's public cacache API reads by digest. No package code is loaded.
import { createRequire } from 'node:module';
import path from 'node:path';
const require = createRequire(import.meta.url);
const MAX_COMPRESSED = 32 * 1024 * 1024;
try {
  let input = '';
  for await (const chunk of process.stdin) {
    input += chunk.toString('utf8');
    if (input.length > 16384) throw Object.assign(new Error(), { code: 'INPUT_LIMIT' });
  }
  const { cache, integrity } = JSON.parse(input);
  if (typeof cache !== 'string' || typeof integrity !== 'string') throw new Error('invalid input');
  // This adapter requires npm bundled with the caller-selected Node binary.
  const modulePath = path.join(path.dirname(process.execPath), 'node_modules', 'npm', 'node_modules', 'cacache');
  const cacache = require(modulePath);
  const stream = cacache.get.stream.byDigest(cache, integrity);
  let count = 0;
  for await (const chunk of stream) {
    count += chunk.length;
    if (count > MAX_COMPRESSED) { stream.destroy(); throw Object.assign(new Error(), { code: 'CONTENT_LIMIT' }); }
    if (!process.stdout.write(chunk)) await new Promise(resolve => process.stdout.once('drain', resolve));
  }
} catch (error) {
  const codes = { ENOENT: 'CACHE_MISS', EINTEGRITY: 'CACHE_CORRUPT',
    MODULE_NOT_FOUND: 'CACHE_READER_UNAVAILABLE', CONTENT_LIMIT: 'CACHE_CONTENT_LIMIT',
    INPUT_LIMIT: 'CACHE_INPUT_LIMIT' };
  process.stderr.write((codes[error?.code] || 'CACHE_READ_UNSUPPORTED') + '\n');
  process.exitCode = 2;
}
