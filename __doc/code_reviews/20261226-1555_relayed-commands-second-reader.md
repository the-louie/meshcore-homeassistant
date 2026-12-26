# Commands through a relay, read by somebody who did not write them

Read: everything in `custom_components` since 0.3.0-beta.4, against eight promises (one press is one transmission, "not sent" only when certain, the right answer to the right command, nothing left behind, counters only rise, nodes with Wi-Fi as before, no secrets out, the owner's names kept).

| Issue | Severity | Description | Status |
| --- | --- | --- | --- |
| A node without Wi-Fi chosen as relay | Important | After `set relay own` or `get relay` was sent to it, it counted as a relay, and the next command waited 135 s for nothing | Fixed, only a node with alive messages is chosen |
| A counter used twice | Minor | Two first commands at once each read the stored counters, the second reading dropped the first count | Fixed |
| An old name back on a removed node | Minor | A late, older message counted as a rename | Fixed, as for listed nodes |
| A refusal to a second copy | Minor | The firmware takes the counter before every check but off, clock unset and expired. Those three need a second delivery and a relay switched off, just started, or with its clock ahead | Left, rare |
| Reload while a command waits | Minor | A late "no answer" from the unloaded hub, what it says is still true | Left |

**[QA Architect]** First review: the list above, with the faults shown by running them. **[Senior Test Engineer]** Four tests added: two cases for the relay choice, and one test for each of the other two fixes. **[QA Architect]** Second review by the same reader: the fixes hold. One remark was not followed: a removed node that is erased starts its boot count again and is not followed until Home Assistant restarts. To keep its old message instead would make the next ordinary message look like a rename.

Tests: 477 passed (473 before). Three faults put back in a copy, 3 of 3 caught. Coverage not measured, each new condition has a test on both sides.

**Verdict:** approved after two cycles.
