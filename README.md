# Wolfie

An Avalanche/Team1 hackathon companion for Telegram, with dynamic event selection, private coding help, documentation lookup and bounded Fuji test-AVAX distribution.

![Wolfie](assets/avatar/wolfie-pfp-team1.png)

## What it does

- Reads active public hackathons from [Avalanche Builder Hub](https://build.avax.network/events).
- Keeps helping between hackathons, or when the calendar cannot be verified, without any event details.
- Automatically uses the sole active hackathon; asks each participant to choose when several are running. `/events` changes the choice.
- Remembers each participant's choice across their group and linked DMs. Tracks, submission guidance, conversation history and faucet eligibility follow that event.
- Responds to explicit commands, buttons, exact bot mentions and replies to its own messages in approved group topics. Other group messages are ignored. The text of a replied-to Wolfie message (up to 1,500 characters) goes to the model as untrusted context and is not stored.
- Provides coding help through an env-configurable OpenAI-compatible LLM provider (defaults to DeepSeek V4 Flash on Experiential Labs), with a persistent budget (default $50 global, optional per-event cap) and per-user limits.
- Tells a team what is missing before they submit, with `/ready`.
- Offers one 0.1 Fuji AVAX drop per user and destination address per hackathon, from a **5 AVAX pool for each hackathon**, shared by its participants.

Before a message or command reaches the model, documentation lookup or history, Wolfie screens it for private keys, seed phrases and API tokens. A match is not sent or saved, and the reply shows how to use Foundry's encrypted keystore instead. A 64-hex value is accepted only when clearly labelled as a transaction hash, block hash or bytes32 value. The screen is best-effort: a seed phrase with no label is not detected, so never paste secrets.

The public calendar is cached for 60 seconds. Each request checks timezone-aware start/end dates. Expired choices are cleared. A calendar failure keeps saved choices and, unless a valid, unexpired operator-pinned fallback manifest is configured via `WOLFIE_EVENTS_FALLBACK_FILE`, switches to general mode. Selection is self-declared participation, not proof of event registration.

AI answers carry 👍, 👎 and **It failed** buttons. Each participant has one current vote per answer; only the answer ID, event, user ID, vote and time are stored, never message text, and `/forget` deletes them. **It failed** also asks, once, for the exact error (in the topic it points to private help). Operators see totals for their selected event in `/status`. Long answers are split into several messages and code is shown as code.

## Project check

In private help, `/ready https://github.com/owner/repo [0xContract]` saves the project for that participant and hackathon and checks it. `/ready` rechecks it, `/ready 0x…` changes only the contract, and in the group topic `/ready` only points to private help. It checks that the repo is public, that a README has run instructions, that there is a demo link (video, deployed app, a labelled demo link or the repo's website field) and that the contract has code on Fuji (chain 43113). Each line is ok, not found, or could not be checked. The run and demo checks are simple heuristics. Time left is shown only for a published submission deadline with a timezone; otherwise Wolfie says when the hackathon itself ends. Wolfie submits nothing.

It reads only `api.github.com`, `raw.githubusercontent.com`, `github.com` and `api.avax-test.network`, without any Telegram identity. Results are cached for two minutes (**Check again** refreshes after 20 seconds). A README that looks like it holds a secret is flagged and never sent to the AI. **Draft README steps** is an ordinary AI answer, within the same budget and limits, using a README excerpt and the top-level file names.

GitHub allows 60 unauthenticated API requests an hour, shared by everyone using the bot. When limited, Wolfie falls back to the public web and raw file pages; the website field and file list are then unavailable. To raise the limit, optionally set `WOLFIE_GITHUB_TOKEN` to a fine-grained token with read-only access to public repositories and no permissions. It is sent only to `api.github.com`.

## General mode

When no hackathon is running, or the calendar cannot be verified, AI help, `/help`, `/start`, `/ready` (without deadline, track or mentor), `/resources` and `/starter` keep working, and bare `/faucet` shows the public faucet guide. `/tracks`, `/submit`, `/mentor`, `/events` and `/faucet 0xAddress` explain why they are unavailable; no Wolfie drop is reserved or sent. The model is told that no hackathon is confirmed and receives no tracks, prizes, deadlines, mentors or submission rules.

Group membership rules do not change. General AI use counts against the global budget and each participant's daily and per-minute limits, and is recorded under the reserved event ID `general`. An optional per-event cap (`WOLFIE_AI_EVENT_BUDGET_USD`) also applies to `general` over a rolling 30 days. General conversation history is separate from every event's history.

## Setup

The companion uses Python 3.12+ and the standard library. Optional token distribution uses Node.js, Evalanche and a dedicated wallet held in the macOS Keychain or in a key file. Create your own Telegram bot with BotFather and your own Experiential Labs account.

```sh
cp .env.example .env.local
chmod 600 .env.local
# Fill .env.local with your dedicated credentials and actual Telegram IDs.
python3 -m wolfie doctor
python3 -m wolfie refresh --limit 600
python3 -m wolfie configure-bot
python3 -m wolfie run
```

Set `TELEGRAM_EXPECTED_BOT_ID`, `WOLFIE_ALLOWED_CHAT_IDS` and `WOLFIE_OPERATOR_IDS`. The bot's display name must be **Wolfie**. Give it minimal administrator access in the approved forum group for reliable membership checks; moderation permissions are unnecessary. A group administrator runs `/setup@your_bot_username` in the dedicated topic. Participants open private help through its generated deep link.

Group/topic admission is independent of event selection. Existing event packs are optional curated public context, used only when their exact Builder Hub event URL matches the selected active hackathon. The included ETHRome pack is a historical example, not the default current event.

## Concurrency and stopping

Different participants are served in parallel by eight workers; one participant's messages and button presses are handled in arrival order. Faucet sends take turns, one at a time. With 100 updates waiting or running, Wolfie stops polling and Telegram holds the rest.

"typing…" shows while an AI answer is being prepared. When Telegram answers a call with HTTP 429 and asks for 30 seconds or less, Wolfie waits and retries it at most twice. Timeouts and server errors are never retried, because the message may already have been sent.

SIGTERM or Ctrl-C ends the long poll, finishes the accepted updates and then closes the database, waiting at most 90 seconds. If work is still running then, Wolfie logs how many updates are unfinished and exits. The Compose `stop_grace_period` leaves room for this.

Accepted limit: after a hard crash, a `SIGKILL` or an expired stop limit, updates that were received but not started are lost, because Telegram already counts them as delivered. A normal stop does not lose them. Ask again if Wolfie never answered; no update is processed twice.

## Optional Fuji wallet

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

## Commands

| Command | Purpose |
| --- | --- |
| `/help` | Current hackathon and available actions |
| `/events` | Choose or change your hackathon |
| `/tracks` | Selected event's tracks and requirements |
| `/submit` | Selected event's submission instructions |
| `/mentor` | Event-specific human-help information |
| `/faucet` | Fuji setup and test-token instructions |
| `/faucet 0xAddress` | Request a bounded drop during the selected event |
| `/starter` | Fuji workshop-to-hackathon checklist (plus optional `WOLFIE_FUJI_MCP_URL` handoff) |
| `/ready repo [0xContract]` | Check your project before you submit (private help) |
| `/resources topic` | Search Avalanche documentation |
| `/privacy` | Data handling |
| `/forget` | Delete local conversations, feedback votes, saved projects, DM association and event choice |

Faucet and spending records survive `/forget` to preserve limits. Questions and selected public references are sent to the configured inference provider; review that provider's current billing and data policies. This project does not guarantee a perpetual free inference tier.

## Verification and deployment

```sh
python3 -m wolfie doctor
python3 -m wolfie smoke
python3 -m unittest discover -s tests -q
uvx ruff check wolfie tests
uvx mypy --check-untyped-defs wolfie
node --check scripts/evalanche-wallet.mjs
node --test tests/*.test.mjs
```

`wolfie smoke` performs read-only live checks against Builder Hub calendar parsing and (when enabled) the read-only Builder Hub MCP endpoint, without touching Telegram or any wallet credentials. Operators listed in `WOLFIE_OPERATOR_IDS` can run `/status` to inspect global/event budgets, configured LLM metadata (no keys), calendar mode (`live`/`fallback`/`unavailable`), MCP health and faucet wallet summary.

The test suite covers secret screening, routing, event selection, history isolation, calendar failures, expiry, concurrent spending reservations, deduplication and service clients. Tests do not send real Telegram messages or test tokens.

Run exactly one poller per database. The supplied Docker Compose image includes Node.js and the locked wallet packages. The faucet cannot send from the container until you configure the file signer above; the Keychain is not available there. Populate the documentation snapshot before building, and keep the persistent state volume when deploying updates.

This public repository contains a clean source snapshot. Credentials, participant data, runtime databases, deployment receipts and private operations notes are excluded. The mascot includes Team1 branding; no rights to third-party trademarks are granted by publication.
