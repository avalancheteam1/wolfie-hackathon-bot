# Contributing

You need Python 3.12 or newer and, for the wallet helper, Node.js 24. The bot itself uses only the Python standard library.

1. Branch from `main` and keep each pull request to one change.
2. Add a test for any behaviour you change.
3. Run the checks below. CI runs them again and also builds the container.

```sh
npm ci --ignore-scripts
python3 -m unittest discover -s tests -q
uvx ruff@0.17.8 check wolfie tests
uvx mypy@2.5.0 --check-untyped-defs wolfie
node --check scripts/evalanche-wallet.mjs
node --test tests/*.test.mjs
```

The tests use local fakes. They never contact Telegram or an AI provider, and never send test tokens. Keep it that way.

Rules that are easy to break by accident:

- Never log message text, secrets or URLs that contain them.
- Never resend something whose outcome is unknown, such as a timed-out message or wallet transfer.
- Database changes must be additive, so that an existing `wolfie.sqlite` still opens.
- If you change what is stored or sent to another service, update the `/privacy` text in `wolfie/bot.py`.

Report security problems as described in [SECURITY.md](SECURITY.md), not in an issue.

Contributions are licensed under the [BSD 3-Clause License](LICENSE).
