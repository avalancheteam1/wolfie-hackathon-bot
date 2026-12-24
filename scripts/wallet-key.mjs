// Signer key selection. Node built-ins only, so it is testable without npm packages.
// Never log or rethrow anything from here: errors could name the key file.
import { closeSync, constants, fstatSync, openSync, readSync } from 'node:fs';
import { isAbsolute } from 'node:path';
import process from 'node:process';

// "0x", 64 hex characters and at most one LF or CRLF.
const MAX_BYTES = 68;

export function readKeyFile(path) {
  let fd;
  try {
    if (!isAbsolute(path)) return null;
    // Refuse a symlink and never block on a FIFO. All checks below use this
    // descriptor, so the file cannot be swapped between check and read.
    fd = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const stat = fstatSync(fd);
    if (!stat.isFile() || stat.size > MAX_BYTES) return null;
    if (stat.uid !== process.getuid() && stat.uid !== 0) return null;
    // Owner only: no group or other access of any kind.
    if (stat.mode & 0o077) return null;
    const buffer = Buffer.alloc(MAX_BYTES + 1);
    const length = readSync(fd, buffer, 0, buffer.length, 0);
    const key = buffer.toString('latin1', 0, length).replace(/\r?\n$/, '');
    buffer.fill(0);
    return /^0x[0-9a-fA-F]{64}$/.test(key) ? key : null;
  } catch {
    return null;
  } finally {
    if (fd !== undefined) closeSync(fd);
  }
}

// A configured key file is the only signer: an unusable one never falls back to
// the Keychain, and nothing here creates or overwrites it.
export function loadKey(action, { keyFile, platform, keychain }) {
  if (keyFile) {
    const privateKey = readKeyFile(keyFile);
    return privateKey ? { privateKey, isNew: false } : null;
  }
  if (platform !== 'darwin') return null;
  if (action === 'init') return keychain.create();
  const privateKey = keychain.read();
  return privateKey ? { privateKey, isNew: false } : null;
}
