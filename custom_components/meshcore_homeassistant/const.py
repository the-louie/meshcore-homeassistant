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
CONF_BOOK = "book"  # the owner's node book on the command server (W-42), on by default
CONF_ASKED = "asked"  # {node key: unix time}: nodes asked with a new key, and silent since
CONF_OLD_KEYS = "old_keys"  # {public key: {"seed": ..., "nodes": [node keys still on it]}}

SOURCE_ALIVE = "alive"  # a node with Wi-Fi: its retained alive message on mcc/alive/<KEY>
SOURCE_ANNOUNCE = "announce"  # a node without Wi-Fi: its announce in the store, mcc/node/<KEY>

SIGNAL_NEW_NODE = f"{DOMAIN}_new_node_{{entry_id}}"
SIGNAL_BOOK_NODE = f"{DOMAIN}_book_node_{{entry_id}}"  # in the book, not heard yet
SIGNAL_NODE_UPDATED = f"{DOMAIN}_node_updated_{{entry_id}}_{{key}}"

KEEP_SECS = 30 * 24 * 3600  # the replaced key stays this long even with no node seen on it
OFFER_SECS = 3600  # a node drops an offered key it has not been addressed with after this long
