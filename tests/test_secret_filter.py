import hashlib
import time
import unittest
from pathlib import Path

from wolfie.secret_filter import contains_secret

# Built at run time so that nothing here resembles a real credential.
KEY = '0x' + 'ab12' * 16
BARE = 'cd34' * 16
WRAPPED = KEY[:42] + '\n' + KEY[42:]
ADDRESS = '0x' + 'ef56' * 10
WORDS = ['apple', 'banana', 'cherry', 'garden', 'window', 'pencil', 'rocket', 'silver',
         'meadow', 'candle', 'forest', 'bridge', 'orange', 'planet', 'ladder', 'pocket',
         'button', 'castle', 'dragon', 'feather', 'guitar', 'hammer', 'island', 'jungle']


ROOT = Path(__file__).resolve().parents[1]
# Published BIP-39 zero-entropy example.
VECTOR = 'abandon ' * 11 + 'about'


def phrase(count, sep=' '):
    return sep.join(WORDS[:count])


SECRETS = {
    'plain words': VECTOR,
    'one per line': VECTOR.replace(' ', '\n'),
    'wallet': f'my wallet is {VECTOR}',
    'metamask': f'metamask: {VECTOR}',
    'backup': f'backup words: {VECTOR}',
    'trailing label': f'{VECTOR} is my seed phrase',
    'typo': VECTOR.replace('abandon', 'abandno', 1),
    'middle typo': 'abandon ' * 5 + 'abandno ' + 'abandon ' * 5 + 'about',
    'last typo': VECTOR[:-1] + 'x',
    'unlabelled wrapped key': WRAPPED,
    'key cancels wrapped hash label': f'my private key, hash: {WRAPPED}',
    'wrapped solidity key': f'bytes32 privateKey = {WRAPPED};',
    'two bare halves': BARE[:32] + '\n' + BARE[32:],
    'split key': KEY[:34] + ' ' + KEY[34:],
    'wrapped key': BARE[:17] + '\n' + BARE[17:],
    **{f'unlabelled {n}': 'abandon ' * (n - 1) + 'about' for n in (12, 15, 18, 21, 24)},
    'env assignment': f'PRIVATE_KEY={KEY}',
    'env without 0x': f'DEPLOYER_PRIVATE_KEY={BARE}',
    'flag space': f'forge create src/C.sol:C --private-key {KEY}',
    'flag equals': f'cast send --private-key={KEY}',
    'flag continuation': f'forge create --private-key \\\n  {BARE}',
    'flag truncated key': 'cast send --private-key 0xab12ab12ab12',
    'sentence': f'my private key is {KEY}',
    'italian key': f'la mia chiave privata è {KEY}',
    'italian assignment': 'chiave privata: ab12ab12ab12',
    'json': f'{{"privateKey": "{KEY}"}}',
    'json short value': '{"privateKey": "ab12ab12ab12"}',
    'hardhat': f'networks: {{ fuji: {{ accounts: ["{KEY}"] }} }}',
    'hardhat second': f'accounts: [process.env.PRIVATE_KEY, "{KEY}"]',
    'env fallback': f'const k = process.env.PRIVATE_KEY || "{KEY}"',
    'mnemonic flag': f'cast wallet address --mnemonic "{phrase(12)}"',
    'mnemonic flag opaque': 'cast send --mnemonic "abcd1234efgh"',
    'broadcast': f'vm.startBroadcast({KEY});',
    'broadcast cast': f'vm.startBroadcast(uint256({KEY}));',
    'unlabelled': KEY,
    'unlabelled bare': BARE,
    'unlabelled in text': f'why does this fail {KEY}',
    'solidity key': f'bytes32 privateKey = {KEY};',
    'solidity pk': f'bytes32 constant pk = {KEY};',
    'solidity deployer': f'bytes32 deployer = {KEY};',
    'key hash wording': f'my private key, hash: {KEY}',
    'hash then key': f'tx hash {KEY} and my key {KEY}',
    'hash then key newline': f'tx hash: {KEY}\n{KEY}',
    'hash word far away': f'the tx failed when I signed with {KEY}',
    'password': 'password=hunterhunter2',
    'password dollar': 'password: $uperSecret123',
    'api key': 'API_KEY = "abcd1234abcd1234"',
    'two labels': 'api_key=process.env.KEY,password=hunterhunter2',
    'openai': 'sk-' + 'test' * 8,
    'telegram': '1' * 9 + ':' + 'a' * 35,
    'experiential': 'xpl_' + 'testonly' * 8,
    'pem': '-----BEGIN ' + 'EC PRIVATE KEY-----',
    'pem encrypted': '-----BEGIN ' + 'ENCRYPTED PRIVATE KEY-----',
    'resources': f'/resources {KEY}',
    'long message': 'x ' * 9000 + KEY,
    **{f'seed {n}': f'my seed phrase is {phrase(n)}' for n in (12, 15, 18, 21, 24)},
    'mnemonic label': f'mnemonic: {phrase(12)}.',
    'recovery phrase': f'Recovery phrase\n{phrase(12, chr(10))}',
    'numbered': 'seed words: ' + ' '.join(f'{n}. {w}' for n, w in enumerate(WORDS[:12], 1)),
    'comma list': f'secret recovery phrase = "{phrase(12, ", ")}"',
    'numbered tight': 'seed: ' + ' '.join(f'{n}.{w}' for n, w in enumerate(WORDS[:12], 1)),
    'password next line': 'password:\nhunterhunter2',
    'italian seed': f'frase segreta: {phrase(12)}',
    'italian seed mixed': f'il mio seed è {phrase(12)}',
    'italian recovery': f'frase di recupero {phrase(12).upper()}',
}

HARMLESS = {
    'wrapped hash': f'tx hash: {WRAPPED}',
    'wrapped fuji': f'Transaction hash on Avalanche Fuji: {WRAPPED}',
    'wrapped topics': f'topics: ["{KEY}", "{WRAPPED}", "{KEY}"]',
    'numbered steps': '1. open app 2. select network 3. enter address 4. check balance 5. send coin 6. save result',
    'task checklist': '1) clone 2) install 3) configure 4) compile 5) deploy 6) verify '
                      '7) debug 8) document 9) record 10) upload 11) submit 12) celebrate',
    'numbered list': '\n'.join(f'{i}. Project {i} on Avalanche Fuji' for i in range(1, 16)),
    'avalanche fuji': f'Transaction hash on Avalanche Fuji: {KEY}',
    'fuji tx': f'my Fuji tx {KEY}',
    'builder question': 'Can you help me find the right way to build a simple payment app on Fuji?',
    'contract': 'function send(address user, uint amount) public { require(amount > 0); }',
    'log': 'ERROR: failed to load config from file at line 12: unexpected end of input',
    'italian': 'Come posso vedere se la mia transazione su Avalanche Fuji è andata a buon fine?',
    'tx hash': f'tx hash: {KEY}',
    'tx': f'why did tx {KEY} revert?',
    'transaction': f'this transaction failed: {KEY}',
    'transaction hash sentence': f'the transaction hash of my deploy is {KEY}',
    'camel case': f'{{"transactionHash": "{KEY}", "blockHash": "{KEY}"}}',
    'receipt columns': f'blockHash            {KEY}\ntransactionHash      {KEY}',
    'foundry output': f'Hash: {KEY}\nTransaction: {KEY}',
    'block hash': f'block hash {KEY}',
    'italian tx': f'la transazione {KEY} è fallita',
    'italian hash': f'hash della transazione: {KEY}',
    'bytes32 value': f'bytes32 value = {KEY}',
    'role': f'bytes32 public constant MINTER_ROLE = {KEY};',
    'domain': f'bytes32 constant DOMAIN_SEPARATOR = {KEY};',
    'bytes32 call': f'bytes32({KEY})',
    'merkle root': f'merkle root is {KEY}',
    'topic': f'topic0: {KEY}',
    'topics list': f'"topics": [\n  "{KEY}",\n  "{KEY}",\n  "{KEY}"\n]',
    'explorer': f'https://testnet.snowtrace.io/tx/{KEY}',
    'explorer path': f'see https://explorer-test.avax.network/c-chain/block/{KEY} please',
    'address': f'my address is {ADDRESS}',
    'faucet': f'/faucet {ADDRESS}',
    'calldata': '0xa9059cbb' + '0' * 128,
    'signature': '0x' + 'ab' * 65,
    'shell env': 'forge create --private-key $PRIVATE_KEY src/C.sol:C',
    'shell env braces': 'PRIVATE_KEY=${PRIVATE_KEY}',
    'shell env quoted': 'cast send --private-key="$PK_1"',
    'node env': 'accounts: [process.env.PRIVATE_KEY]',
    'node env assigned': 'const privateKey = process.env.PRIVATE_KEY;',
    'python env': 'private_key = os.getenv("PRIVATE_KEY")',
    'forge env': 'uint256 deployerPrivateKey = vm.envUint("PRIVATE_KEY");',
    'powershell env': '$privateKey = $env:PRIVATE_KEY',
    'empty env template': 'PRIVATE_KEY=\nRPC_URL=https://api.avax-test.network/ext/bc/C/rpc',
    'generator': 'const privateKey = generatePrivateKey()',
    'type': 'function load(privateKey: string) {}',
    'placeholder': 'PRIVATE_KEY=your_private_key_here',
    'angle placeholder': '--private-key <PRIVATE_KEY>',
    'mnemonic env': 'cast send --mnemonic "$MNEMONIC"',
    'question': 'What is a private key and how do I keep it safe?',
    'flag question': 'what does --private-key override in forge create?',
    'keystore': 'cast wallet import fuji-dev --interactive then use --account fuji-dev',
    'seed question': ('What is a seed phrase and how should I back it up so that nobody else '
                      'can ever read it from my laptop?'),
    'italian question': 'Come posso proteggere la mia frase segreta e la chiave privata del wallet?',
    'seed round': 'We raised a seed round. Can you help with our demo video for the hackathon?',
    'eleven words': f'seed phrase {phrase(11)}',
}


class SecretFilterTests(unittest.TestCase):
    def test_secrets_are_blocked(self):
        for name, text in SECRETS.items():
            with self.subTest(name):
                self.assertTrue(contains_secret(text))

    def test_ordinary_builder_text_is_allowed(self):
        for name, text in HARMLESS.items():
            with self.subTest(name):
                self.assertFalse(contains_secret(text))

    def test_numbered_phrase_without_label(self):
        for marker, separator in [('. ', '\n'), (') ', ' '), (' ', ' '), ('.', ' ')]:
            with self.subTest(marker=marker):
                text = separator.join(f'{i}{marker}{word}' for i, word in enumerate(VECTOR.split(), 1))
                self.assertTrue(contains_secret(text))

    def test_public_files(self):
        words = (ROOT / 'wolfie/bip39-english.txt').read_bytes()
        self.assertEqual(hashlib.sha256(words).hexdigest(),
                         '2f5eed53a4727b4bf8880d8f3f199efc90e58503646d9ff8eff3a2ed3b24dbda')
        self.assertFalse(contains_secret(words.decode()))
        self.assertTrue(contains_secret(words.decode() + VECTOR))
        for name in ('README.md', 'package-lock.json', 'CONTRIBUTING.md'):
            with self.subTest(name):
                self.assertFalse(contains_secret((ROOT / name).read_text()))

    def test_adversarial_20kb_input_is_fast(self):
        def fill(unit):
            return (unit * (20000 // len(unit) + 1))[:20000]
        cases = [fill(unit) for unit in (
            '1. abandon 2. abandon ', 'tx hash: ' + WRAPPED + ' ',
            'abandon ' * 10 + 'unknownword otherword ', 'a' * 31 + ' ', 'a' * 63 + ' ',
            'a', '1', ' ', 'sk-', 'seed ', 'mnemonic ', 'password', 'password=', 'private_key: $A ',
            '--private-key ', '-----BEGIN ', 'tx is ', 'bytes32 ', 'hash' * 9 + ' ', f'tx {KEY} ',
            f'{KEY},', 'seed abc abc abc abc abc abc abc abc abc abc abc and ')]
        cases += ['password' + ' ' * 20000, 'tx' + ' ' * 20000 + KEY, fill('a') + KEY,
                  '--private-key ' + 'a' * 20000, 'tx ' + fill('is ') + KEY]
        for text in cases:
            with self.subTest(text[:30]):
                started = time.perf_counter()
                contains_secret(text)
                self.assertLess(time.perf_counter() - started, 1.0)
