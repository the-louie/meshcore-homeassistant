# The reported name after a restart: test review

**Change.** A device shows the name the node reports. At a start of Home Assistant the owner's name from the node list was
put back on the device until the node was heard again. Now a device that has been heard keeps its name and its model text,
and the list's name is for a node not heard yet. The model text tells the two apart.

[QA Architect] **Review 1.** `python -m pytest -q`: 490 passed, 488 before. Five deliberate faults with `break-check.py`,
one missed: a newer version in the list, while the node is silent, could mark the device as never heard again, and the next
restart would then take the name.

[Senior Test Engineer] Added that assertion, with the reason in a comment. Five of five caught.

[QA Architect] **Review 2, by a reader who did not write it.** Twelve sequences run in a scratch file: first hearing, two
names in one burst, announce only, blank name, a label given while silent, removed and added by another tool, the list
switched off, two entries, a lost device, a name changed by hand. The rule held in all of them.

[QA Architect] **Verdict: approved.** 490 passed. Coverage of the integration 95 percent, `hub.py` 93 percent, branches
included (`--cov --cov-branch`).

**Accepted.** Two cases show the list's name until the node is heard: a device that beta.4 had already renamed (the
reported name is gone from the registry), and a device the owner removed and added again. The changelog names the first.
**Older fault, not from this change.** A list entry without a version blanks the firmware version of a silent device. It is a
row in the backlog.
