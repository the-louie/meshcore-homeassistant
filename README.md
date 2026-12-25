# meshcore-homeassistant

A Home Assistant integration that shows the battery and state of your own MeshCore
repeaters running the lou firmware (MeshCore-lou, lou-20 and later), and lets you command
those with Wi-Fi.

Each of your nodes becomes a device in Home Assistant, with:

| Entity | Notes |
|---|---|
| Battery voltage | Volts. Nodes without Wi-Fi report it in their announce, nodes with Wi-Fi in their alive message from lou-21 (older ones after **Read battery now** or **Refresh**) |
| Battery | Percent, estimated from the voltage. Li-ion by default; LiFePO4 or none per node in the options |
| Uptime | At the time of the node's last message |
| Firmware | The version the node reports |
| Last heard | When the node's last message was sent (its own clock) or caught (the command server's clock) |
| Heard by Observer, SNR at the Observer, Hops to the Observer | Nodes without Wi-Fi only: the Observer that caught the announce |
| Clock set | Whether the node's clock is set |

A node with Wi-Fi also has:

| Entity | Notes |
|---|---|
| Restart (button) | Sends `reboot`. A node without Wi-Fi usually restarts before it answers, so "no answer" is normal there |
| Send advert (button) | Sends `advert` (lou-21 and later). The node sends at most one remote advert per 30 minutes and refuses more, saying when the next may go; a lou-20 node refuses it as not allowed |
| Read battery now (button) | Sends `get sensors` and fills Battery voltage |
| Refresh (button) | Sends `get stats`, `neighbors` and `get relay`, and fills the sensors below and the relay mode |
| Relay (select) | Off, own (relays your own commands only) or any (anyone's, lou-21): sends `set relay off`, `own` or `any`. The node's alive message says whether it relays; which of own and any comes from the last answer that said so (a change from here, or Refresh). A lou-20 node knows no any |
| Command key | Diagnostic: the first 8 characters of the key the node is on, and whether that is the key in use |
| Neighbours, Noise floor, Packets sent, Packets received, Receive errors, Airtime sending, Airtime receiving | Diagnostic; unknown until the first Refresh. The neighbour list is the newest part only: the node cuts it at about 134 characters |
| Last command | The last command and what became of it: answered, refused (with the reason), or no answer after 20 seconds. Its attributes hold the reply; its history is the command log |

A button press or a relay change that is refused or gets no answer also makes a notification,
with the node's own words when it gave any.
No answer is not a refusal: the node may still have run the command. Within an hour of a key
replacement the text also says when the node probably has the new key already.

A node without Wi-Fi has **Restart**, **Send advert**, **Read battery now** and **Last command** too. They need one
of your nodes with Wi-Fi as a relay, see [Nodes without Wi-Fi](#nodes-without-wi-fi).

A node with Wi-Fi sends a sealed alive message about every 15 minutes. A node without Wi-Fi
(lou-21 and later) announces itself over the mesh every 12 to 23 hours; any lou-21 Observer
that hears it hands it to the command server. The integration reads both from the command
broker (`mqtt-meshcore.louie.se`, port 8883) and opens only those sealed to your key.
Nodes found later appear by themselves. Disable a device you do not want to see.

## Commanding your nodes

From version 0.2.0 the integration uses your key to command your nodes. It sends a
command only when you press a button, change the relay or run one of the actions
`meshcore_homeassistant.send_command` and `meshcore_homeassistant.replace_key`, never by itself. Each command goes to one node, over
the broker, the way mccontrol sends it: signed with your key and sealed so that only that node
can read it, and the answer sealed back to you. The broker sees neither the command nor the
answer. The integration logs in with a throwaway key drawn at random, not with your key, so
the broker does not learn who you are.

### Nodes without Wi-Fi

A command to a node without Wi-Fi goes through one of your own nodes with Wi-Fi, which sends it over the mesh and
returns the answer. The relay cannot read either of them. It must have been heard in the last 40 minutes, with its
**Relay** set to own or any. The integration takes the node that heard the other one itself, else the one heard last.

- One press is one transmission over the mesh, and one for the answer. A node further away than the relay's own
  neighbours gets a flood within the relay's home region the first time; after an answer the way is known.
- Nothing is sent again by itself. Without an answer in two minutes, press again: the next try goes the other way
  (a flood after a direct one).
- One command at a time through each relay: a second press while the first waits is refused.
- The relay limits what it sends, and says so when it has used its airtime for now.
- A command is at most 57 bytes. There is no **Refresh**: it is three commands. Use `send_command` for the one you need.

### What is denied

Before anything is sent the command is checked against the control plane's deny list (the
same list mccontrol uses, from mccontrol-spec, and the one the node itself enforces). A denied
command is refused in Home Assistant and never leaves it:

- identity and keys: `set prv.key`, `set public.key`, `get prv.key`, the plane's own settings
  (`set cmd ...`, `get cmd.pubkey`)
- credentials and ownership: passwords, `wifi.pwd`, `wifi.ssid`, `guest.password`,
  `alert.psk`, `bridge.secret`, `snmp.community`, `mqtt.email`, `mqtt.owner`, `owner.info`,
  TLS material, a broker slot's password, token or username
- destructive: `erase`, `start ...`, `poweroff`, `shutdown`, `set bootloader.ver`
- position and role: `set`/`get lat`, `lon`, `set role`, `set repeat`
- the radio: `set freq`, `set radio...`, `set tx`, `set extra.sf`, `set dutycycle`, `tempradio`
- transmissions: `alert ...`, `set advert.interval`, `set flood.advert.interval` (`advert` and
  `advert.zerohop` themselves are admitted from lou-21, one per 30 minutes on the node)
- the clock step `time <epoch>`, and the serial-only `log` and `stats-...`

Anything that is not a command the plane admits (it must begin with `set`, `get`, `region`,
`trigger test`, `trigger private`, `neighbor.remove`, `sensor`, `gps`, `powersaving`,
`clock`, `rekey`, or be one of `ver`, `reboot`, `clkreboot`, `neighbors`, `board`, `memory`,
`clear stats`, `ota check`, `ota update`, `cmd ping`, `advert`, `advert.zerohop`) is refused the
same way. `rekey` is admitted, but send it with `replace_key` (below), not by hand: a key
replaced by hand is one Home Assistant does not have.

There is no limit in the integration itself. The node takes at most 50 commands an hour and
answers `rate-limited` above that, so an automation that runs too often is refused by the node.

### The action

```yaml
action: meshcore_homeassistant.send_command
data:
  device_id: <the node's device>   # or node: <its 64 hex public key>
  command: get stats
response_variable: answer
```

The response holds `outcome` (`answered`, `refused` or `no_answer`), `reply` (the node's
answer), `code` and `code_name` (the node's result code), `reason` (why it was refused),
`relay` (the node it was sent through, for a node without Wi-Fi),
`sent`, `command`, `node` and `time`.

### Using mccontrol beside Home Assistant

A node accepts a command only with a counter higher than the last one it took. Like
mccontrol, the integration uses the time in seconds, or one more than the highest counter it
knows of (its own last one, kept in Home Assistant's storage, or the one in the node's alive
message), whichever is higher. mccontrol and Home Assistant can therefore both command the same
node. If one is refused with `replay`, send it again a second later.

### Replacing the key

```yaml
action: meshcore_homeassistant.replace_key
data:
  passphrase: <a passphrase for the new key's backup file>
response_variable: result
```

This makes a new command key in Home Assistant and moves your nodes with Wi-Fi to it, one at
a time: `rekey` signed by the key the node is on, then `ver` signed by the new key, whose answer
must open under the new key, then the node's next alive message under the new key. If the
first node does not move, nothing more is tried and nothing changes. A node that takes the
offer but never hears the new key stays on its old key, and the offer lapses after 60 minutes.
If a node may have taken the new key without telling, Home Assistant keeps both keys and follows
the node to the one it is on; the response then has `new_key_kept`, and the notification has the
new key's backup file.

Afterwards Home Assistant uses the new key. It keeps the old key for the nodes still on it
(nodes without Wi-Fi, which this version cannot reach, nodes that failed, and nodes not seen
yet) for 30 days, and after that drops it only if no node has been seen on it. The response lists each node as moved, not reachable, failed (with the
reason) or not tried.

The new key is offered as an mccontrol key backup file, sealed with the passphrase you gave,
through a download link in a notification. The file sits under `/config/www` with a random name
and is deleted after 24 hours. If the link answers 404, restart Home Assistant once: it serves that
folder only if the folder was there when it started. **Import it into mccontrol (`mccontrol key import FILE`, or the
web app's Key page): mccontrol cannot command the nodes that moved until it has it.** A node
Home Assistant has not seen when the action runs is not moved; it stays on the old key, which
still opens its messages when they come.

## Your key in Home Assistant

Setup asks for the key backup file you saved from mccontrol and its passphrase. Home
Assistant then keeps the opened key in its configuration, and uses it to sign the commands you
send. **Anyone who gets a Home Assistant backup, or its configuration folder, gets a key that
can command your nodes**, with everything the deny list lets through. Keep your backups as
safe as you keep the key file.

## Install

**Home Assistant 2026.11 and newer** has a [Marketplace](https://www.home-assistant.io/integrations/marketplace/)
of its own. It needs a GitHub account connected, and an administrator:

1. Go to **Settings**, **Marketplace**. The first time, read the warning and accept it.
2. Choose **Add from link** (top right), paste `https://github.com/the-louie/meshcore-homeassistant` and select
   **Add**. If it asks for a type, choose **Integration**.
3. Open the integration's page (tab **Browse**, group **New**, click its name), select **Install**, check the version and select **Install** again. To get a beta,
   first open the three-dot menu on that page (not the one in the list), select **Include pre-releases** and then
   **Include**.
4. Restart Home Assistant.

If you installed it with HACS before, the Marketplace takes it over by itself.

**Home Assistant 2026.10 and older** uses [HACS](https://hacs.xyz):

1. In Home Assistant, open **HACS**.
2. Open the menu (three dots, top right) and choose **Custom repositories**.
3. Paste `https://github.com/the-louie/meshcore-homeassistant`, choose the type
   **Integration** and select **Add**.
4. Find **meshcore-homeassistant** in HACS and download it. To get a beta, turn on
   **Show beta versions** for it first.
5. Restart Home Assistant.

## Set up

1. Go to **Settings**, **Devices & services**, **Add integration**, and pick
   **meshcore-homeassistant**.
2. Upload your key backup file (the `.json` file mccontrol saved; a file with only the 64 hex
   characters of the key also works) and type its passphrase.
3. Your nodes appear as their messages are read: nodes with Wi-Fi within seconds, nodes without
   Wi-Fi as soon as the command server holds an announce from them.

To change the battery type of a node: **Settings**, **Devices & services**, **MeshCore lou
nodes**, **Configure**, **Battery type of a node**, pick the node, then the battery type.

## The map card

The integration brings its own dashboard card, `custom:meshcore-map-card`, so there is nothing
more to install. It shows your nodes on a map, the area's other repeaters as small dim dots
and your nodes' neighbour links as faint lines, framed on your nodes. A node's marker shape is
its state:

- ● ok
- ▲ needs attention: not heard for 24 hours (48 for a node without Wi-Fi), battery under
  3.5 V, or no answer to its last command
- ✕ the node refused its last command
- ○ not known yet: nothing heard from it

Select a node to open its details. The map follows Home Assistant's light or dark theme.

To add it: edit a dashboard, **Add card**, and pick **MeshCore map** (or search for it). In
YAML:

```yaml
type: custom:meshcore-map-card
title: My nodes     # optional
height: 400         # optional, the map's height in pixels (default 300)
```

Positions and neighbours come from Beacon at
[beacon.meshcoresverige.se](https://beacon.meshcoresverige.se). Home Assistant fetches them,
once every 15 minutes for each region your nodes are in, and the card reads them from Home
Assistant. Your browser fetches only the map tiles, from
[OpenFreeMap](https://openfreemap.org/). A node appears on the map once Beacon knows its
position, that is once it has sent an advert with a position that an Observer heard. When
Beacon cannot be reached, the card says the positions are not available.

The regions are found from your nodes: a node with Wi-Fi names its region in its alive
message, and a node without Wi-Fi takes the region of your node that heard it. If all your
nodes are without Wi-Fi, or the map is missing a region, add its IATA code under
**Settings**, **Devices & services**, **MeshCore lou nodes**, **Configure**, **Regions on the
map card** (for example `JKG, LPI`).

## Battery percentage

The percentage is estimated from one cell's voltage with a discharge curve:

- **Li-ion** (default): 4.20 V full, 3.30 V empty, a typical NMC/NCA curve.
- **LiFePO4**: 3.40 V full, 2.50 V empty. The curve is flat between about 90 % and 20 %, so the
  percentage there is only a rough guide.
- **None**: no percentage entity; the voltage stays.

A reading is as old as the message it came in, which for a node without Wi-Fi can be up to a
day.

## Development

```sh
python3.13 -m venv .venv
.venv/bin/pip install -r requirements_test.txt
.venv/bin/python -m pytest
```

No test touches the network or sends a real command; the node is played in the tests with the
spec's test keys. The code that opens the sealed messages and seals a command is a copy of
the parts of [mccontrol-cli](https://github.com/sweden-mesh/mccontrol-cli) it needs, under
`custom_components/meshcore_homeassistant/lou/`, and `tests/test_vectors.py` pins it to the
vectors of [mccontrol-spec](https://github.com/sweden-mesh/mccontrol-spec) (copied to
`tests/vectors/`). The deny list, the command table and the result texts are the spec's data
files, copied to `lou/spec/` and pinned by `tests/test_denylist.py`; the area table there
turns a region into IATA codes for the map.

The map card is plain JavaScript in `custom_components/meshcore_homeassistant/frontend/`, with
MapLibre GL vendored from mccontrol-web unchanged (pinned by `tests/test_map.py`). The Beacon
tests read a saved answer, `tests/fixtures/beacon-nodes-jkg.json`. To render the card in
headless Chrome, light and dark, at 390 and 1280 px, with a fake Home Assistant and no network:

```sh
npm install -g puppeteer   # once; it can use the installed Chrome
node tests/frontend/render.mjs [a folder for screenshots]
```

## License

MIT
