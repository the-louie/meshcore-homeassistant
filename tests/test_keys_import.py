"""The key code and the area table are loaded with the module, never at the first use: Home Assistant imports an
integration outside its event loop, and warns by name about a file read inside it. The key backup
file's code (keyfile) is not in the check: it always runs in an executor job."""

import subprocess
import sys

CHECK = """
import sys
from custom_components.meshcore_homeassistant import beacon_map
from custom_components.meshcore_homeassistant.lou import book, keys, mcc3, token
before = set(sys.modules)
opened = []
sys.addaudithook(lambda event, args: opened.append(str(args[0])) if event == "open" else None)
seed = "11" * 32
mcc3.Opener(seed)
keys.shared_secret(seed, keys.public_key_hex("22" * 32))
token.make(token.new_login_seed(), "broker.example")
assert beacon_map.iatas_for_region("se-jkp") == ["JKG"]
if opened:
    sys.exit("read at the first use: " + ", ".join(opened))
late = sorted(m for m in set(sys.modules) - before if m.startswith(("Crypto", "custom_components")))
sys.exit("loaded at the first key: " + ", ".join(late) if late else 0)
"""


def test_nothing_is_loaded_at_the_first_use():
    done = subprocess.run([sys.executable, "-c", CHECK], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
