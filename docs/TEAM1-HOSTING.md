# Hosting Wolfie on Team1 infrastructure

**Proposed handover for Team1 Tech · 28 December 2026 · Based on commit `1dd601d`**

Run Wolfie as one always-on worker in Team1’s Railway workspace. It polls Telegram over outbound HTTPS. It needs no public URL, inbound port, webhook, personal Mac or developer login. Team1 can rehearse the entire setup with a separate test bot before deciding what to do with the old data.

```text
AvalancheTeam1 GitHub → Team1 CI → versioned image
                                         ↓
Telegram ← long polling → one Railway worker → Builder Hub, AI provider
                                         ↓
                              /app/state/wolfie.sqlite
                                         ↓
                              encrypted Team1 backups
```

## 1. Agree on ownership and scope

Wolfie is an **official Team1 application**. It stores participant data, calls an AI service and can optionally send Fuji test tokens. Follow [Team1 Tech Dev & Deployment Guidelines V2](https://docs.google.com/document/d/1zAEml61gOIm38y297gRY9P5D8LF8-LSJkBlPbZSLxmM/edit?tab=t.0).

| Who | Decision or responsibility |
| --- | --- |
| Application Owner | Record the named owner, intended events, approved groups, data retention, provider budget and whether historical continuity is required. |
| Technical Owner | Record the named operator and backup contact. Own deployment, access reviews, monitoring, recovery and emergency shutdown. |
| Team1 Tech | Confirm project approval, hosting and stack exception, review the release and authorize go-live. Deploy through Team1 or grant scoped access to its Railway workspace. |

Use the [existing Team1 repository](https://github.com/avalancheteam1/wolfie-hackathon-bot) and Builder Hub calendar. Check branch protection and production deployment permissions. Invite individual maintainers with least privilege. Team1 must control the registry, billing, Telegram bot, provider accounts, secrets and backups.

Request pre-approval for the existing Python worker, SQLite and npm-locked Node helper. This preserves the tested single-writer implementation and avoids a database conversion during handover. If Tech requires Postgres or multiple workers, pause for a separate design and migration review.

## 2. Choose the production data path

Neither Mac yielded a verified deployment database during the December search. The older Wolfie agent backup contains no hackathon bot database. Keep the mini launcher paused. Confirm with the current bot owner whether another host is polling.

| Situation | Action before production |
| --- | --- |
| History is required | Wait for a verified database. Stop the old poller, take a final consistent SQLite backup and restore it privately as described below. |
| Team1 accepts a new start | Record explicit approval for an empty volume. Reconfigure topics. Prior choices, projects, votes, conversations, AI spending and faucet limits will be absent. Reconcile provider spend and keep the signer disabled. |
| No decision yet | Use staging only, with synthetic data. Never let a production startup silently create a replacement database. |

## 3. Build the release once

Use a clean checkout of the approved commit in Team1 CI. Require the repository’s Python, Node and container checks to pass. Use Python 3.12+ for the refresh. Set `IMAGE` to a Team1 registry image tagged with the commit SHA.

```sh
set -eu
: "${IMAGE:?Set the Team1 image reference}"
python3 -m wolfie refresh --limit 600
test -s knowledge/snapshot.json
docker build -t "$IMAGE" .
docker run --rm "$IMAGE" python -m wolfie doctor
```

Inspect the refresh report and require `knowledge_pages > 0`. Credentials should be absent at build time. The snapshot is Git-ignored and the Dockerfile only copies it. **A direct build from Git skips the refresh.** Publish through the approved registry pipeline, record the digest and promote the same digest from staging to production. Keep the previous digest for rollback.

## 4. Configure a staging worker

Create an isolated Railway service from the image. Keep the initial start command set to `python -m wolfie doctor` with automatic retries off until checks pass. Use a separate test bot named **Wolfie**, a private test forum, test operator IDs, a capped provider account and a separate volume. Never load production data into this environment.

| Setting | Value |
| --- | --- |
| Runtime | One replica, always on, no public networking or HTTP health check. Disable automatic production deployments. |
| Persistent volume | Mount at `/app/state`. Set `WOLFIE_STATE_DIR=/app/state`. |
| Shutdown | Set `RAILWAY_DEPLOYMENT_DRAINING_SECONDS=100` to allow accepted work to finish. Plan a short outage during replacement. |
| Telegram | Store `TELEGRAM_BOT_TOKEN` as a secret. Set `TELEGRAM_EXPECTED_BOT_ID` to the matching numeric bot ID. |
| Access | Set `WOLFIE_ALLOWED_CHAT_IDS` to comma-separated negative group IDs and `WOLFIE_OPERATOR_IDS` to numeric operator IDs. Give the bot minimal administrator access in each approved forum. |
| AI | Set `WOLFIE_LLM_API_KEY` as a secret. Confirm endpoint, model, API mode and pricing against [the configuration template](../.env.example). Set approved USD limits in `WOLFIE_AI_BUDGET_USD` and `WOLFIE_AI_EVENT_BUDGET_USD`. |
| Optional integrations | Leave the GitHub token unset unless needed for rate limits. Leave `WOLFIE_WALLET_KEY_FILE` unset and supply no signing key. |

The Dockerfile runs as UID 10001. A mounted volume can hide the image’s directory ownership. Have Tech provision write access for that UID on the dedicated volume before running the bot. Keep the worker unprivileged. See [Railway volumes](https://docs.railway.com/volumes/reference) and [shutdown variables](https://docs.railway.com/variables/reference). Railway does not inherit the local Compose settings.

Run these checks as the worker user with the actual runtime mount and variables. Use a temporary runtime command for each check while polling is stopped.

```sh
python -c 'import tempfile; f=tempfile.NamedTemporaryFile(dir="/app/state"); f.close()'
python -m wolfie doctor
python -m wolfie smoke
```

Check the output. Require the LLM key, Telegram token and expected ID flags, correct group and operator counts, approved budget, a populated snapshot and successful Builder Hub checks. A zero exit from doctor alone proves little. Confirm no webhook or competing poller exists.

## 5. Rehearse, then cut over

1. In staging, run `python -m wolfie configure-bot` once to publish the test bot’s commands. Set the normal command to `python -m wolfie run` and enable bounded failure retries. Look for `"status": "polling"`.
2. Have a forum administrator run `/setup@your_bot_username` in the intended topic. Follow the private link, ask a question and check operator `/status`. Confirm an unapproved group cannot enroll and a non-operator cannot access operator functions.
3. Restart the worker and confirm topic setup persists. Rehearse backup and recovery on an isolated volume. Verify a second Team1 operator can stop and recover the service without the developer.
4. Before submitting for review, run the required Team1 review skill from [common](https://github.com/avalancheteam1/common/). Record CI, staging, privacy, security, content and final approval evidence. Keep faucet signing outside this launch until separately reviewed and approved.
5. After approval, repeat the runtime checks with production settings. Confirm Team1 controls the bot. If transfer is needed, obtain explicit authorization for the permanent BotFather transfer. Stop the old worker, take the final backup if applicable, and rotate the bot token under Team1 control. Confirm the selected data path before starting.
6. Apply the approved bot commands, start one worker and repeat the topic, private help and operator checks. Record the image digest, named operators, backup location and verification time without secrets. Keep all old launchers disabled.

## 6. Operate and recover

- **Monitor** polling failures, restart loops, Telegram conflicts, storage, backup age and AI spend. Route alerts to the Technical Owner and backup contact. Check operator status before each event. Avoid logging messages, user IDs or secrets.
- **Back up** daily, before upgrades and more frequently during active events according to the agreed loss window. Use SQLite’s online backup API against the existing database, opened read-only. Check that the source exists first. Encrypt the copy in separate Team1 storage, restrict access and expire backups under the agreed retention policy. Conversation deletion cannot reach old copies.
- **Restore** with polling stopped. Preserve the current volume, validate the backup with `PRAGMA integrity_check` returning `ok`, and place it as `/app/state/wolfie.sqlite` on a clean writable volume. Never mix in WAL or SHM files from another copy. Verify expected event records and reconcile spending and payouts before enabling service.
- **Roll back** if polling, authorization or persistence fails. Stop the worker, preserve state and redeploy the previous approved digest with the current compatible volume. Restore older data only after reviewing lost activity. If no good release exists, stay stopped.
- **Emergency stop** by disabling automatic redeployment and stopping the service. Revoke the Telegram token if control is uncertain. Keep backups private and rotate affected credentials through Team1.

See [Operations](OPERATIONS.md) for credential rotation, SQLite backup mechanics and the optional Linux signer. Its Compose commands target a Docker host. On Railway, use the mounted runtime volume and Team1’s approved backup process.
