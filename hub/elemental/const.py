"""Elemental TV integration."""
DOMAIN = "elemental_tv"

MANUFACTURER = "MediaHub / Elemental"

CONF_HOST = "host"
CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_CHANNEL_SENSOR_LIMIT = "channel_sensor_limit"
CONF_COUNTRY = "country"
CONF_FETCH_GUIDE = "fetch_guide"
CONF_UPDATE_INTERVAL = "update_interval_minutes"
CONF_PLAYER_ENTITIES = "player_entities"
DEFAULT_UPDATE_MINUTES = 5


def effective_setting(entry, key, default):
    """Read a tunable, preferring options over the original config data."""
    options = getattr(entry, "options", None) or {}
    if key in options:
        return options[key]
    data = getattr(entry, "data", None) or {}
    if key in data:
        return data[key]
    return default

DEFAULT_HOST = "https://play.elemental.tv"
DEFAULT_API_PREFIX = "/v1"
DEFAULT_CHANNEL_SENSOR_LIMIT = 12
DEFAULT_UPDATE_SECONDS = 5 * 60
DEFAULT_TIMEOUT = 20

USER_AGENT = "MediaHub/6.0.3 (NAS hub)"

# Observed server behaviour: `begin` older than this is silently clamped to
# (now - ceiling) instead of erroring, which would play the wrong programme.
TIMESHIFT_CEILING_SECONDS = 12 * 3600

# Measured: a bounded request (begin+end) returns at most this much media and is
# honoured for arbitrary history, unlike a bare begin.
MAX_WINDOW_SECONDS = 720 * 60

# Measured: `begin=now` returns HTTP 200 with a master whose variant playlist
# contains no segments at all, so live anchors a little in the past.
LIVE_EDGE_SECONDS = 120

ATTR_TITLE = "title"
ATTR_NEXT_TITLE = "next_title"

# API error subcodes worth surfacing distinctly
SUBCODE_ACCESS_DENIED = 200004
SUBCODE_BAD_CREDENTIALS = 200036
# Playlists: requested `begin` lies outside the retained window.
SUBCODE_BEGIN_OUT_OF_RANGE = 300002
# Channels: the id passed to playlists/ is not a channel id.
SUBCODE_NO_SUCH_CHANNEL = 100001
