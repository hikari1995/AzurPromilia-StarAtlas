"""Account preference for passive status chrome. Navigation stays independent."""
from ..feature_modules import is_enabled


def should_hide_passive_hud(db) -> bool:
    return bool(getattr(db, "quiet_hud_enabled", False) and is_enabled("quiet_hud"))
