# Closing review of 0.3.0-beta.4 (9c0ffb7..a846531)

One fresh reviewer read every changed function and what it calls, with ten demonstrations in a played Home Assistant.

| Issue | Severity | Description | Fix | Status |
|---|---|---|---|---|
| `replace_key`, a lost answer | High, old | The only or first node took the new key, its answer was lost, and the new key was thrown away. Nobody could command the node again without a cable | The new key is kept beside the old one before any node is asked, and dropped only when no node can have it. An alive message under it counts as moved | Fixed |
| `replace_key`, a full disk or a stop halfway | High, old | The backup file was written last, so a failure lost the key of the nodes that had moved | The file is written first, and no node is asked if that fails | Fixed |
| Key backup file | Medium, old | A restart, which our own text advises on a 404, dropped the timer that deletes the file after 24 hours | Looked for every hour too | Fixed |
| Two writers whose clocks differ | Medium, old | A book with a lower counter is refused here, and later overwritten on the server | Backlog, W-83: the shared format says so, mccontrol must follow | Open |
| Hourly book check | Low, old | Ran in a worker thread | A callback | Fixed |
| `reboot` | Low, new | A false "no answer" while the node starts, after a reload, and from the action | Judged in `send`, recorded once, silent when the hub was stopped | Fixed |
| Relay mode | Low, partly new | `any` was shown after the relay had been off and set to `own` elsewhere | Forgotten when the node says that the relay is off | Fixed |
| A clock that starts hours behind | Low, old | The node book waits as long | Backlog, W-83 | Open |
| Text at removal | Low, new | "The integration is deleted", also with a second entry left | "This entry" | Fixed |

## Tests

**[QA Architect] First review.** The lost answer was tested for the second node only, never for the first, where the key was thrown away.
Nothing tested a disk that is full, a restart between the replacement and the deletion, or `reboot` from the action.

**[Senior Test Engineer] First round.** Seven new tests, and one old test that described the wrong outcome was corrected.

**[QA Architect] Second review and verdict.** Eleven changes were undone one at a time, a test failed each time. 324 tests pass. Coverage was
not measured, the branch where the new key was offered but the connection was gone before the confirm has no test. Not tried with a real
node: a lost answer. The fixes have not been read by a new reviewer.
