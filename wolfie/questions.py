"""Small text heuristics that decide where a question is answered and what it may use."""

import re

# A fence, a compiler or runtime error, a stack frame, or a line that is shaped like
# code. Merely naming a contract, function or error type is not pasted code.
_PASTED_CODE = re.compile(
    r'```'
    r'|Traceback \(most recent call last\)'
    r'|\b[A-Z]\w*(?:Error|Exception):'
    r'|\bError \(\d+\):'
    r'|^[ \t]*(?:Error|error(?:\[\w+\])?):'
    r'|^[ \t]+at \S.*:\d+:\d+\)?[ \t]*$'
    r'|^[ \t]*File "[^"\n]+", line \d+'
    r'|\bpragma solidity\b'
    r'|\b(?:contract|interface|library)[ \t]+\w+[^{}\n?]{0,120}\{'
    r'|\b(?:function[ \t]+\w*|constructor|modifier[ \t]+\w+)[ \t]*\([^)]{0,300}\)[^{};\n?]{0,120}\{'
    r'|^[ \t]*(?:export[ \t]+)?(?:const|let|var)[ \t]+[^=\n]{1,80}=[^\n]*;[ \t]*$'
    r'|^[ \t]*import[ \t]+[{*"\']'
    r'|^[ \t]*def \w+\([^\n]{0,200}\)[^\n]{0,80}:[ \t]*$',
    re.MULTILINE)

_AVALANCHE = re.compile(
    r'\b(?:avalanche|avax|fuji|c-chain|icm|ictt|interchain|teleporter|precompiles?|subnets?|warp|rpc)\b',
    re.IGNORECASE)

# Wording that is only about hackathon logistics.
_LOGISTICS_ONLY = re.compile(
    r'\b(?:prizes?|judges|judging|giuria|premi[o]?'
    r'|submission (?:deadline|form|rules?)'
    r'|(?:submit|submitting) (?:my|our|the|a) (?:\w+ ){0,2}(?:project|demo|entry)'
    r'|consegna(?:re)? (?:il|del) (?:mio |nostro )?progetto)\b',
    re.IGNORECASE)

# Wording that is also ordinary programming vocabulary ("submit a transaction").
_LOGISTICS = re.compile(
    r'\b(?:tracks|(?:which|what|our|the) track|tracce|(?:quale|che) traccia'
    r'|bount(?:y|ies)|submit\w*|submission\w*|deadlines?|mentors?|mentore|scores?|scoring|criteria'
    r'|consegn\w*|scadenz[ae]|giudizi\w*|valutazion[ei])\b',
    re.IGNORECASE)

_TECHNICAL = re.compile(
    r'\b(?:transactions?|transazion[ei]|tx|user ?op\w*|contracts?|contratt[oi]|solidity|foundry'
    r'|hardhat|viem|ethers(?:\.js)?|wagmi|swaps?|permit|signatures?|firm[ae]|functions?|funzion[ei]'
    r'|wallets?|tokens?|rpc|deploy\w*)\b',
    re.IGNORECASE)

_DEBUG_REQUEST = re.compile(r'traceback|stack trace|debug|transaction reverted|exception:', re.IGNORECASE)


def is_pasted_code(text: str):
    return bool(_PASTED_CODE.search(text))


def mentions_avalanche(text: str):
    return bool(_AVALANCHE.search(text))


def is_event_question(text: str):
    """Lean towards False: a missed event question still gets the event data."""
    if is_pasted_code(text):
        return False
    if _LOGISTICS_ONLY.search(text):
        return True
    return bool(_LOGISTICS.search(text)) and not _TECHNICAL.search(text)


def should_search_docs(text: str):
    return mentions_avalanche(text) or not (is_pasted_code(text) or is_event_question(text))


def needs_private_help(text: str):
    """Code and debugging do not belong in the public group topic."""
    return is_pasted_code(text) or bool(_DEBUG_REQUEST.search(text))
