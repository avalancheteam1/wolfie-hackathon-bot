"""Public knowledge retrieval: live Builder Hub MCP and an operator-refreshed fallback."""

import hashlib
import json
import re
import sqlite3
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

HOSTS = {'build.avax.network', 'cascade.team1.network'}
STOP = {'the', 'a', 'an', 'and', 'or', 'is', 'are', 'to', 'of', 'for', 'how', 'what', 'do',
        'i', 'my', 'this', 'that', 'can', 'with', 'on', 'in', 'me', 'please', 'il', 'la', 'le',
        'un', 'una', 'di', 'per', 'che', 'come', 'cosa', 'e', 'con', 'posso', 'mio', 'mia', 'su'}


def allowed_url(url: str):
    try:
        p = urlsplit(url)
        return p.scheme == 'https' and p.hostname in HOSTS and not p.username and not p.password and p.port in (None, 443)
    except ValueError:
        return False


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed_url(newurl):
            raise ValueError('Source redirect is outside the allowlist')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str):
    if not allowed_url(url):
        raise ValueError('Source is outside the allowlist')
    request = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (compatible; WolfieKnowledge/1.0)'})
    with urllib.request.build_opener(SafeRedirect()).open(request, timeout=15) as response:
        raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError('Source exceeds 2 MB')
        return raw.decode('utf-8', errors='replace')


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.text = []
        self.main = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'a' and attrs.get('href'):
            self.links.append(attrs['href'])
        if tag not in {'br', 'img', 'meta', 'link', 'input', 'hr', 'source', 'wbr', 'area', 'embed'}:
            self.stack.append(tag)
        if tag in {'p', 'div', 'h1', 'h2', 'h3', 'li', 'pre', 'br', 'section'}:
            self.handle_data('\n')

    def handle_endtag(self, tag):
        if tag in self.stack:
            self.stack = self.stack[:len(self.stack) - 1 - self.stack[::-1].index(tag)]

    def handle_data(self, data):
        if not set(self.stack) & {'script', 'style', 'nav', 'header', 'footer', 'noscript', 'svg'}:
            self.text.append(data)
            if 'main' in self.stack or 'article' in self.stack:
                self.main.append(data)


def extract(raw: str, url: str):
    if re.search(r'<(?:html|main|body|div|h1)\b', raw, re.IGNORECASE):
        parser = PageParser()
        parser.feed(raw)
        text = ' '.join(parser.main or parser.text)
        links = parser.links
    else:
        text = raw
        links = re.findall(r'\]\((https?://[^\s)]+)\)', raw)
    clean = '\n'.join(re.sub(r'[ \t]+', ' ', line).strip() for line in text.splitlines())
    clean = re.sub(r'\n{3,}', '\n\n', clean).strip()
    urls = []
    for link in links:
        p = urlsplit(urljoin(url, link))
        normalized = urlunsplit((p.scheme, p.netloc, p.path.rstrip('/') or '/', '', ''))
        if allowed_url(normalized):
            urls.append(normalized)
    return clean, list(dict.fromkeys(urls))


def crawlable(url: str):
    p = urlsplit(url)
    if re.search(r'\.(?:png|jpg|svg|webp|mp4|pdf|zip|css|js|ico)$', p.path):
        return False
    if p.hostname == 'build.avax.network':
        return p.path.startswith(('/docs/', '/academy/', '/integrations/', '/llms.txt')) or p.path in ('/academy', '/docs')
    return not p.path.startswith(('/api/', '/auth/', '/admin', '/privacy', '/terms'))


def refresh(seeds: list, destination: Path, limit=200, fetcher=fetch):
    old = json.loads(destination.read_text()) if destination.exists() else []
    pages = {p['url']: p for p in old if allowed_url(p['url'])}
    queue = list(dict.fromkeys(seeds + list(pages)))
    visited: set[str] = set()
    errors, changed = [], 0

    def load(url):
        try:
            raw = fetcher(url)
            text, links = extract(raw, url)
            if len(text) < 60:
                raise ValueError('Source has insufficient readable text')
            return text, links, None
        except (OSError, ValueError) as exc:
            return '', [], type(exc).__name__

    with ThreadPoolExecutor(max_workers=4) as pool:
        while queue and len(visited) < limit:
            batch: list[str] = []
            while queue and len(batch) < min(4, limit - len(visited)):
                url = queue.pop(0)
                if url not in visited and allowed_url(url) and crawlable(url):
                    visited.add(url)
                    batch.append(url)
            for url, (text, links, error) in zip(batch, pool.map(load, batch)):
                if error:
                    errors.append({'url': url, 'error': error})
                    continue
                stamp = datetime.now(UTC).isoformat()
                digest = hashlib.sha256(text.encode()).hexdigest()
                changed += int(pages.get(url, {}).get('sha256') != digest)
                pages[url] = {'url': url, 'title': text.splitlines()[0][:180], 'text': text,
                              'fetched_at': stamp, 'sha256': digest}
                queue.extend(link for link in links if link not in visited and link not in queue)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_suffix('.tmp')
    temp.write_text(json.dumps(list(pages.values()), ensure_ascii=False))
    temp.replace(destination)
    report = {'fetched_at': datetime.now(UTC).isoformat(), 'attempted': len(visited),
              'pages': len(pages), 'changed': changed, 'retained': sum(p['url'] in pages for p in old),
              'remaining_discovered': len(set(queue) - visited), 'errors': errors,
              'by_source': {label: sum(predicate(url) for url in pages) for label, predicate in {
                  'academy': lambda u: '/academy' in u,
                  'builder_hub': lambda u: 'build.avax.network' in u and '/academy' not in u,
                  'cascade': lambda u: 'cascade.team1.network' in u}.items()}}
    destination.with_name('refresh-report.json').write_text(json.dumps(report, indent=2))
    return report


class Knowledge:
    def __init__(self, pages: list, mcp=None):
        self.mcp = mcp
        self.lock = threading.Lock()
        self.db = sqlite3.connect(':memory:', check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('CREATE VIRTUAL TABLE docs USING fts5(title,text,url UNINDEXED,fetched_at UNINDEXED)')
        for page in pages:
            if not allowed_url(page['url']):
                continue
            text = page['text']
            for offset in range(0, len(text), 1500):
                chunk = text[offset:offset + 1800]
                if chunk.strip():
                    self.db.execute('INSERT INTO docs VALUES(?,?,?,?)',
                                    (page['title'], chunk, page['url'], page['fetched_at']))

    def close(self):
        with self.lock:
            self.db.close()

    def search(self, query: str, limit=5):
        local = self.search_local(query, limit)
        if self.mcp is None or 'cascade' in query.casefold():
            return local
        live = self.mcp.search(query, limit=min(3, limit))
        if not live:
            return local
        live_urls = {row['url'].removesuffix('.md').rstrip('/') for row in live}
        return (live + [row for row in local
                        if row['url'].removesuffix('.md').rstrip('/') not in live_urls])[:limit]

    def search_local(self, query: str, limit=5):
        terms = [t for t in dict.fromkeys(re.findall(r'\w{2,}', query.casefold())) if t not in STOP][:24]
        if not terms:
            return []
        expression = ' OR '.join('"' + t + '"' for t in terms)
        with self.lock:
            rows = self.db.execute('''SELECT title,text,url,fetched_at FROM docs WHERE docs MATCH ?
                ORDER BY bm25(docs,3,1,0,0) LIMIT ?''', (expression, limit * 10)).fetchall()
        results = []
        counts: dict[str, int] = {}
        for row in rows:
            url = row['url']
            if counts.get(url, 0) >= 2:
                continue
            counts[url] = counts.get(url, 0) + 1
            results.append(dict(row))
            if len(results) == limit:
                break
        return results

    @classmethod
    def from_file(cls, path: Path, live=False):
        pages = json.loads(path.read_text()) if path.exists() else []
        curated = path.with_name('curated.json')
        if curated.exists():
            pages.extend(json.loads(curated.read_text()))
        if live:
            from .mcp import BuilderHubMCP
            return cls(pages, mcp=BuilderHubMCP())
        return cls(pages)
