"""The parts of mccontrol this integration needs to read an owner's nodes, and nothing else.

Vendored from mccontrol-cli (github.com/sweden-mesh/mccontrol-cli, commit bfb1491):
`mccontrol/envelope.py`, `mccontrol/mcc3.py`, `mccontrol/keyfile.py`, `mccontrol/token.py`,
cut down to opening. Nothing here seals a command, signs one or sends anything. The wire
format is mccontrol-spec's (`docs/protocol.md` sections 12.1 to 12.8); `tests/test_vectors.py`
pins these functions to the spec's vectors (v0.6.1), as mccontrol-cli pins its own copy.
"""
