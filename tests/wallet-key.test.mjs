import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import process from 'node:process';
import { after, test } from 'node:test';

import { loadKey, readKeyFile } from '../scripts/wallet-key.mjs';

const dir = mkdtempSync(join(tmpdir(), 'wolfie-key-'));
after(() => rmSync(dir, { recursive: true, force: true }));
// Throwaway keys, generated per run and never funded.
const KEY = `0x${randomBytes(32).toString('hex')}`;
let files = 0;

function keyFile(content = KEY, mode = 0o600) {
  const path = join(dir, `key-${files += 1}`);
  writeFileSync(path, content);
  chmodSync(path, mode);
  return path;
}

const noKeychain = {
  read: () => assert.fail('Keychain read'),
  create: () => assert.fail('Keychain create'),
};

test('accepts an owner-only key file with at most one line ending', () => {
  for (const content of [KEY, `${KEY}\n`, `${KEY}\r\n`]) {
    for (const mode of [0o600, 0o400]) assert.equal(readKeyFile(keyFile(content, mode)), KEY);
  }
});

test('rejects any group or other permission', () => {
  for (const mode of [0o640, 0o604, 0o620, 0o602, 0o610, 0o601, 0o644, 0o666]) {
    assert.equal(readKeyFile(keyFile(KEY, mode)), null, mode.toString(8));
  }
});

test('rejects symlinks, directories, missing and relative paths', () => {
  const target = keyFile();
  const link = join(dir, 'link');
  symlinkSync(target, link);
  mkdirSync(join(dir, 'folder'), { mode: 0o700 });
  for (const path of [link, join(dir, 'folder'), join(dir, 'absent'), 'key-1', '']) {
    assert.equal(readKeyFile(path), null, path);
  }
});

test('rejects a FIFO without blocking', { skip: process.platform === 'win32' }, () => {
  const fifo = join(dir, 'fifo');
  assert.equal(spawnSync('mkfifo', ['-m', '600', fifo]).status, 0);
  assert.equal(readKeyFile(fifo), null);
});

test('rejects malformed and oversized contents', () => {
  for (const content of ['', KEY.slice(2), KEY.slice(0, -1), `${KEY}0`, `${KEY}\n\n`, ` ${KEY}`,
    `0x${'g'.repeat(64)}`, `${KEY}\n${KEY}\n`, 'x'.repeat(4096)]) {
    assert.equal(readKeyFile(keyFile(content)), null);
  }
});

test('a key file signs on any platform without touching the Keychain', () => {
  const path = keyFile();
  for (const platform of ['linux', 'darwin']) {
    for (const action of ['init', 'info', 'send', 'address']) {
      assert.deepEqual(loadKey(action, { keyFile: path, platform, keychain: noKeychain }),
        { privateKey: KEY, isNew: false });
    }
  }
});

test('init never creates or overwrites a key file and never falls back', () => {
  const absent = join(dir, 'never-created');
  const bad = keyFile('not a key');
  for (const path of [absent, bad]) {
    assert.equal(loadKey('init', { keyFile: path, platform: 'darwin', keychain: noKeychain }), null);
  }
  assert.equal(existsSync(absent), false);
  assert.equal(readFileSync(bad, 'utf8'), 'not a key');
});

test('without a key file only macOS uses the Keychain', () => {
  const keychain = { read: () => KEY, create: () => ({ privateKey: KEY, isNew: true }) };
  assert.equal(loadKey('info', { platform: 'linux', keychain: noKeychain }), null);
  assert.equal(loadKey('init', { keyFile: '', platform: 'linux', keychain: noKeychain }), null);
  assert.equal(loadKey('init', { platform: 'darwin', keychain }).isNew, true);
  assert.deepEqual(loadKey('send', { platform: 'darwin', keychain }), { privateKey: KEY, isNew: false });
  assert.equal(loadKey('send', { platform: 'darwin', keychain: { read: () => null } }), null);
});
