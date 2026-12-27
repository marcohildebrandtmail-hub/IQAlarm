"""Single-instance, UI-only setup with optional hashed disarm PIN."""

import hashlib
import hmac
import re
import secrets

from homeassistant import config_entries
from homeassistant.helpers import selector

from .compat import vol
from .const import DOMAIN, NAME

PIN_FIELD = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)


class IQAlarmConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def _hash(self, pin: str, salt: bytes) -> str:
        digest = await self.hass.async_add_executor_job(
            hashlib.pbkdf2_hmac, "sha256", pin.encode(), salt, 260000
        )
        return digest.hex()

    async def _pin_data(self, pin: str) -> dict:
        """Entry data for a PIN; raises ValueError unless it is empty or 4-12 digits."""
        if not pin:
            return {}
        if not re.fullmatch(r"[0-9]{4,12}", pin):
            raise ValueError("invalid_pin")
        salt = secrets.token_bytes(16)
        return {"pin_salt": salt.hex(), "pin_hash": await self._hash(pin, salt)}

    async def async_step_user(self, user_input=None):
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        errors = {}
        if user_input is not None:
            try:
                data = await self._pin_data(user_input.get("pin", ""))
            except ValueError:
                errors["pin"] = "invalid_pin"
            else:
                return self.async_create_entry(title=NAME, data=data)
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Optional("pin", default=""): PIN_FIELD}),
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input=None):
        """Change or remove the PIN without recreating the entry and its entities."""
        entry = self._get_reconfigure_entry()
        saved = entry.data.get("pin_hash")
        errors = {}
        if user_input is not None:
            current = user_input.get("current_pin", "")
            if saved and not hmac.compare_digest(
                await self._hash(current, bytes.fromhex(entry.data["pin_salt"])), saved
            ):
                errors["current_pin"] = "wrong_pin"
            else:
                try:
                    data = await self._pin_data(user_input.get("pin", ""))
                except ValueError:
                    errors["pin"] = "invalid_pin"
                else:
                    # The runtime reads the PIN from the entry, so an armed system
                    # keeps running without a reload.
                    self.hass.config_entries.async_update_entry(entry, data=data)
                    return self.async_abort(reason="reconfigure_successful")
        fields = {vol.Optional("pin", default=""): PIN_FIELD}
        if saved:
            fields = {vol.Required("current_pin"): PIN_FIELD, **fields}
        return self.async_show_form(
            step_id="reconfigure", data_schema=vol.Schema(fields), errors=errors
        )
