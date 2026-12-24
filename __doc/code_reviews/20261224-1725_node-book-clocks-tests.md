# Test review: the node book when two writers' clocks differ

2026-12-24, 17:25. Code: meshcore-homeassistant aa09239, mccontrol-cli 1a0e582, mccontrol-web ee8add9.
The three programs share one node list, "the book". Each merges what the others wrote.

## [QA Architect] First review

All tests passed, but four things were not proven:

| Issue | Severity | Suggested fix | Status |
|---|---|---|---|
| "Told once" about a book that is too big made only one try | Medium | Try twice, and check that both use the same message id | Fixed |
| Home Assistant had no test that a removal survives an older book | Medium | Put the old book back after a removal | Fixed |
| The minute between writes was not tested at its limits, in any program | Medium | 1 s ahead, 0, 59 and 60 s | Fixed |
| The terminal tool's 5 minutes between reads was not tested at its limits | Low | 1 s ahead, 0, 300 and 301 s | Fixed |

## [Senior Test Engineer] First round

Limits are tested on both sides, because a "<" that becomes a "<=" is only seen exactly at the limit.

## [QA Architect] Second review

Coverage of `book_flush` showed two untested paths: a write the server does not take, and a write before the server's
book is read. Both got a test. The first version of the retry test failed on unbroken code, so the results of the
deliberate breaks made then were thrown away and made again. That showed that the retry test passed without the retry:
a timer from before did the work. The test now starts with no timer.

## [QA Architect] Verdict: approved

- Deliberate breaks: 15 of 15 caught (7 Home Assistant, 5 terminal tool, 3 web).
- Home Assistant: `pytest`, 334 pass before the last test change, which touched only `tests/test_book.py` (30 pass after it).
- Terminal tool: `pytest tests/test_book_sync.py`, 22 pass. Coverage not measured, the tool is not installed; judged by the breaks.
- Web: `node --test test/book-sync.test.js`, 12 pass, 98 % of the lines in `sync.js`. The lines left handle a book that is too
  big and two things this change did not touch.
- Every changed line in `hub.py` is run. The file as a whole is at 77 %, the rest is code outside this change.
- Not tried: two live programs with different clocks against the real server.
