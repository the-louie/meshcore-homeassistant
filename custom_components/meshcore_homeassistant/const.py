"""Constants for meshcore-homeassistant."""

DOMAIN = "meshcore_homeassistant"

BROKER_HOST = "mqtt-meshcore.louie.se"
BROKER_PORT = 8883

CONF_SEED = "seed"
CONF_PUBLIC_KEY = "public_key"
CONF_KEY_FILE = "key_file"
CONF_PASSPHRASE = "passphrase"
CONF_CHEMISTRY = "chemistry"
CONF_NODE = "node"
CONF_MAP_REGIONS = "map_regions"  # IATA codes the map card fetches besides the nodes' own
CONF_OLD_KEYS = "old_keys"  # {public key: {"seed": ..., "nodes": [node keys still on it]}}

SOURCE_ALIVE = "alive"  # a node with Wi-Fi: its retained alive message on mcc/alive/<KEY>
SOURCE_ANNOUNCE = "announce"  # a node without Wi-Fi: its announce in the store, mcc/node/<KEY>

SIGNAL_NEW_NODE = f"{DOMAIN}_new_node_{{entry_id}}"
SIGNAL_NODE_UPDATED = f"{DOMAIN}_node_updated_{{entry_id}}_{{key}}"
