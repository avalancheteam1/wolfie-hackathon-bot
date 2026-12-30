"""Best-effort screening only. Never rely on it or paste secrets.

Look for common credentials, 64-hex keys (even with one whitespace break),
and English BIP-39 runs of 12 or more words, allowing one misspelling.
We also check numbered words and use a broader test for labelled phrases.
Other languages and unusual formatting can slip through, and ordinary
word lists can trigger warnings.
Whole and wrapped hashes share the same label checks. A key labelled
as a hash can pass. Two bare 32-hex lines look like one wrapped key.

Patterns are linear or use short fixed windows for messages up to 20 KB.
"""

import re
from pathlib import Path

# Credentials recognisable by their own shape.
TOKEN = re.compile(
    r'\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}'          # OpenAI-style API key
    r'|\b\d{8,}:[A-Za-z0-9_-]{30,}'               # Telegram bot token
    r'|\bxpl_[A-Za-z0-9_-]{24,}'                  # Experiential Labs key
    r'|\b(?:gh[opsur]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})'  # GitHub token
    r'|-----BEGIN [A-Z ]{0,20}PRIVATE KEY-----')  # PEM block

# A label directly assigned a value: NAME=value, "name": "value", --private-key value.
# The lookahead leaves the value unconsumed, so a second label inside it is still seen.
ASSIGNMENT = re.compile(
    r'(?:private[_ -]?key|api[_ -]?key|password|seed[_ -]?phrase|mnemonic|chiave[_ ]privata'
    r'|frase[_ ](?:segreta|seed))'
    r'["\'`\]]{0,2}\s{0,40}(?::=|=>|[:=])\s{0,40}(?=(\S{1,120}))', re.IGNORECASE)
# A flag takes its value after a space. A digit is required so that
# "what does --private-key override?" is still a question.
KEY_FLAG = re.compile(r'--private-key(?:\s{1,40}|=)(?=((?=[^\s\d]{0,120}\d)[^\s-]\S{0,120}))')
MNEMONIC_FLAG = re.compile(r'--mnemonic(?:\s{1,40}|=)(?=(["\']\S{1,120}))')

# Values that point at a secret without containing it.
SAFE_VALUE = re.compile(
    r'\$(?:\{[A-Za-z_]\w*[}:]|\(|[A-Z_][A-Z0-9_]*(?![A-Za-z0-9_]))'  # $VAR ${VAR} $(cmd)
    r'|\$env:|%[A-Z_][A-Z0-9_]*%'                                    # PowerShell, cmd
    r'|(?:process|Deno|Bun|import\.meta)\.env|os\.(?:environ|getenv)|ENV\['
    r'|[a-z][A-Za-z_.:]*(?:Uint|String|Bytes32)?\('                 # vm.envUint( loadKey(
    r'|[A-Z][A-Z0-9_]*='                                            # next line of an empty .env
    r'|<|\.\.\.|…|0x(?:\.\.\.|…|_|\{|\$|[Yy])|[Yy]our|YOUR|x{4,}|\*{3,}|\[?(?:redacted|REDACTED)'
    r'|(?:string|Uint8Array|bytes32|Hex|undefined|null)\b')

# Exactly 64 hex digits: a private key and a transaction hash look the same.
# Consume only the first fragment so a short unrelated hex word before a
# wrapped key cannot hide it. Check the combined digit count in _bare_hex.
HEX_VALUE = re.compile(
    r'(?<![0-9a-f])(?:0x)?(?:[0-9a-f]{64}(?![0-9a-f])'
    r'|([0-9a-f]{1,63})(?=\s+([0-9a-f]{1,63})(?![0-9a-f])))', re.IGNORECASE)

# A 64-hex value is allowed only when a hash-like label leads right up to it.
HASH_LABEL = (
    r'(?:/(?:tx|block)/'
    r'|(?<![a-z0-9_])bytes32(?:\[\d{0,4}\])?'
    r'(?:\s+(?:public|private|internal|constant|immutable|memory)(?![a-z0-9_]))*'
    r'(?:\s+[a-z_]\w{0,60})?'
    r'|(?<![a-z0-9_])(?:[a-z_]{0,40}(?:hash(?:es)?|root|_role|digest|salt)|keccak256|sha256'
    r'|tx(?:[_ ]?id|s)?|(?:transaction|block)(?:[_ ]?id|s)?|transazion[ei]|blocco'
    r'|topics?[0-3]?|role)(?![a-z0-9_]))')
# Only punctuation and these words may sit between the label and the value.
FILLER = (
    r'(?:[\s"\'`:=({\[<#>*|,?!-]'
    r'|\b(?:is|was|of|the|a|this|that|my|our|here|value|number|for|on|avalanche|fuji|deploy|deployment'
    r'|failed|reverted|do|does|di|del|della|dello|è|la|il|fallita)\b)*')
HASH_CONTEXT = re.compile(HASH_LABEL + FILLER + r'\Z', re.IGNORECASE)
# Any of these next to the hash label cancels it: "bytes32 privateKey = 0x…".
KEY_WORDS = re.compile(
    r'priv(?:ate)?[\s_-]{0,3}key|(?<![a-z])pk(?![a-z])|secret|mnemonic|seed|chiave|segret'
    r'|key(?!cc)|(?:deployer|signer|account)\w{0,20}\s{0,9}=', re.IGNORECASE)
LIST_SEPARATOR = re.compile(r'[\s"\'\[\]]{0,80},[\s"\'\[\]]{0,80}')

SEED_LABEL = re.compile(
    r'(?:seed|mnemonic)(?:[\s_-]{0,3}(?:phrase|words))?|(?:recovery|secret)[\s_-]{0,3}(?:recovery[\s_-]{0,3})?(?:phrase|words)'
    r'|frase[\s_-]{0,3}(?:segreta|mnemonica|di[\s_-]{1,3}(?:recupero|ripristino))'
    r'|parole[\s_-]{0,3}(?:segrete|di[\s_-]{1,3}(?:recupero|ripristino))', re.IGNORECASE)
WORD_SPLIT = re.compile(r'[\s,;|:="\'`()\[\]{}<>*•-]+')
NUMBERING = re.compile(r'^\d{1,2}[.)]?')
NUMBERED_WORD = re.compile(r'(?<!\w)([0-9]{1,2})(?:[.)]\s*|\s+)([a-z]{2,9})(?!\w)', re.IGNORECASE)
SEED_WORD = re.compile(r'[a-z]{3,8}')
# Common English words that are not in BIP-39, so they show the run is ordinary prose.
PROSE_WORDS = frozenset(('and', 'are', 'but', 'for', 'from', 'how', 'not', 'should', 'the'))

BIP39_LIST = Path(__file__).with_name('bip39-english.txt').read_text(encoding='ascii').strip()
BIP39_WORDS = frozenset(BIP39_LIST.split())


def _bare_hex(text: str):
    """True if some 64-hex value is not clearly a transaction, block or bytes32 value."""
    allowed_until = None
    for found in HEX_VALUE.finditer(text):
        if found[1] and len(found[1]) + len(found[2]) != 64:
            continue
        start = found.start()
        # Later items of a list share the first item's label: "topics": ["0x…", "0x…"].
        if allowed_until is None or not LIST_SEPARATOR.fullmatch(text, allowed_until, start):
            before = text[max(0, start - 160):start]
            label = HASH_CONTEXT.search(before)
            if not label:
                return True
            sentence = re.split(r'[\n.!?;]', before[:label.start()])[-1]
            if KEY_WORDS.search(sentence[-48:] + label[0]):
                return True
        allowed_until = found.end(2) if found[1] else found.end()
    return False


def _unlabelled_phrase(text: str) -> bool:
    # Every supported length contains a 12-word window. On a typo, keep
    # only the exact run immediately before it, dropping any earlier typo.
    exact = 0
    last_miss = start = -1
    previous = ''
    for i, token in enumerate(WORD_SPLIT.split(text)):
        word = token.rstrip('.!?').casefold()
        if word in BIP39_WORDS:
            exact += 1
        elif re.fullmatch(r'[a-z]{2,9}', word):
            start, last_miss = last_miss, i
            exact = 0
        else:
            exact = 0
            start = last_miss = i
        # Both words are also in the dictionary. Don't count an introductory
        # label toward a short list, but preserve exact dictionary matches.
        if previous == 'seed' and word == 'phrase':
            start = last_miss = i
        previous = word
        if exact >= 12 or i - start >= 12:
            return True
    return False


def _numbered_phrase(text: str) -> bool:
    # Only join consecutive single-word items. Stripping every number would
    # turn short numbered instructions into a single run of common words.
    words: list[str] = []
    end = 0
    for item in NUMBERED_WORD.finditer(text):
        number = int(item[1])
        if number == 1:
            words = [item[2]]
        elif words and number == len(words) + 1 and not text[end:item.start()].strip():
            words.append(item[2])
        else:
            words.clear()
        end = item.end()
        if len(words) == 12 and _unlabelled_phrase(' '.join(words)):
            return True
    return False


def _seed_phrase(text: str):
    # /ready can encounter the public dictionary itself, which contains "seed".
    text = text.replace(BIP39_LIST, ' ')
    if _unlabelled_phrase(text) or _numbered_phrase(text):
        return True
    for label in SEED_LABEL.finditer(text):
        run = 0
        for token in WORD_SPLIT.split(text[label.end():label.end() + 500]):
            token = NUMBERING.sub('', token)  # "1. word" and "1.word" lists
            if not token:
                continue
            word = token.rstrip('.!?').casefold()
            run = run + 1 if SEED_WORD.fullmatch(word) and word not in PROSE_WORDS else 0
            if run >= 12:
                return True
            if token[-1] in '.!?':
                run = 0
    return False


def contains_secret(text: str):
    if TOKEN.search(text):
        return True
    for pattern in (ASSIGNMENT, KEY_FLAG, MNEMONIC_FLAG):
        for found in pattern.finditer(text):
            value = found[1].lstrip('"\'`[({')
            if len(value) >= 8 and not SAFE_VALUE.match(value):
                return True
    return _bare_hex(text) or _seed_phrase(text)
