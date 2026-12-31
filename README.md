# Wolfie

An Avalanche/Team1 hackathon companion for Telegram, with dynamic event selection, private coding help, documentation lookup and bounded Fuji test-AVAX distribution.

![Wolfie](assets/avatar/wolfie-pfp-team1.png)

## What it does

- Reads active public hackathons from [Avalanche Builder Hub](https://build.avax.network/events).
- Keeps helping between hackathons, or when the calendar cannot be verified, without any event details.
- Automatically uses the sole active hackathon; asks each participant to choose when several are running. `/events` changes the choice.
- Remembers each participant's choice across their group and linked DMs. Tracks, submission guidance, conversation history and faucet eligibility follow that event.
- Responds to explicit commands, buttons, exact bot mentions and replies to its own messages in approved group topics. Other group messages are ignored. The text of a replied-to Wolfie message (up to 1,500 characters) goes to the model as untrusted context and is not saved in conversation history.
- Provides coding help through an env-configurable OpenAI-compatible LLM provider (defaults to DeepSeek V4 Flash on Experiential Labs), with a persistent budget (default $50 global, optional per-event cap) and per-user limits.
- Tells a team what is missing before they submit, with `/ready`.
- Offers one 0.1 Fuji AVAX drop per user and destination address per hackathon, from a **5 AVAX pool for each hackathon**, shared by its participants.

Wolfie saves requests in a local SQLite inbox before acknowledging them to Telegram. Pending entries contain routing IDs, screened message text, up to 1,500 characters of quoted Wolfie context, button data or attachment indicators as needed. Captions, files and unrelated group chatter are excluded. Detected secrets are omitted; a flagged request keeps only routing information and a warning flag. Processing removes the pending copy atomically with the update claim. Unclaimed entries replay on restart and expire at the first cleanup after seven days. `/forget` clears the sender’s earlier pending content. Update IDs remain for duplicate protection. Backups may retain older copies.

If a crash interrupts a claimed request, Wolfie does not retry it because a reply or transfer may already have gone through. See [recovery and rollback](docs/OPERATIONS.md#concurrency-and-stopping). When administrators run `/setup` concurrently, the latest authorized message in that chat determines the topic.

**Never paste secrets or rely on Wolfie to catch them.** Wolfie checks messages and commands before sending them to the model, looking up documentation or saving history. If it finds a likely secret, it stops and explains how to use Foundry's encrypted keystore.

- It looks for common API tokens and 64-digit hex keys, even with one space or line break in the key. It allows clearly labelled transaction hashes, block hashes and bytes32 values, even if they wrap onto a second line. Two unlabelled 32-digit hex strings on separate lines look like one split key and trigger a warning. A private key labelled as a hash can pass because the two look identical.
- It checks for English BIP-39 phrases of 12, 15, 18, 21 or 24 words, even without a label or with one word per line. It looks for 12 consecutive words and allows one unfamiliar word to catch typos. It also checks labelled phrases and consecutively numbered words, even without a label. Other languages, extra mistakes and unusual formatting can slip through. Ordinary lists of common words can trigger warnings.

The [English word list](wolfie/bip39-english.txt) comes from [python-mnemonic](https://github.com/trezor/python-mnemonic/tree/master/src/mnemonic/wordlist) under the [MIT licence](wolfie/bip39-LICENSE) and matches the [official BIP-39 list](https://github.com/bitcoin/bips/blob/master/bip-0039/english.txt).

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

You need Python 3.12 or newer and nothing else to install. Optional token distribution also needs Node.js 24, Evalanche and a dedicated wallet held in the macOS Keychain or in a key file. Create your own Telegram bot with BotFather and your own Experiential Labs account.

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

## Running it

[docs/OPERATIONS.md](docs/OPERATIONS.md) covers deploying, updating, stopping, backups, the faucet wallet, changing secrets and moving the bot to a new host or owner.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for the checks and ground rules, and [SECURITY.md](SECURITY.md) to report a vulnerability.

## License

The code is available under the [BSD 3-Clause License](LICENSE). The Wolfie mascot includes Team1 branding; the license does not grant rights to Team1 or Avalanche names, logos or trademarks.

This repository holds source code only. Credentials, participant data, databases and private operations notes are kept out of it.
