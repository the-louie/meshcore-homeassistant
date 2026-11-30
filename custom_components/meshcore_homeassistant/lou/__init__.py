"""The parts of mccontrol this integration needs to read an owner's nodes and command them.

Vendored from mccontrol-cli (github.com/sweden-mesh/mccontrol-cli, commit bfb1491):
`mccontrol/envelope.py`, `mccontrol/mcc3.py`, `mccontrol/keyfile.py`, `mccontrol/token.py`,
`mccontrol/denylist.py`, `mccontrol/commands.py`, `mccontrol/nodestats.py`, cut down to
opening what a node seals to its owner and sealing a command to one node on the MQTT road.
The wire format is mccontrol-spec's (`docs/protocol.md` sections 12.1 to 12.8,
`docs/wire-format-mcc3.md`); `tests/test_vectors.py` pins these functions to the spec's
vectors (0f1b52d), as mccontrol-cli pins its own copy. The deny list, the command table and
the result texts are the spec's own data files, in `spec/`, read as they are. `book.py` (the
owner's node book) is mccontrol-cli's at 6eecfaf, pinned to the spec's `book` vectors (52033ac).
"""
