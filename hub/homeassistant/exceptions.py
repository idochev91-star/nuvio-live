"""Stand-in so the HA integration client runs outside Home Assistant."""


class HomeAssistantError(Exception):
    """Base error (matches the HA class name api.py expects)."""
