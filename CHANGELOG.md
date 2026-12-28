# Changelog

## Unreleased

- A silent node keeps the version it last reported, also after a restart when the node list has none.

## 0.3.0-beta.5

- Commands to a node without Wi-Fi: **Restart**, **Send advert**, **Read battery now** and `send_command` go through one of
  your own nodes with Wi-Fi that relays, and the answer comes back the same way. One press is one transmission; nothing is
  sent again by itself. The README has the details under "Nodes without Wi-Fi".
- The first start with the node list on no longer replaces the names you gave your nodes with the names the nodes give
  themselves, and neither does a node that is given a new name. A name that beta.4 already replaced has to be put back once, in mccontrol.
- A device shows the name the node reports, also after a restart of Home Assistant while the node is silent. Your own name from
  the node list is shown until the node has been heard. After the update from beta.4 a silent node can show the list's name
  until it is heard again.

## 0.3.0-beta.4

- The owner's node book (W-42): Home Assistant reads and writes the sealed node list on the
  command server as a full peer of mccontrol, on its exact `mcc/book/<ID>` only, and stays
  subscribed. A node in the book but not heard yet is a device (unavailable, with its name and
  version); a node removed in the book is hidden, also when its alive message opens; removing a
  device here writes a removal; `add_node` adds one by key. It writes the name, version and
  mesh-only state it learns from alive messages and announces, at most once a minute, never a
  name changed in Home Assistant. An option switches it off, which clears the server's copy.
- The spec is mccontrol-spec 52033ac (the book vectors; an invented name in a command example).
- The command table and deny list are mccontrol-spec 725ead0: lou-22's `region client-default` and `region beacon`,
  and MeshCore 1.19's read-only password on the deny list. The vectors stay at 52033ac.
- Devices are looked up the way Home Assistant 2027.8 requires, and their entry the way 2027.10 does.
- No file is read in Home Assistant's event loop any more (the warnings "Detected blocking call to import_module" at start-up
  and "to read_text" with the map).
- Deleting the integration removes its command counters too, and says so when a key backup file is still in `/config/www`.
- "No answer" within an hour of a key replacement says that the node probably has the new key already, and that it is
  found again at its next message.
- An entry in the node list that cannot be used (null, or text for a time) is skipped; the rest of the list is read.
- The Restart button no longer reports "no answer" when the node restarted before it could answer: its next message, with a
  higher boot number, counts as the answer.
- The relay mode is kept over a reload and a restart of Home Assistant, and is learnt from `get relay` and `set relay` sent
  with `send_command` too.
- The text about a replaced key says what to do when the download link answers 404.

## 0.3.0-beta.3

- The spec is mccontrol-spec 51a44e4: a whole `time <epoch>` (ten digits, at or after
  2025-01-01) now travels to lou-21 nodes, `filter` and its subcommands are admitted, and the
  command table knows the lou-21 settings (cutoff, watchdog, advert.spread/limit, clock.mesh,
  retx, filter).

## 0.3.0-beta.2

- The map card stayed grey after it was added to a dashboard: Home Assistant re-attaches a card
  when it leaves the editor, and the map removed on detach was not drawn again. It is now, and
  the map follows the card's size.

## 0.3.0-beta.1

- A map card, `custom:meshcore-map-card`, bundled with the integration and added to every
  dashboard by itself: your nodes as markers whose shape is their state (● ok, ▲ needs
  attention, ✕ refused, ○ not known), the area's other repeaters and the neighbour links, on
  OpenFreeMap in Home Assistant's light or dark theme. Selecting a node opens its details.
- Home Assistant fetches the positions from Beacon (beacon.meshcoresverige.se), at most once per
  region every 15 minutes, and serves them to the card over the websocket command
  `meshcore_homeassistant/map`. The regions come from the nodes' alive messages; an option adds
  IATA codes by hand.
- The options open on a menu: the battery type of a node, or the regions on the map card.
- The spec's area table (`areas.json`, mccontrol-spec 0f1b52d) is vendored with the other spec files.

## 0.2.0-beta.2

- A Send advert button (`advert`, admitted from lou-21; the node allows one remote advert per
  30 minutes and refuses more with its own reason, which the notification shows).
- The relay is a select, off / own / any, instead of an on/off switch. Refresh also reads
  `get relay`.
- The action `meshcore_homeassistant.replace_key`: a new command key, moved to every reachable
  node with Wi-Fi one at a time (rekey, a confirm signed by the new key, the new alive), stored
  in Home Assistant with the old key kept only for nodes that did not move, and handed over as
  an mccontrol key backup file through a download link that lasts 24 hours. The old key is
  kept 30 days even with no node seen on it, so a node not seen yet is not lost, and after that
  only while a node is seen on it; the result lists the nodes not seen yet.
- A Command key sensor per node: which key it is on.
- The vendored spec files are mccontrol-spec 0f1b52d.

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
