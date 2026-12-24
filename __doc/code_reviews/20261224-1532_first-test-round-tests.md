# Tests for the faults found in the first test round (0.3.0-beta.4)

Command: `.venv/bin/python -m pytest -q --cov=custom_components/meshcore_homeassistant --cov-branch`.

## [QA Architect] Initial review

305 tests passed in the first round, yet a real Home Assistant 2026.12.2 showed two faults.

| Finding | Severity | Suggested fix | Status |
|---|---|---|---|
| A file was read in the event loop at the first key, no test looked at when code is loaded | High | Load the module in a new process and see that the first key loads nothing more | Fixed |
| The call that ends in Home Assistant 2027.10 was only run on an older version | High | Play a device whose old field raises an error | Fixed |
| Deleting the integration was only tested for the node book | Medium | Check the counters, and that a key backup file is kept and mentioned | Fixed |

## [Senior Test Engineer] First round

Six tests added. The import test runs in its own process, because in the test process the code is already loaded and the test would
always pass.

## [QA Architect] Second review

The first import test also failed on the key backup file's code. That code always runs in an executor job, so it was taken out of the
test, and the reason is written there. Six changes were then broken one at a time, and each time exactly one test failed.

## [QA Architect] Final verdict

Approved. 311 tests pass, 94 % of lines and branches together (`__init__.py` 98 %, `control.py` 94 %, `hub.py` 92 %, `rekey.py` 95 %,
`keys.py` 95 %). The six new tests are three of a working path and three of an unwanted one.

Not measured: Home Assistant 2026.12 itself, since the test package here is 2026.2.3. The test Home Assistant repeats the two faults
with this version.
