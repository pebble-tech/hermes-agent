import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { pathToFileURL, fileURLToPath } from 'node:url';
import { test } from 'node:test';

// Fork: the build bridge.js hands to makeWASocket. On 2026-12-01 Baileys' list
// answered isLatest: true with a build WhatsApp refused (405); the live build
// must win over it, and Baileys' list is used only when no other source answers.
const STALE_BAILEYS = [2, 3000, 1043857760];
const LIVE_WEB = [2, 3000, 1056658690];
const TRACKER = [2, 3000, 1056554060];

async function versionSentToSocket(dir, extraEnv) {
  const bridge = new URL('./bridge.js', import.meta.url);
  const baileys = import.meta.resolve('@whiskeysockets/baileys');
  const stub = path.join(dir, 'socket.mjs');
  const loader = path.join(dir, 'loader.mjs');
  const preload = path.join(dir, 'fetch.mjs');
  const versionFile = path.join(dir, 'version.json');
  rmSync(versionFile, { force: true });
  writeFileSync(stub, `
    export * from ${JSON.stringify(baileys)};
    import { initAuthCreds } from ${JSON.stringify(baileys)};
    import { EventEmitter } from 'node:events';
    import { writeFileSync } from 'node:fs';
    export async function useMultiFileAuthState() {
      const creds = initAuthCreds();
      creds.me = { id: '15551234567:1@s.whatsapp.net' };
      return { state: { creds }, saveCreds() {} };
    }
    export async function fetchLatestBaileysVersion() { return { version: ${JSON.stringify(STALE_BAILEYS)}, isLatest: true }; }
    export async function fetchLatestWaWebVersion() {
      if (process.env.STUB_WEB_DOWN) return { version: [2, 3000, 1], isLatest: false, error: new Error('sw.js 429') };
      return { version: ${JSON.stringify(LIVE_WEB)}, isLatest: true };
    }
    export function makeWASocket({ auth, version }) {
      writeFileSync(${JSON.stringify(versionFile)}, JSON.stringify(version ?? null));
      const socket = { ev: new EventEmitter(), ws: new EventEmitter(), authState: auth, user: { id: '15551234567:1@s.whatsapp.net' } };
      setImmediate(() => socket.ev.emit('connection.update', { connection: 'open' }));
      return socket;
    }
  `);
  writeFileSync(loader, `
    export async function resolve(specifier, context, next) {
      if (specifier === '@whiskeysockets/baileys' && context.parentURL === ${JSON.stringify(bridge.href)}) {
        return { url: ${JSON.stringify(pathToFileURL(stub).href)}, shortCircuit: true };
      }
      return next(specifier, context);
    }
  `);
  // The wppconnect tracker is the only source bridge_helpers fetches itself; answer it offline.
  writeFileSync(preload, `
    globalThis.fetch = async (url) => {
      if (!String(url).startsWith('https://wppconnect.io/')) throw new Error('unexpected network call: ' + url);
      if (process.env.STUB_TRACKER_DOWN) return new Response('busy', { status: 503 });
      return new Response('<li>${TRACKER.join('.')}-alpha</li>', { status: 200 });
    };
  `);
  const child = spawn(process.execPath, ['--no-warnings', '--import', pathToFileURL(preload).href,
    '--experimental-loader', pathToFileURL(loader).href,
    fileURLToPath(bridge), '--session', path.join(dir, 'session'), '--port', '0'], {
    windowsHide: true,
    env: { PATH: process.env.PATH, SystemRoot: process.env.SystemRoot, TEMP: dir, TMP: dir, HERMES_HOME: dir,
      HERMES_WHATSAPP_BRIDGE_TOKEN: 'version-test-token', ...extraEnv },
  });
  let output = '';
  child.stdout.setEncoding('utf8').on('data', chunk => { output += chunk; });
  child.stderr.setEncoding('utf8').on('data', chunk => { output += chunk; });
  try {
    for (let attempt = 0; attempt < 100 && !existsSync(versionFile); attempt++) {
      assert.equal(child.exitCode, null, output);
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    assert.ok(existsSync(versionFile), output);
    return JSON.parse(readFileSync(versionFile, 'utf8'));
  } finally {
    if (child.exitCode === null) {
      const exited = new Promise(resolve => child.once('exit', resolve));
      child.kill();
      await exited;
    }
  }
}

test('bridge sends the live WhatsApp Web build, not the build on Baileys\' list', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'hermes-bridge-version-'));
  try {
    assert.deepEqual(await versionSentToSocket(dir, {}), LIVE_WEB);
    assert.deepEqual(await versionSentToSocket(dir, { STUB_WEB_DOWN: '1' }), TRACKER);
    assert.deepEqual(await versionSentToSocket(dir, { STUB_WEB_DOWN: '1', STUB_TRACKER_DOWN: '1' }), STALE_BAILEYS);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
