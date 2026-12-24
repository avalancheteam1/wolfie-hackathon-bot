import { spawnSync } from 'node:child_process';
import process from 'node:process';

import { Evalanche, generateWallet } from 'evalanche';
import { formatEther, getAddress, parseEther, Wallet } from 'ethers';

import { loadKey } from './wallet-key.mjs';

const KEYCHAIN_SERVICE = 'WolfieHackathonBot';
const KEYCHAIN_ACCOUNT = 'fuji-c-chain';
const FUJI_CHAIN_ID = 43113;
const FUJI_RPC = 'https://api.avax-test.network/ext/bc/C/rpc';
const MAX_DROP_WEI = parseEther('0.1');

// Until this is set nothing was signed, so a failure is safe to release and retry.
let sending = false;

function fail(code) {
  process.stdout.write(JSON.stringify({ ok: false, error: code }));
  process.exit(1);
}

function readKey() {
  const result = spawnSync('/usr/bin/security', [
    'find-generic-password', '-s', KEYCHAIN_SERVICE, '-a', KEYCHAIN_ACCOUNT, '-w',
  ], { encoding: 'utf8' });
  return result.status === 0 ? result.stdout.trim() : null;
}

function createKey() {
  const existing = readKey();
  if (existing) return { privateKey: existing, isNew: false };
  const generated = generateWallet();
  const stored = spawnSync('/usr/bin/security', [
    'add-generic-password', '-U', '-s', KEYCHAIN_SERVICE, '-a', KEYCHAIN_ACCOUNT,
    '-w', generated.privateKey,
  ], { encoding: 'utf8' });
  if (stored.status !== 0) fail('wallet_unavailable');
  return { privateKey: generated.privateKey, isNew: true };
}

async function agentFor(privateKey) {
  // Evalanche's bundled Fuji endpoint has resolved to a retired
  // Routescan route. Keep the SDK signer/policy path and override only the RPC.
  const agent = new Evalanche({ privateKey, network: 'fuji', rpcOverride: FUJI_RPC });
  const network = await agent.provider.getNetwork();
  if (Number(network.chainId) !== FUJI_CHAIN_ID) fail('wrong_network');
  agent.setPolicy({
    allowlistedChains: [FUJI_CHAIN_ID],
    maxPerTransaction: MAX_DROP_WEI.toString(),
    maxPerHour: parseEther('1').toString(),
    maxPerDay: parseEther('5').toString(),
    simulateBeforeSend: true,
  });
  return agent;
}

async function readInput() {
  let raw = '';
  for await (const chunk of process.stdin) {
    raw += chunk;
    if (Buffer.byteLength(raw) > 4096) fail('invalid_request');
  }
  try {
    return raw ? JSON.parse(raw) : {};
  } catch {
    fail('invalid_request');
  }
}

async function main() {
  const keyFile = process.env.WOLFIE_WALLET_KEY_FILE;
  if (!keyFile && process.platform !== 'darwin') fail('wallet_unavailable');
  const action = process.argv[2];
  if (!['init', 'info', 'send', 'address'].includes(action)) fail('invalid_request');
  const input = action === 'send' ? await readInput() : {};
  const deadline = typeof input.window_ends === 'string' ? Date.parse(input.window_ends) : NaN;
  if (action === 'send' && (!Number.isFinite(deadline) || Date.now() >= deadline)) fail('window_closed');
  const key = loadKey(action, {
    keyFile,
    platform: process.platform,
    keychain: { read: readKey, create: createKey },
  });
  if (!key) fail('wallet_unavailable');
  let signerAddress;
  try {
    signerAddress = new Wallet(key.privateKey).address;
  } catch {
    fail('wallet_unavailable');
  }
  // Offline: the address alone. With a key file, init reports only this.
  if (action === 'address' || (action === 'init' && keyFile)) {
    process.stdout.write(JSON.stringify({
      ok: true,
      address: signerAddress,
      chain_id: FUJI_CHAIN_ID,
      is_new: action === 'init' ? false : undefined,
    }));
    return;
  }
  const agent = await agentFor(key.privateKey);
  const balance = await agent.provider.getBalance(agent.address);

  if (action === 'init' || action === 'info') {
    process.stdout.write(JSON.stringify({
      ok: true,
      address: agent.address,
      chain_id: FUJI_CHAIN_ID,
      balance_wei: balance.toString(),
      balance_avax: formatEther(balance),
      is_new: action === 'init' ? key.isNew : undefined,
    }));
    return;
  }

  let address;
  let amount;
  try {
    address = getAddress(input.address);
    amount = parseEther(String(input.amount_avax));
  } catch {
    fail('invalid_address');
  }
  if (amount <= 0n || amount > MAX_DROP_WEI) fail('invalid_amount');
  const fee = await agent.provider.getFeeData();
  const feePerGas = fee.maxFeePerGas ?? fee.gasPrice ?? 0n;
  if (balance < amount + 21000n * feePerGas) fail('insufficient_funds');

  // agent.send() hands its decimal AVAX value to a policy check that expects wei
  // and always throws. Authorize (and simulate) in wei here, then send.
  await agent.authorizeTransaction({ to: address, valueWei: amount.toString() });
  agent.setPolicy(null);
  if (Date.now() >= deadline) fail('window_closed');
  sending = true;
  const result = await agent.send({ to: address, value: formatEther(amount) });
  process.stdout.write(JSON.stringify({
    ok: true,
    tx_hash: result.hash,
    block_number: result.receipt.blockNumber,
    chain_id: FUJI_CHAIN_ID,
  }));
}

main().catch(() => fail(sending ? 'transaction_uncertain' : 'wallet_unavailable'));
