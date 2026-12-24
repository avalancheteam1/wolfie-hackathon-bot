"""The model's light Markdown as plain text plus Telegram entities.

No parse_mode, so nothing needs escaping. A span is (type, start, end, language) in characters;
Telegram's UTF-16 units appear only in `split`. Every pass is linear: answers are untrusted.
"""

import re
from bisect import bisect_right

LIMIT = 4096  # Telegram's message limit, in UTF-16 code units.
_FENCE = re.compile(r'([ \t]*)(`{3,})([^`]*)')
_LANGUAGE = re.compile(r'[A-Za-z0-9_+#.-]{1,32}')
_BACKTICKS = re.compile(r'`+')
_STARS = re.compile(r'\*+')


def _closing(line: str, ticks: str):
    line = line.strip()
    return line.startswith(ticks) and not line.strip('`')


def open_fence(markdown: str):
    """The backticks of a fence that was never closed, or None."""
    ticks = None
    for line in markdown.split('\n'):
        if ticks is None:
            opening = _FENCE.fullmatch(line.rstrip())
            ticks = opening[2] if opening else None
        elif _closing(line, ticks):
            ticks = None
    return ticks


def _code_spans(line: str):
    """(start, end, content) of `inline` code: a backtick run closed by one of the same length."""
    runs = [found.span() for found in _BACKTICKS.finditer(line)]
    following: list = [None] * len(runs)
    latest: dict[int, int] = {}
    for index in range(len(runs) - 1, -1, -1):
        size = runs[index][1] - runs[index][0]
        following[index], latest[size] = latest.get(size), index
    spans, index = [], 0
    while index < len(runs):
        close = following[index]
        if close is None:
            index += 1
            continue
        content = line[runs[index][1]:runs[close][0]]
        if content[:1] == content[-1:] == ' ' and content.strip():
            content = content[1:-1]
        spans.append((runs[index][0], runs[close][1], content))
        index = close + 1
    return spans


def _bold_marks(line: str, code: list):
    """Paired ** markers. Ones spaced or glued like an operator or a glob stay literal."""
    marks: list = []
    opened = None
    starts = [start for start, _, _ in code]
    for found in _STARS.finditer(line):
        start, end = found.span()
        inside = bisect_right(starts, start) - 1
        if end - start != 2 or (inside >= 0 and start < code[inside][1]):
            continue
        before = line[start - 1] if start else ' '
        after = line[end] if end < len(line) else ' '
        if (opened is not None and not before.isspace() and before != '/'
                and not (after.isalnum() or after in '_/')):
            marks += [(opened, opened + 2, 'open'), (start, end, 'close')]
            opened = None
        elif not after.isspace() and after != '/' and not (before.isalnum() or before in '_/\\'):
            opened = start
    return marks


def _inline(line: str):
    code = _code_spans(line)
    edits = sorted([(start, end, 'code', content) for start, end, content in code]
                   + [(start, end, kind, '') for start, end, kind in _bold_marks(line, code)])
    out: list = []
    spans: list = []
    position = size = 0
    bold = None

    def end_bold():
        if bold is not None and size > bold:
            spans.append(('bold', bold, size, None))

    for start, end, kind, content in edits:
        out.append(line[position:start])
        size += start - position
        position = end
        if kind == 'code':
            end_bold()  # Telegram does not allow bold around code.
            spans.append(('code', size, size + len(content), None))
            out.append(content)
            size += len(content)
            bold = None if bold is None else size
        elif kind == 'open':
            bold = size
        else:
            end_bold()
            bold = None
    out.append(line[position:])
    return ''.join(out), spans


def render(markdown: str):
    """(text, spans). Unmatched markers stay literal; an unclosed fence is code to the end."""
    blocks = []
    lines = iter(markdown.split('\n'))
    for line in lines:
        opening = _FENCE.fullmatch(line.rstrip())
        if not opening:
            blocks.append(_inline(line))
            continue
        indent, ticks, info = opening.groups()
        code = []
        for inner in lines:
            if _closing(inner, ticks):
                break
            code.append(inner[min(len(indent), len(inner) - len(inner.lstrip(' \t'))):])
        content = '\n'.join(code)
        if content:
            words = info.split()
            language = words[0] if words and _LANGUAGE.fullmatch(words[0]) else None
            blocks.append((content, [('pre', 0, len(content), language)]))
    spans, offset = [], 0
    for text, found in blocks:
        spans += [(kind, start + offset, end + offset, language) for kind, start, end, language in found]
        offset += len(text) + 1
    return '\n'.join(text for text, _ in blocks), spans


def _units(text: str):
    return len(text.encode('utf-16-le', 'surrogatepass')) // 2


def _fit(text: str, start: int, limit: int):
    """The furthest end of a chunk from `start` that stays within the limit."""
    used = 0
    for end in range(start, len(text)):
        used += 2 if text[end] > '\uffff' else 1
        if used > limit:
            return end
    return len(text)


def _cut(text: str, start: int, end: int, blocks: list):
    """(end of this chunk, start of the next). Code is split only when no other break exists."""
    starts = [first for first, _ in blocks]

    def in_code(index):
        block = bisect_right(starts, index) - 1
        return block >= 0 and index < blocks[block][1]

    half = start + (end - start) // 2
    breaks = [i for i in range(start + 1, end + 1) if text[i] == '\n']
    if breaks:
        best = max(breaks, key=lambda i: (not in_code(i), i >= half,
                                          text[i - 1] == '\n' or text[i + 1:i + 2] == '\n', i))
        return best, best + 1
    space = -1 if in_code(end) else text.rfind(' ', half, end)
    return (space, space + 1) if space > start else (end, end)


def split(text: str, spans=(), limit: int = LIMIT):
    """[(chunk, Telegram entities)]. Nothing but blank space at a break is ever left out."""
    blocks = [(start, end) for kind, start, end, _ in spans if kind == 'pre']
    chunks, start = [], 0
    while start < len(text):
        end = _fit(text, start, limit)
        stop, following = (end, end) if end == len(text) else _cut(text, start, end, blocks)
        chunk = text[start:stop]
        if chunk.strip():
            entities = []
            for kind, first, last, language in spans:
                first, last = max(first, start), min(last, stop)
                if first < last:
                    entity = {'type': kind, 'offset': _units(text[start:first]),
                              'length': _units(text[first:last])}
                    if language:
                        entity['language'] = language
                    entities.append(entity)
            chunks.append((chunk, entities))
        start = following
    return chunks or [('…', [])]
