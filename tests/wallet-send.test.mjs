// Runs the real helper against a local fake Fuji RPC with a throwaway key.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, before, beforeEach, test } from 'node:test';

import { generateWallet } from 'evalanche';
import { Transaction } from 'ethers';

const ROOT = new URL('..', import.meta.url).pathname;
const RPC = 'https://api.avax-test.network/ext/bc/C/rpc';
const TO = `0x${'2'.repeat(40)}`;
const hex = (length, digit) => `0x${digit.repeat(length)}`;
const BLOCK = {
  number: '0x10', hash: hex(64, 'b'), parentHash: hex(64, 'a'), timestamp: '0x66000000',
  nonce: hex(16, '0'), difficulty: '0x1', gasLimit: '0xe4e1c0', gasUsed: '0x0',
  miner: hex(40, '0'), extraData: '0x', baseFeePerGas: '0x5d21dba00', transactions: [],
};

let dir;
let server;
let broadcasts;
let overrides;

function answer({ method, params }) {
  if (method in overrides) return overrides[method];
  if (method === 'eth_sendRawTransaction') {
    broadcasts.push(Transaction.from(params[0]));
    return broadcasts.at(-1).hash;
  }
  if (method === 'eth_getTransactionReceipt') {
    return {
      transactionHash: params[0], transactionIndex: '0x0', blockHash: BLOCK.hash, blockNumber: '0x10',
      from: hex(40, '1'), to: TO, cumulativeGasUsed: '0x5208', gasUsed: '0x5208', contractAddress: null,
      logs: [], logsBloom: hex(512, '0'), status: '0x1', effectiveGasPrice: '0x5d21dba00', type: '0x2',
    };
  }
  return {
    eth_chainId: '0xa869', eth_getBalance: '0x8ac7230489e80000', eth_gasPrice: '0x5d21dba00',
    eth_maxPriorityFeePerGas: '0x1', eth_getBlockByNumber: BLOCK, eth_blockNumber: '0x10',
    eth_getTransactionCount: '0x0', eth_estimateGas: '0x5208', eth_call: '0x',
  }[method];
}

before(async () => {
  server = createServer(async (request, response) => {
    let body = '';
    for await (const chunk of request) body += chunk;
    const parsed = JSON.parse(body);
    const batch = [parsed].flat();
    const results = batch.map((call) => ({ jsonrpc: '2.0', id: call.id, result: answer(call) }));
    if (overrides.loseReply && batch.some((call) => call.method === 'eth_sendRawTransaction')) {
      request.socket.destroy();
      return;
    }
    response.setHeader('Content-Type', 'application/json');
    response.end(JSON.stringify(Array.isArray(parsed) ? results : results[0]));
  });
  await new Promise((resolve) => { server.listen(0, '127.0.0.1', resolve); });
  dir = realpathSync(mkdtempSync(join(tmpdir(), 'wolfie-send-')));
  symlinkSync(join(ROOT, 'node_modules'), join(dir, 'node_modules'));
  const helper = readFileSync(join(ROOT, 'scripts/evalanche-wallet.mjs'), 'utf8');
  assert.ok(helper.includes(RPC));
  writeFileSync(join(dir, 'helper.mjs'), helper.replace(RPC, `http://127.0.0.1:${server.address().port}`));
  writeFileSync(join(dir, 'wallet-key.mjs'), readFileSync(join(ROOT, 'scripts/wallet-key.mjs')));
  writeFileSync(join(dir, 'key'), generateWallet().privateKey, { mode: 0o400 });
});

after(() => {
  server?.closeAllConnections();
  server?.close();
  if (dir) rmSync(dir, { recursive: true, force: true });
});

beforeEach(() => {
  broadcasts = [];
  overrides = {};
});

async function send() {
  const child = spawn(process.execPath, [join(dir, 'helper.mjs'), 'send'], {
    env: { PATH: process.env.PATH, WOLFIE_WALLET_KEY_FILE: join(dir, 'key') },
  });
  let output = '';
  child.stdout.on('data', (chunk) => { output += chunk; });
  child.stdin.end(JSON.stringify({
    address: TO, amount_avax: '0.1', window_ends: new Date(Date.now() + 3600000).toISOString(),
  }));
  await new Promise((resolve) => { child.on('close', resolve); });
  return JSON.parse(output);
}

test('a drop is signed for Fuji and broadcast exactly once', async () => {
  const result = await send();
  assert.equal(result.ok, true);
  assert.equal(broadcasts.length, 1);
  assert.equal(result.tx_hash, broadcasts[0].hash);
  assert.equal(broadcasts[0].value, 10n ** 17n);
  assert.equal(broadcasts[0].chainId, 43113n);
  assert.equal(broadcasts[0].to, TO);
});

test('failures before broadcasting are safe to release', async () => {
  overrides = { eth_getBalance: '0x0' };
  assert.equal((await send()).error, 'insufficient_funds');
  overrides = { eth_chainId: '0x1' };
  assert.equal((await send()).error, 'wallet_unavailable');
  assert.equal(broadcasts.length, 0);
});

test('a lost broadcast reply is uncertain and is not sent twice', async () => {
  overrides = { loseReply: true };
  assert.equal((await send()).error, 'transaction_uncertain');
  assert.equal(new Set(broadcasts.map((tx) => tx.hash)).size, 1);
});
