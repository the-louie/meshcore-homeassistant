# meshcore-homeassistant

A Home Assistant integration that shows the battery and state of your own MeshCore
repeaters running the lou firmware (MeshCore-lou, lou-20 and later).

Each of your nodes becomes a device in Home Assistant, with:

| Entity | Notes |
|---|---|
| Battery voltage | Volts. Only nodes without Wi-Fi report it (in their announce); a node with Wi-Fi shows unknown |
| Battery | Percent, estimated from the voltage. Li-ion by default; LiFePO4 or none per node in the options |
| Uptime | At the time of the node's last message |
| Firmware | The version the node reports |
| Last heard | When the node's last message was sent (its own clock) or caught (the command server's clock) |
| Heard by Observer, SNR at the Observer, Hops to the Observer | Nodes without Wi-Fi only: the Observer that caught the announce |
| Clock set | Whether the node's clock is set |

A node with Wi-Fi sends a sealed alive message about every 15 minutes. A node without Wi-Fi
(lou-21 and later) announces itself over the mesh every 12 to 23 hours; any lou-21 Observer
that hears it hands it to the command server. The integration reads both from the command
broker (`mqtt-meshcore.louie.se`, port 8883) and opens only those sealed to your key.
Nodes found later appear by themselves. Disable a device you do not want to see.

## It only reads

The integration never sends a command, never transmits on the mesh and never relays. It
subscribes to the broker and publishes nothing. It logs in with a throwaway key drawn at
random, not with your key, so the broker does not learn who you are.

## Your key in Home Assistant

Setup asks for the key backup file you saved from mccontrol and its passphrase. Home
Assistant then keeps the opened key in its configuration. **Anyone who gets a Home Assistant
backup, or its configuration folder, gets a key that can command your nodes.** Keep your
backups as safe as you keep the key file.

## Install

The integration is installed through [HACS](https://hacs.xyz) as a custom repository:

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
nodes**, **Configure**, pick the node, then the battery type.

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

No test touches the network. The code that opens the sealed messages is a copy of the parts
of [mccontrol-cli](https://github.com/sweden-mesh/mccontrol-cli) that read, under
`custom_components/meshcore_homeassistant/lou/`, and `tests/test_vectors.py` pins it to the
vectors of [mccontrol-spec](https://github.com/sweden-mesh/mccontrol-spec) (copied to
`tests/vectors/`).

## License

MIT
