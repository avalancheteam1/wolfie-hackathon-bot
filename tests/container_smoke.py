"""CI runs this inside the image without network: python - <nokey|key|rejected> < this file."""

import sys
from pathlib import Path

from wolfie.__main__ import doctor
from wolfie.wallet import EvalancheWallet, WalletError, valid_address

mode = sys.argv[1]
home = Path.cwd()  # /app in the image
report = doctor(home)
if not (report['node_present'] and report['evalanche_helper_present']):
    sys.exit('Node or the wallet helper is missing from the image')
if report['wallet_key_file_configured'] != (mode != 'nokey'):
    sys.exit('Unexpected signer configuration')
try:
    # Offline. Also proves the locked packages load under the compose restrictions.
    result = EvalancheWallet(home).address()
except WalletError as exc:
    if mode == 'key' or exc.code != 'wallet_unavailable':
        sys.exit(f'Helper failed: {exc.code}')
    print(f'{mode}: wallet_unavailable')
else:
    if mode != 'key' or not valid_address(result['address']):
        sys.exit('The helper must not have a signer here')
    print('key: address derived')
