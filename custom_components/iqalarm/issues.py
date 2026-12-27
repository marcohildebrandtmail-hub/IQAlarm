"""Repair issues for faults a user must know about but cannot see in an entity."""

from .const import DOMAIN


def set_issue(hass, key: str, active: bool) -> None:
    """Show or withdraw one repair issue; both directions are idempotent."""
    from homeassistant.helpers import issue_registry

    if active:
        issue_registry.async_create_issue(
            hass,
            DOMAIN,
            key,
            is_fixable=False,
            severity=issue_registry.IssueSeverity.ERROR,
            translation_key=key,
        )
    else:
        issue_registry.async_delete_issue(hass, DOMAIN, key)
