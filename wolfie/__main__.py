"""Operator CLI; never logs message bodies or secret-bearing service URLs."""

import argparse
import fcntl
import json
import os
import re
import signal
import sqlite3
import sys
import time
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .bot import FAUCET, Bot, validate_https_url
from .clients import ModelClient, ServiceError
from .core import CAP_MICRO, Catalog, Store
from .event_calendar import EVENTS_URL, BuilderHubCalendar, CalendarUnavailable
from .knowledge import Knowledge, refresh
from .mcp import BuilderHubMCP
from .wallet import EvalancheWallet, WalletError, find_node


def load_env(path: Path):
    if not path.exists():
        return
    if path.is_symlink():
        raise ValueError('Secret configuration must not be a symlink')
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        name, sep, value = line.partition('=')
        name, value = name.strip(), value.strip()
        if not sep or not re.fullmatch(r'[A-Z_][A-Z0-9_]*', name):
            raise ValueError('Invalid environment configuration')
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '\"\x27':
            value = value[1:-1]
        os.environ.setdefault(name, value)


@contextmanager
def process_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another Wolfie process is using this state directory') from None
        yield


def ids(name: str):
    try:
        return {int(part.strip()) for part in os.environ.get(name, '').split(',') if part.strip()}
    except ValueError:
        raise ValueError('Telegram ID configuration must contain numeric IDs only') from None


def _budget_micro_env(name: str, default: int | None = None):
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    try:
        usd = Decimal(raw)
    except InvalidOperation:
        raise ValueError(f'{name} must be a positive USD amount') from None
    if not usd.is_finite() or usd <= 0:
        raise ValueError(f'{name} must be a positive USD amount')
    return int(usd * 1_000_000)


def _fallback_path():
    raw = os.environ.get('WOLFIE_EVENTS_FALLBACK_FILE', '').strip()
    return Path(raw) if raw else None


def _fuji_mcp_url():
    return validate_https_url(os.environ.get('WOLFIE_FUJI_MCP_URL'))


def doctor(home: Path):
    snapshot = home / 'knowledge/snapshot.json'
    pages = json.loads(snapshot.read_text()) if snapshot.exists() else []
    model = ModelClient.from_env()
    cap_micro = _budget_micro_env('WOLFIE_AI_BUDGET_USD', CAP_MICRO)
    event_cap_micro = _budget_micro_env('WOLFIE_AI_EVENT_BUDGET_USD')
    fallback = _fallback_path()
    fuji_mcp_url = _fuji_mcp_url()
    return {'home': str(home), 'explabs_key_present': bool(os.environ.get('EXPLABS_API_KEY')),
            'llm_key_present': bool(model.key),
            'llm': model.public_config(),
            'telegram_token_present': bool(os.environ.get('TELEGRAM_BOT_TOKEN')),
            'expected_bot_id_set': bool(os.environ.get('TELEGRAM_EXPECTED_BOT_ID')),
            'allowed_group_count': len(ids('WOLFIE_ALLOWED_CHAT_IDS')),
            'operator_count': len(ids('WOLFIE_OPERATOR_IDS')), 'knowledge_pages': len(pages),
            'builder_hub_mcp_enabled': os.environ.get('WOLFIE_MCP_ENABLED', '1') != '0',
            'fuji_mcp_url_configured': fuji_mcp_url is not None,
            'events_fallback_configured': fallback is not None,
            'events_fallback_exists': bool(fallback and fallback.is_file()),
            'evalanche_helper_present': (home / 'scripts/evalanche-wallet.mjs').is_file(),
            'node_present': Path(find_node()).is_file(),
            'wallet_key_file_configured': bool(os.environ.get('WOLFIE_WALLET_KEY_FILE')),
            'models': list(model.prices),
            'budget_usd': cap_micro / 1_000_000,
            'event_budget_usd': (event_cap_micro / 1_000_000 if event_cap_micro is not None else None),
            'verification_scope': 'Local configuration only; live checks are separate.'}


def smoke_check(home: Path):
    calendar = BuilderHubCalendar(fallback_path=_fallback_path())
    cal_report: dict = {'source': EVENTS_URL}
    cal_ok = False
    try:
        windows = calendar.active_windows()
        cal_ok = True
        cal_report.update(calendar.status())
        cal_report['active_count'] = len(windows)
        cal_report['events'] = [{'id': w.id, 'title': w.title, 'ends': w.ends.isoformat()} for w in windows]
    except CalendarUnavailable as exc:
        cal_report.update(calendar.status())
        cal_report['error'] = str(exc)
    mcp_enabled = os.environ.get('WOLFIE_MCP_ENABLED', '1') != '0'
    mcp_report: dict = {'enabled': mcp_enabled}
    mcp_ok = not mcp_enabled
    if mcp_enabled:
        client = BuilderHubMCP()
        rows = client.search('Fuji RPC', limit=1)
        mcp_report['status'] = client.last_status
        mcp_report['results'] = len(rows)
        mcp_ok = bool(rows) and client.last_status in ('live', 'partial_live')
    return {'ok': cal_ok and mcp_ok, 'calendar': cal_report, 'mcp': mcp_report}


def check_group_access(telegram, identity: dict, allowed: set):
    all_admin = True
    for chat in allowed:
        status = telegram.member(chat, identity['id']).get('status')
        if status not in ('member', 'administrator'):
            raise ValueError('Wolfie must be a member of every allowed event group')
        all_admin = all_admin and status == 'administrator'
    return all_admin


def main():
    parser = argparse.ArgumentParser(description='Wolfie hackathon companion')
    parser.add_argument('--home', type=Path, default=Path(__file__).resolve().parents[1])
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('doctor', 'run', 'inspect-telegram', 'configure-bot', 'budget',
                 'wallet-init', 'wallet-status', 'faucet-window', 'smoke'):
        commands.add_parser(name)
    ref = commands.add_parser('refresh')
    ref.add_argument('--limit', type=int, default=600)
    preview = commands.add_parser('preview')
    preview.add_argument('query', nargs='?', default='Fuji testnet tokens')
    preview.add_argument('--live', action='store_true', help='Use Builder Hub MCP with local fallback')
    args = parser.parse_args()
    os.umask(0o077)
    home = args.home.resolve()
    load_env(home / '.env.local')
    if args.command == 'doctor':
        print(json.dumps(doctor(home), indent=2))
        return
    if args.command == 'faucet-window':
        calendar = BuilderHubCalendar(fallback_path=_fallback_path())
        windows = calendar.active_windows()
        print(json.dumps({'source': EVENTS_URL, **calendar.status(),
                          'open': bool(windows),
                          'selection_required': len(windows) > 1,
                          'events': [{'id': window.id, 'title': window.title, 'url': window.url,
                                    'starts': window.starts.isoformat(), 'ends': window.ends.isoformat()}
                                     for window in windows]}, indent=2))
        return
    if args.command == 'smoke':
        report = smoke_check(home)
        print(json.dumps(report, indent=2))
        if not report['ok']:
            sys.exit(1)
        return
    if args.command == 'refresh':
        if not 1 <= args.limit <= 2000:
            raise ValueError('Refresh limit must be between 1 and 2000 pages')
        seeds = json.loads((home / 'knowledge/sources.json').read_text())['seeds']
        report = refresh(seeds, home / 'knowledge/snapshot.json', args.limit)
        print(json.dumps(report, indent=2))
        return
    if args.command == 'preview':
        kb = Knowledge.from_file(home / 'knowledge/snapshot.json', live=args.live)
        try:
            print(json.dumps({'event': Catalog(home / 'events').public('ethrome-2026'),
                              'faucet': FAUCET, 'retrieval': kb.search(args.query)}, ensure_ascii=False, indent=2))
        finally:
            kb.close()
        return
    state = Path(os.environ.get('WOLFIE_STATE_DIR', str(home / 'state')))
    cap_micro = _budget_micro_env('WOLFIE_AI_BUDGET_USD', CAP_MICRO)
    event_cap_micro = _budget_micro_env('WOLFIE_AI_EVENT_BUDGET_USD')
    if args.command == 'budget':
        store = Store(state / 'wolfie.sqlite', cap_micro=cap_micro, event_cap_micro=event_cap_micro)
        try:
            print(json.dumps(store.budget(), indent=2))
        finally:
            store.close()
        return
    if args.command in ('wallet-init', 'wallet-status'):
        wallet = EvalancheWallet(home)
        result = wallet.init() if args.command == 'wallet-init' else wallet.info()
        print(json.dumps(result, indent=2))
        return
    from .clients import Telegram
    token = os.environ.get('TELEGRAM_BOT_TOKEN', '')
    if not token:
        raise ValueError('Dedicated Telegram bot credentials are not configured')
    tg = Telegram(token)
    identity = tg.call('getMe')
    if args.command == 'inspect-telegram':
        # Stop the poller first. Omitting offset does not acknowledge queued updates.
        print(json.dumps({'bot_id': identity['id'], 'name': identity['first_name'],
                          'username': identity['username'],
                          'can_read_all_group_messages': identity.get('can_read_all_group_messages', False)}))
        updates = tg.call('getUpdates', {'timeout': 0, 'limit': 20})
        metadata = []
        for update in updates:
            message = update.get('message', {})
            chat = message.get('chat', {})
            if chat:
                metadata.append({'chat_id': chat['id'], 'type': chat['type'],
                                 'title': chat.get('title'), 'topic_id': message.get('message_thread_id')})
        print(json.dumps(metadata, ensure_ascii=False, indent=2))
        return
    expected = os.environ.get('TELEGRAM_EXPECTED_BOT_ID', '')
    if not expected or str(identity['id']) != expected or identity['first_name'].casefold() != 'wolfie':
        raise ValueError('Dedicated Wolfie bot identity has not been verified')
    if args.command == 'configure-bot':
        tg.call('setMyDescription', {'description': 'Your Avalanche/Team1 hackathon companion. Track guidance and Fuji help in the event topic; coding and debugging in DMs.'})
        tg.call('setMyCommands', {'commands': [
            {'command': command, 'description': description} for command, description in [
                ('help', 'Start here'), ('tracks', 'Our Team1 tracks'), ('faucet', 'Get test AVAX'),
                ('events', 'Choose or change your hackathon'),
                ('starter', 'Fuji starter checklist'),
                ('resources', 'Find documentation without an AI call'),
                ('submit', 'Submission instructions'), ('mentor', 'Human help'),
                ('privacy', 'How conversations are handled'), ('forget', 'Delete your conversation')]]})
        print('Bot description and commands configured; no group messages sent.')
        return
    allowed, operators = ids('WOLFIE_ALLOWED_CHAT_IDS'), ids('WOLFIE_OPERATOR_IDS')
    if not allowed or any(chat >= 0 for chat in allowed) or not operators:
        raise ValueError('Configure actual allowed group IDs and operator user IDs before running')
    all_admin = check_group_access(tg, identity, allowed)
    webhook = tg.call('getWebhookInfo')
    if webhook.get('url'):
        raise ValueError('A webhook is configured; stop its owner and remove it before polling')
    with process_lock(state / 'poller.lock'):
        store = Store(state / 'wolfie.sqlite', cap_micro=cap_micro, event_cap_micro=event_cap_micro)
        kb = Knowledge.from_file(home / 'knowledge/snapshot.json', live=os.environ.get('WOLFIE_MCP_ENABLED', '1') != '0')
        model_client = ModelClient.from_env()
        calendar = BuilderHubCalendar(fallback_path=_fallback_path())
        bot = Bot(store, Catalog(home / 'events'), kb, tg,
                  model_client, allowed, operators,
                  identity['username'], EvalancheWallet(home), calendar=calendar,
                  fuji_mcp_url=_fuji_mcp_url())
        running = True
        def stop(*_):
            nonlocal running
            running = False
        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
        failures = 0
        try:
            print(json.dumps({'status': 'polling', 'bot_id': identity['id'], 'username': identity['username'],
                              'all_groups_admin': all_admin,
                              'all_topic_messages_received': all_admin or bool(identity.get('can_read_all_group_messages')),
                              'topic_reply_policy': 'tag_required',
                              'faucet_window_policy': 'builder_hub_calendar',
                              'event_context_policy': 'per_user_active_hackathon',
                              'faucet_cap_scope': 'per_event'}), flush=True)
            while running:
                try:
                    updates = tg.call('getUpdates', {'offset': store.offset(), 'timeout': 25,
                                      'limit': 20, 'allowed_updates': ['message', 'callback_query']}, timeout=35)
                    for update in updates:
                        if not running:
                            break
                        try:
                            bot.handle(update)
                        except (ServiceError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
                            # Claims and unknown reservations remain durable; never retry blind.
                            print(json.dumps({'update_id': update.get('update_id'),
                                              'error_type': type(exc).__name__}), flush=True)
                    failures = 0
                    store.prune()
                except ServiceError:
                    failures += 1
                    print(json.dumps({'status': 'poll_error', 'attempt': failures}), flush=True)
                    time.sleep(min(2 ** min(failures, 5), 30))
        finally:
            kb.close()
            store.close()


if __name__ == '__main__':
    try:
        main()
    except (ValueError, ServiceError, WalletError, CalendarUnavailable) as exc:
        print('Wolfie: ' + str(exc), file=sys.stderr)
        sys.exit(1)
