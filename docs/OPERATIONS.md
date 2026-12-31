# Running Wolfie

For whoever operates the live bot. Start with [Setup](../README.md#setup) if it has never run.

## What an operator holds

| Item | Where it lives | If it is lost or leaked |
| --- | --- | --- |
| Telegram bot token | `.env.local` | [Replace it](#changing-a-secret) |
| AI provider key | `.env.local` | [Replace it](#changing-a-secret) |
| Faucet wallet key | macOS Keychain, or a key file on Linux | [Move to a new wallet](#changing-a-secret) |
| Optional GitHub token | `.env.local` | [Replace it](#changing-a-secret) |
| Database `wolfie.sqlite` | `state/`, or the `wolfie-state` Docker volume | [Restore a backup](#back-up-and-restore) |

The database holds Telegram user IDs, up to seven days of conversations, event choices, saved projects, votes, AI spending and faucet records. Treat it and its backups as private, limit who can read them, and delete backups you no longer need: `/forget` cannot reach inside a backup.

## Deploy or update with Docker

```sh
git pull --ff-only
python3 -m wolfie refresh --limit 600   # documentation snapshot, copied into the image
docker compose build
docker compose run --rm wolfie python -m wolfie doctor
docker compose up -d
docker compose logs --tail 20 wolfie    # expect "status": "polling"
```

If the faucet is enabled, use `docker compose -f compose.yaml -f compose.wallet.yaml` in every command, as described [below](#file-signer-linux-and-docker). After an update that adds commands, run `python -m wolfie configure-bot` once the same way.

To go back, check out the previous commit, build and start again. Database changes only add tables or columns, so an older version still opens the file.

Run exactly one poller per database. The supplied Docker Compose image includes Node.js and the locked wallet packages. The faucet cannot send from the container until you configure the [file signer](#file-signer-linux-and-docker); the Keychain is not available there. Populate the documentation snapshot before building, and keep the persistent state volume when deploying updates.

## Health

`wolfie smoke` performs read-only live checks against Builder Hub calendar parsing and (when enabled) the read-only Builder Hub MCP endpoint, without touching Telegram or any wallet credentials. Operators listed in `WOLFIE_OPERATOR_IDS` can run `/status` to inspect global/event budgets, configured LLM metadata (no keys), calendar mode (`live`/`fallback`/`unavailable`), MCP health and faucet wallet summary.

## Concurrency and stopping

Different participants are served in parallel by eight workers; one participant's messages and button presses are handled in arrival order. Faucet sends take turns, one at a time. With 100 updates waiting or running, Wolfie stops polling and Telegram holds the rest.

"typing…" shows while an AI answer is being prepared. When Telegram answers a call with HTTP 429 and asks for 30 seconds or less, Wolfie waits and retries it at most twice. Timeouts and server errors are never retried, because the message may already have been sent.

SIGTERM or Ctrl-C ends the long poll, finishes the accepted updates and then closes the database, waiting at most 90 seconds. If work is still running then, Wolfie logs how many updates are unfinished and exits. The Compose `stop_grace_period` leaves room for this.

Before advancing the Telegram offset, Wolfie commits each screened request to SQLite. On `inbox_error`, check database permissions, space and locks. Wolfie polls again from the unsaved update with exponential backoff (2–30 seconds). A persistent inability to save blocks acknowledgment, so repair it promptly while Telegram still holds the updates.

On startup Wolfie queues unclaimed requests in order before polling. A failed claim retries after 0.25 and 1 second (`claim_retry`). On the third failure, `claim_held` parks that sender’s queue in SQLite. Other participants continue. Wolfie retries automatically after 30 seconds, doubling the interval up to five minutes. A successful save or claim can trigger one early attempt. On `claim_recovered`, Wolfie resumes that sender’s requests in order. Check persistent failures and repair storage before the seven-day cleanup deadline. `inbox_expired` reports how many pending requests expired. Only the update ID and timestamp remain after expiry.

If parsing fails, `prepare_error` logs only the update ID and error type. Wolfie records the ID without the malformed content and continues to the next request.

A successful claim deletes the pending copy in the same transaction. An interruption after this point can leave a request unanswered. Never automatically repeat a send with an unknown outcome. Check the wallet before taking action on an uncertain drop.

The inbox and setup ordering tables are additive. Before rolling back, stop intake and drain the worker. Check `SELECT COUNT(*) FROM inbox WHERE payload IS NOT NULL;` on the stopped database. Older builds can open it but ignore waiting requests. Resolve any backlog with the newer build first.

## Back up and restore

Copying `wolfie.sqlite` while the bot runs can miss recent writes. This makes a consistent copy, whether the bot is running or stopped:

```sh
(umask 077; docker compose run --rm -T --no-deps wolfie python - > wolfie-backup.sqlite <<'PY'
import sqlite3, sys
source = sqlite3.connect('/app/state/wolfie.sqlite')
copy = sqlite3.connect('/tmp/backup.sqlite')
source.backup(copy)
copy.close()
sys.stdout.buffer.write(open('/tmp/backup.sqlite', 'rb').read())
PY
)
```

To restore, stop the bot first. The `-wal` and `-shm` files belong to the old database, so they go too.

```sh
docker compose stop wolfie
docker compose run --rm -T --no-deps wolfie sh -c \
  'umask 077; cd /app/state && rm -f wolfie.sqlite wolfie.sqlite-wal wolfie.sqlite-shm && cat > wolfie.sqlite' \
  < wolfie-backup.sqlite
docker compose up -d
```

An old backup forgets newer faucet drops and AI spending, so people could claim twice. During a hackathon, prefer the newest one.

## Faucet wallet

On macOS, with Node.js installed:

```sh
npm ci --ignore-scripts
python3 -m wolfie wallet-init
python3 -m wolfie wallet-status
python3 -m wolfie faucet-window
```

`wallet-init` creates a dedicated credential under Keychain service `WolfieHackathonBot`, account `fuji-c-chain`. It does not fund the wallet. Use the displayed address to obtain **Fuji test tokens** from the [Core faucet](https://core.app/tools/testnet-faucet/). Never deposit mainnet assets. Private keys are not written to this repository or Python logs.

The wallet is restricted to Fuji C-Chain (43113) and checks the event expiry before sending. SQLite reserves each drop before signing. Confirmed, reserved and uncertain transfers count toward that event's 5 AVAX pool; uncertain outcomes are never retried automatically. A new event starts a new pool, so total spending across events is limited only by what you put in the wallet: fund it with what you are prepared to give away. The successful reply links to the transaction on the Fuji explorer.

Event JSON names the pool `event_cap_avax`. The old name `global_cap_avax` is still accepted and now means the same per-event pool. Existing databases need no migration. Preserve `state/wolfie.sqlite` across restarts and host changes. Transaction fees also consume the wallet's test-AVAX balance.

### File signer (Linux and Docker)

Set `WOLFIE_WALLET_KEY_FILE` to the absolute path of a file holding one `0x`-prefixed 32-byte hex key. It then replaces the Keychain on every platform. Unset, nothing changes: macOS uses the Keychain and other platforms have no signer.

The file must be a regular file (not a symlink), owned by the user running Wolfie or by root, with **no group or other permissions** (`0600` or `0400`). If any check fails the faucet is unavailable; there is no fallback to the Keychain. Wolfie never creates or changes this file, and `wallet-init` only reports its address.

For Docker Compose on a Linux host, keep the key outside the repository. The container runs as uid 10001 and Compose bind-mounts a file secret with the host file's owner and mode ([it ignores `uid`, `gid` and `mode` for file secrets](https://docs.docker.com/reference/compose-file/services/#secrets)), so give the host file to that uid:

```sh
sudo install -d -m 0755 /etc/wolfie
(umask 077; printf '0x%s\n' "$(openssl rand -hex 32)" > wallet.key)  # Fuji-only, new key
sudo install -o 10001 -g 10001 -m 0400 wallet.key /etc/wolfie/wallet.key
rm wallet.key

export WOLFIE_WALLET_KEY_HOST_FILE=/etc/wolfie/wallet.key
docker compose -f compose.yaml -f compose.wallet.yaml build
docker compose -f compose.yaml -f compose.wallet.yaml run --rm wolfie python -m wolfie wallet-init
docker compose -f compose.yaml -f compose.wallet.yaml up -d
```

Fund the reported address with Fuji test tokens only. Keep using both `-f` files for later commands; plain `docker compose up` runs without a signer. With rootless Docker or user-namespace remapping, the host owner must be whichever host uid maps to container uid 10001. Anyone with root or Docker access on the host can read the key.

## Changing a secret

- **Telegram token:** revoke it in [@BotFather](https://t.me/BotFather), put the new one in `.env.local` and restart. The bot ID does not change, so `TELEGRAM_EXPECTED_BOT_ID` stays the same.
- **AI provider or GitHub key:** create the new key, update `.env.local`, restart, then revoke the old one.
- **Wallet:** create a new key, restart with it, check the address with `wallet-status` and fund that address. Send any test AVAX left in the old wallet to the new one. Faucet limits live in the database, so they carry over.

With Docker, `docker compose up -d` recreates the container when `.env.local` changes. A plain `restart` keeps the old values.

## Moving to a new host or owner

Two copies running at once would compete for Telegram updates, and with separate databases they could pay the same person twice. Stop the old one before starting the new one.

1. **Prepare the new host.** Clone the repository, create a new `.env.local` and build. Use the new owner's AI provider account and a **new** faucet wallet. Do not send keys through chat or email.
2. **Transfer the bot.** In [@BotFather](https://t.me/BotFather), send `/mybots`, select the bot and choose **Transfer ownership**. The new owner must have opened the bot at least once, and [the transfer is permanent](https://core.telegram.org/bots/features). The username, group membership and bot ID stay the same.
3. **Update the operators.** Put the new operators' Telegram IDs in `WOLFIE_OPERATOR_IDS`.
4. **Switch over.** Stop the old bot and wait for it to exit, make a [backup](#back-up-and-restore) of the stopped database, move it over a private channel and restore it on the new host.
5. **Replace the bot token**, put it only on the new host and start there. This also locks out the old host.
6. **Check it.** Run `doctor` and `smoke`, ask Wolfie a question in private help, run `/status` as an operator, and request one faucet drop during an event.
7. **Clean up.** Revoke the old AI key, empty the old wallet, and delete the old `.env.local`, database and backups.
