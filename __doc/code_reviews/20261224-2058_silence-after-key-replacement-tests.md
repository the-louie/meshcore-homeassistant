# Silence after a key replacement: test review

**Change.** When a node does not answer within an hour of a key replacement, and has sent nothing since, the result says
that it probably has the new key already and is found again at its next message.

[QA Architect] **Review 1.** The existing test of a lost answer checked the replacement's own text only. Missing: the hour's
edges, a node heard after the replacement, a node that has moved, and a node with no clock.

[Senior Test Engineer] Added seven table cases (three where the text is said, four where it is not), a test for a node
without a clock and an unknown node, and the state after a restart in the lost answer's test.

[QA Architect] **Review 2.** A node that moves and then goes silent got the text wrongly, because its last message is older
than the end of the replacement. The code was corrected: a key that was only offered is marked as such, and saved.
Ten deliberate faults: nine were caught, the tenth (the mark is lost when an offer is restored at the start) was not.

[Senior Test Engineer] Added the assertion for the tenth, which now fails with the fault in place.

[QA Architect] **Verdict: approved.** Command: `python -m pytest -q`, run in two halves, 353 passed. All new lines run in
`tests/test_control.py` and `tests/test_rekey.py`. Not tested: a real node that takes a key and loses its answer.
