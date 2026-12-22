/**
 * No inbound message leaves the bridge without the adapter having it or a count of it: the queue on its
 * own, then the real bridge.js over HTTP with only the Baileys socket stubbed.
 */
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { test } from 'node:test';

import { INBOUND_QUEUE_MAX, createInboundQueue } from './inbound_queue.js';

const split = batch => ({
  ids: batch.filter(e => !e.event).map(e => e.messageId),
  receipt: batch.find(e => e.event === 'poll_receipt'),
});
const fill = (queue, from, to) => { for (let i = from; i < to; i += 1) queue.push({ messageId: `m${i}` }); };

test('a response the adapter never got is served again, count included, until it is acknowledged', () => {
  const queue = createInboundQueue({ max: 3 });
  fill(queue, 0, 5);
  const lost = split(queue.poll(0));
  assert.deepEqual(lost.ids, ['m2', 'm3', 'm4']);
  assert.equal(lost.receipt.dropped, 2);

  const again = split(queue.poll(0));
  assert.deepEqual(again.ids, lost.ids);
  assert.equal(again.receipt.dropped, 2);

  const next = split(queue.poll(again.receipt.id));
  assert.deepEqual(next.ids, []);
  assert.equal(next.receipt.dropped, 0);
});

test('an event evicted after it was served counts as dropped only when that response was lost', () => {
  for (const received of [true, false]) {
    const queue = createInboundQueue({ max: 3 });
    fill(queue, 0, 3);
    const first = split(queue.poll(0));
    fill(queue, 3, 5); // evicts m0 and m1, both served
    const second = split(queue.poll(received ? first.receipt.id : 0));
    assert.deepEqual(second.ids, received ? ['m3', 'm4'] : ['m2', 'm3', 'm4']);
    assert.equal(second.receipt.dropped, received ? 0 : 2);
  }
});

const freePort = () => new Promise((resolve, reject) => {
  const server = createServer().once('error', reject).listen(0, '127.0.0.1', () => {
    const { port } = server.address();
    server.close(() => resolve(port));
  });
});

/** The real bridge.js; `emit(event, payload)` makes its Baileys socket emit. */
async function withBridge(run) {
  const dir = mkdtempSync(path.join(tmpdir(), 'hermes-bridge-queue-'));
  const bridge = new URL('./bridge.js', import.meta.url);
  const baileys = import.meta.resolve('@whiskeysockets/baileys');
  const stub = path.join(dir, 'socket.mjs');
  const loader = path.join(dir, 'loader.mjs');
  const headers = { authorization: 'Bearer queue-test-token' };
  let child;
  try {
    writeFileSync(stub, `
      export * from ${JSON.stringify(baileys)};
      import { initAuthCreds } from ${JSON.stringify(baileys)};
      import { EventEmitter } from 'node:events';
      export async function useMultiFileAuthState() {
        const creds = initAuthCreds();
        creds.me = { id: '15550009999:1@s.whatsapp.net' };
        return { state: { creds }, saveCreds() {} };
      }
      export async function fetchLatestBaileysVersion() { return { version: [2, 3000, 1] }; }
      export async function fetchLatestWaWebVersion() { return { version: [2, 3000, 1] }; }
      export function makeWASocket({ auth }) {
        const ev = new EventEmitter();
        const buffered = [];
        ev.flush = () => { for (const [name, payload] of buffered.splice(0)) ev.emit(name, payload); };
        let closed = false;
        process.on('message', ({ name, payload, buffer }) => {
          if (closed) return;
          if (buffer) buffered.push([name, payload]);
          else ev.emit(name, payload);
          process.send('emitted');
        });
        setImmediate(() => ev.emit('connection.update', { connection: 'open' }));
        return {
          ev, ws: new EventEmitter(), authState: auth, user: { id: '15550009999:1@s.whatsapp.net' },
          async sendMessage() { return { key: { id: 'POLL-1', remoteJid: 'g1@g.us', fromMe: true } }; },
          async sendPresenceUpdate() {},
          async end() { closed = true; ev.emit('connection.update', { connection: 'close' }); process.send('ended'); },
        };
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
    const port = await freePort();
    child = spawn(process.execPath, ['--no-warnings', '--experimental-loader', pathToFileURL(loader).href,
      fileURLToPath(bridge), '--session', path.join(dir, 'session'), '--port', String(port), '--mode', 'bot'], {
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'pipe', 'ipc'],
      env: { PATH: process.env.PATH, SystemRoot: process.env.SystemRoot, TEMP: dir, TMP: dir, HERMES_HOME: dir,
        HERMES_WHATSAPP_BRIDGE_TOKEN: 'queue-test-token', WHATSAPP_MODE: 'bot', WHATSAPP_GROUP_POLICY: 'open' },
    });
    let output = '';
    const told = [];
    child.on('message', message => told.push(message));
    child.stdout.setEncoding('utf8').on('data', chunk => { output += chunk; });
    child.stderr.setEncoding('utf8').on('data', chunk => { output += chunk; });
    const base = `http://127.0.0.1:${port}`;
    const until = async (check) => {
      for (let attempt = 0; attempt < 200; attempt += 1) {
        assert.equal(child.exitCode, null, output);
        const value = await check();
        if (value) return value;
        await new Promise(resolve => setTimeout(resolve, 50));
      }
      return assert.fail(`timed out\n${output}`);
    };
    const health = () => fetch(`${base}/health`, { headers }).then(r => r.json()).catch(() => null);
    await until(async () => (await health())?.status === 'connected');
    await run({
      told,
      health,
      until,
      emit: async (name, payload, options = {}) => {
        const before = told.length;
        child.send({ name, payload, ...options });
        await until(() => told.length > before);
      },
      poll: async (ack, query = '') => split(await (await fetch(`${base}/messages?ack=${ack}${query}`, { headers })).json()),
      post: (route, body) => fetch(base + route, {
        method: 'POST', headers: { ...headers, 'content-type': 'application/json' }, body: JSON.stringify(body),
      }),
    });
  } finally {
    if (child && child.exitCode === null) {
      const exited = new Promise(resolve => child.once('exit', resolve));
      child.kill();
      await exited;
    }
    assert.equal(path.dirname(dir), tmpdir());
    rmSync(dir, { recursive: true, force: true });
  }
}

const text = (id, extra = {}) => ({
  key: { id, remoteJid: 'g1@g.us', participant: 'member@lid', fromMe: false },
  messageTimestamp: 1760000000,
  message: { conversation: `text ${id}` },
  ...extra,
});
const upsert = messages => ['messages.upsert', { type: 'notify', messages }];

test('bridge.js counts every message its bound evicts, from both places that queue one', async () => {
  await withBridge(async ({ emit, health, poll, post, until }) => {
    assert.equal((await post('/send-poll', { chatId: 'g1@g.us', question: 'q', options: ['a', 'b'] })).status, 200);
    const messages = Array.from({ length: INBOUND_QUEUE_MAX + 2 }, (_, i) => text(`M${i}`));
    await emit(...upsert(messages));
    await until(async () => (await health()).queueLength === INBOUND_QUEUE_MAX);
    // A vote on our own poll goes through the other push site and evicts one more.
    await emit('messages.update', [{
      key: { id: 'POLL-1', remoteJid: 'g1@g.us', participant: 'member@lid' },
      update: { pollUpdates: [{ vote: { selectedOptions: ['a'] } }] },
    }]);
    const { ids, receipt } = await poll(0);
    assert.equal(ids.length, INBOUND_QUEUE_MAX);
    assert.equal(receipt.dropped, 3);
    assert.equal(ids[0], 'M3');
    assert.match(ids.at(-1), /^POLL-1:update:/);
    assert.equal((await poll(receipt.id)).receipt.dropped, 0);
  });
});

test('bridge.js counts a message it cannot read and still queues its neighbours', async () => {
  await withBridge(async ({ emit, poll }) => {
    await emit(...upsert([text('A'), { message: { conversation: 'no key' } }, text('B')]));
    const { ids, receipt } = await poll(0);
    assert.deepEqual(ids, ['A', 'B']);
    assert.equal(receipt.unread, 1);
  });
});

test('the final poll leaves WhatsApp first and brings what Baileys had already acknowledged', async () => {
  await withBridge(async ({ emit, health, poll, told }) => {
    await emit(...upsert([text('A')]));
    await emit(...upsert([text('B')]), { buffer: true });
    const { ids } = await poll(0, '&final=1');
    assert.deepEqual(ids, ['A', 'B']);
    assert.ok(told.includes('ended'));
    assert.equal((await health()).status, 'disconnected');
  });
});
