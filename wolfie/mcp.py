"""Bounded, read-only Builder Hub MCP lookup. Only public topic labels leave the bot."""

import json
import re
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from datetime import UTC, datetime
from http.client import HTTPException
from urllib.parse import unquote, urlsplit, urlunsplit

from .clients import NoRedirect, ServiceError

ENDPOINT = 'https://build.avax.network/api/mcp'
TOPICS = [
    ('Avalanche', r'\bavalanche\b'), ('Fuji', r'\bfuji\b'),
    ('C-Chain', r'\bc[- ]chain\b'), ('P-Chain', r'\bp[- ]chain\b'),
    ('X-Chain', r'\bx[- ]chain\b'), ('Avalanche L1', r'\b(?:l1s?|subnets?)\b'),
    ('Core wallet', r'\bcore(?:\.app| wallet)?\b'), ('wallet', r'\bwallets?\b'),
    ('Solidity', r'\bsolidity\b'), ('Foundry', r'\bfoundry\b'),
    ('Hardhat', r'\bhardhat\b'), ('Remix', r'\bremix\b'),
    ('ICM', r'\bicm\b'), ('ICTT', r'\bictt\b'), ('Teleporter', r'\bteleporter\b'),
    ('precompile', r'\bprecompiles?\b'), ('Warp messaging', r'\bwarp\b'),
    ('ERC-20', r'\berc[- ]?20\b'), ('ERC-721', r'\berc[- ]?721\b'),
    ('ERC-4337', r'\berc[- ]?4337\b'), ('x402', r'\bx402\b'),
    ('RPC', r'\brpcs?\b'), ('chain ID', r'\bchain[-_ ]?id\b'),
    ('faucet', r'\bfaucet\b'), ('gas fees', r'\b(?:gas|fees)\b'),
    ('deploy', r'\b(?:deploy\w*|distribuire)\b'), ('smart contracts', r'\bsmart contracts?\b'),
    ('stablecoins', r'\bstablecoins?\b'), ('tokenized assets', r'\b(?:tokenized assets|rwa)\b'),
    ('cross-chain', r'\bcross[- ]chain\b'), ('bridge', r'\bbridg(?:e|es|ing)\b'),
    ('validator', r'\bvalidators?\b'), ('staking', r'\b(?:staking|stake)\b'),
    ('Avalanche CLI', r'\bcli\b'), ('Avalanche SDK', r'\bsdk\b'),
    ('eERC20 privacy', r'\beerc[- ]?20\b'), ('allowlist', r'\ballowlist\b'),
    ('access control', r'\baccess control\b'), ('transaction revert', r'\brevert(?:ed)?\b'),
    ('eth_chainId', r'\beth_chainid\b'), ('eth_getBalance', r'\beth_getbalance\b'),
    ('EVM', r'\bevm\b'), ('AvalancheGo', r'\bavalanchego\b'),
    ('viem', r'\bviem\b'), ('ethers', r'\bethers(?:\.js)?\b'), ('wagmi', r'\bwagmi\b'),
    ('testnet', r'\btestnets?\b'), ('USDC', r'\busdc\b'), ('AVAX', r'\bavax\b'),
    ('payments', r'\bpayments?\b'), ('privacy', r'\bprivacy\b'),
    ('Helicon', r'\bhelicon\b'), ('Igloo', r'\bigloo\b'),
    ('Granite', r'\bgranite\b'), ('Etna', r'\betna\b'),
    ('ACP-285', r'\bacp[- ]?285\b'), ('ACP', r'\bacp\b(?!-)'),
    ('Fuji MCP', r'\bfuji[- ]?mcp\b'), ('plugin v47', r'\bplugin[- ]?v?47\b'),
    ('Builder Hub', r'\bbuilder[- ]?hub\b'), ('Team1', r'\bteam[- ]?1\b'),
    ('Avalanche Academy', r'\bacademy\b'), ('Account Abstraction', r'\baccount abstraction\b'),
    ('smart account', r'\bsmart accounts?\b'),
]


def public_query(query: str):
    """Do not send raw questions, code, URLs, addresses, names or conversation history."""
    query = re.sub(r'```.*?(?:```|$)', ' ', query, flags=re.DOTALL)
    query = re.sub(r'https?://\S+|\S+@\S+', ' ', query)
    found = []
    for label, pattern in TOPICS:
        match = re.search(pattern, query, re.IGNORECASE)
        if match:
            found.append((match.start(), label))
    labels = list(dict.fromkeys(label for _, label in sorted(found)))
    if any(label.startswith('Avalanche ') for label in labels):
        labels = [label for label in labels if label != 'Avalanche']
    if 'Core wallet' in labels:
        labels = [label for label in labels if label != 'wallet']
    if 'Fuji MCP' in labels:
        labels = [label for label in labels if label != 'Fuji']
    result = ''
    for label in labels:
        candidate = (result + ' ' + label).strip()
        if len(candidate) <= 180:
            result = candidate
    return result


def source_url(url: str):
    try:
        parsed = urlsplit(url)
        path = unquote(parsed.path)
        if (parsed.scheme != 'https' or parsed.hostname != 'build.avax.network'
                or parsed.username or parsed.password or parsed.port not in (None, 443)
                or not path.startswith(('/docs/', '/academy/', '/integrations/', '/blog/'))
                or any(segment in ('.', '..') for segment in path.split('/'))):
            return None
        return urlunsplit(('https', 'build.avax.network', parsed.path, '', ''))
    except ValueError:
        return None


class BuilderHubMCP:
    def __init__(self, endpoint=ENDPOINT, timeout=3.0):
        self.endpoint = endpoint
        self.timeout = timeout
        self.sequence = 0
        self.cache: OrderedDict[tuple[str, int], tuple[float, list]] = OrderedDict()
        self.blocked_until = 0.0
        self.last_status = 'unused'
        # Guards the fields above only; lookups run outside it so they overlap.
        self.lock = threading.Lock()

    def _block(self, seconds: float):
        with self.lock:
            self.blocked_until = max(self.blocked_until, time.monotonic() + seconds)

    def call(self, name: str, arguments: dict):
        if name not in ('docs_search', 'docs_fetch'):
            raise ValueError('MCP tool is outside Wolfie’s read-only documentation allowlist')
        if name == 'docs_search':
            query = public_query(str(arguments.get('query', '')))
            if not query:
                raise ValueError('No public documentation topic')
            arguments = {'query': query, 'limit': max(1, min(5, int(arguments.get('limit', 3))))}
        else:
            path = arguments.get('url', '')
            canonical = source_url('https://build.avax.network' + path) if isinstance(path, str) else None
            if not canonical:
                raise ValueError('MCP document is outside the approved source paths')
            arguments = {'url': urlsplit(canonical).path}
        with self.lock:
            self.sequence += 1
            request_id = self.sequence
        payload = {'jsonrpc': '2.0', 'id': request_id, 'method': 'tools/call',
                   'params': {'name': name, 'arguments': arguments}}
        request = urllib.request.Request(self.endpoint, data=json.dumps(payload).encode(), headers={
            'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream',
            'User-Agent': 'Mozilla/5.0 (compatible; WolfieDocumentation/1.0)'})
        try:
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=self.timeout) as response:
                data = self._read_response(response, request_id)
        except urllib.error.HTTPError as exc:
            code = exc.code
            if code == 429:
                try:
                    delay = max(1, min(300, float(exc.headers.get('Retry-After', '30'))))
                except ValueError:
                    delay = 30
                self._block(delay)
            exc.close()
            raise ServiceError(f'Builder Hub MCP HTTP {code}') from None
        if not isinstance(data, dict) or data.get('error'):
            raise ServiceError('Builder Hub MCP returned a protocol error')
        result = data.get('result')
        if not isinstance(result, dict) or result.get('isError'):
            raise ServiceError('Builder Hub MCP lookup failed')
        content = result.get('content', [])
        if not isinstance(content, list):
            raise ServiceError('Builder Hub MCP content is invalid')
        return '\n'.join(block['text'] for block in content
                         if isinstance(block, dict) and block.get('type') == 'text'
                         and isinstance(block.get('text'), str))

    def _read_response(self, response, request_id: int):
        deadline = time.monotonic() + self.timeout
        body = b''
        sse = 'text/event-stream' in response.headers.get('Content-Type', '')
        while time.monotonic() < deadline:
            chunk = response.read1(65536)
            body += chunk
            if len(body) > 1_000_000:
                raise ServiceError('Builder Hub MCP response exceeded its size limit')
            try:
                text = body.decode('utf-8')
                if not sse:
                    candidate = json.loads(text)
                    if isinstance(candidate, dict) and candidate.get('id') == request_id:
                        return candidate
                else:
                    frames = text.replace('\r\n', '\n').split('\n\n')
                    for frame in frames[:-1]:
                        event = '\n'.join(line[5:].lstrip() for line in frame.splitlines() if line.startswith('data:'))
                        if event:
                            candidate = json.loads(event)
                            if isinstance(candidate, dict) and candidate.get('id') == request_id:
                                return candidate
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass
            if not chunk:
                break
        raise ServiceError('Builder Hub MCP response was incomplete or timed out')

    def search(self, query: str, limit=3):
        query = public_query(query)
        if not query:
            self.last_status = 'skipped'
            return []
        limit = max(1, min(3, limit))
        key = (query, limit)
        now = time.monotonic()
        with self.lock:
            cached = self.cache.get(key)
            if cached and cached[0] > now:
                self.cache.move_to_end(key)
                self.last_status = 'cache'
                return cached[1]
        if self.blocked_until > now:
            self.last_status = 'cooldown'
            return []
        try:
            text = self.call('docs_search', {'query': query, 'limit': limit})
            pattern = r'(?m)^\d+\. \[([^\]\n]+)\]\((https://[^\s)]+)\)[^\n]*\n'
            headers = list(re.finditer(pattern, text))
            rows = []
            for index, match in enumerate(headers):
                url = source_url(match.group(2))
                if not url:
                    continue
                end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
                excerpt = text[match.end():end].strip()[:1800]
                rows.append({'title': match.group(1)[:180], 'url': url, 'text': excerpt,
                             'fetched_at': datetime.now(UTC).isoformat(), 'origin': 'builder_hub_mcp'})
                if len(rows) == limit:
                    break
            partial = False
            if rows:
                try:
                    full = self.call('docs_fetch', {'url': urlsplit(rows[0]['url']).path})
                    terms = re.findall(r'\w{2,}', query.casefold())
                    chunks = [full[i:i + 1800] for i in range(0, min(len(full), 200000), 1500)]
                    if chunks:
                        rows[0]['text'] = max(chunks, key=lambda value: sum(t in value.casefold() for t in terms))
                except (OSError, ValueError, HTTPException, ServiceError):
                    self._block(30)
                    partial = True
            with self.lock:
                self.cache[key] = (time.monotonic() + 120, rows)
                self.cache.move_to_end(key)
                while len(self.cache) > 128:
                    self.cache.popitem(last=False)
            self.last_status = 'partial_live' if partial else 'live'
            return rows
        except (OSError, ValueError, HTTPException, ServiceError):
            self._block(30)
            self.last_status = 'fallback'
            return []
