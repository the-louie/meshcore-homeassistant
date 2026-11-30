# Changelog

## 0.2.0-beta.1

Remote control of your nodes with Wi-Fi. The integration is no longer read-only: it uses
your key to sign and seal the commands you send.

- Per node with Wi-Fi: buttons Reboot, Read battery now and Refresh; a Relay switch
  (`set relay own` / `set relay off`, its state from the node's alive message).
- Diagnostic sensors filled by Refresh: neighbours, noise floor, packets sent and received,
  receive errors, airtime sending and receiving.
- A Last command sensor: the command and whether it was answered, refused (with the reason)
  or got no answer after 20 seconds; its history is the command log.
- A notification when a button press or the switch is refused or unanswered.
- The action `meshcore_homeassistant.send_command` (a device or a node key, and the command
  text), which returns the node's answer or the refusal.
- Every command is checked against the control plane's deny list (from mccontrol-spec 848e8b3)
  before it is sealed; a denied command is never sent. No limit of the integration's own: the
  node's 50 commands an hour applies.
- The counter is mccontrol's: the time in seconds or one more than the highest known (stored
  in Home Assistant, or read from the node's alive message), so mccontrol and Home Assistant can
  command the same node.
- Nodes without Wi-Fi keep sensors only.
- A node with Wi-Fi on lou-21 or later shows its battery from its alive message (byte 31, L21-I7).
- The vendored spec files (vectors and data) are mccontrol-spec 848e8b3.

## 0.1.0-beta.1

First release: a read-only view of each owned node's battery and state, from the sealed
alive messages and the shared node store.
