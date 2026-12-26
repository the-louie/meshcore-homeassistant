# The owner's names at a first start: test review

**Change.** The name a node gives itself is written to the node list with the oldest time there is, so a name the owner
gave always wins. An owner's name without a date gets the oldest real date when it is read. A rename seen while Home
Assistant runs still gets through.

[QA Architect] **Review 1.** The fault was first shown by a red test: the alive message comes before the list, and the
node's own name won. Missing: a list that comes late, the times of the other fields, and a stale announce before an
alive message. Seven deliberate faults, two missed (the time of a rename, the time of the version).

[Senior Test Engineer] Added both assertions, the late list (after the wait, and after our own first write), and the
announce case. Seven of seven caught.

[QA Architect] **Review 2, by a reader who did not write it, three rounds.** Round 1: owner's names without a date lost,
a blank first name counted as a rename, and an old announce name was never corrected. Round 2: the echo of our own first
write still beat a name without a date. The design was changed, from an exception in the merge to a date given when a
list is read. Round 3: the promise holds, 20,000 random runs with two Home Assistants and two other tools, all settled.

[Senior Test Engineer] Added tests for names without a date (from the server, and kept here), the echo, blank names, a
value that is no name, and a rename that meets an older copy.

[QA Architect] **Verdict: approved.** `python -m pytest -q`: 473 passed, 459 before. Fifteen deliberate faults, all caught.
Coverage in percent: not measured, no coverage tool is installed; the faults cover each new line and condition.

**Accepted.** A node renamed while Home Assistant is offline and then named by the owner: the rename wins at the next
connection. A name given by a tool whose clock is before September 2001 counts as the node's own. Two different names
without a date for one node: the first one read wins. A name without a date that another tool has never sent can still
lose in that tool.
