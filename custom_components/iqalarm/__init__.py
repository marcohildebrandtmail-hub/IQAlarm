"""IQAlarm: locally evaluated, spatially correlated multi-stage security."""

import json
import logging
import re
import shutil
from functools import partial
from pathlib import Path

from aiohttp import web
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.http import KEY_HASS
from homeassistant.helpers.service import async_register_admin_service

from .compat import vol
from .config_backup import IQAlarmBackupView
from .const import DOMAIN, PLATFORMS, VERSION
from .entity import invalid_request
from .external_monitor import sign_off
from .floorplans import IQAlarmFloorPlanUploadView, IQAlarmFloorPlanView
from .issues import set_issue
from .runtime import IQAlarmRuntime
from .store import IQAlarmStore
from .websocket_api import register, runtime

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


class IQAlarmMediaView(HomeAssistantView):
    """Authenticated camera attachments, never publicly exposed under /local."""

    url = "/api/iqalarm/media/{filename}"
    name = "api:iqalarm:media"
    requires_auth = True

    async def get(self, request: web.Request, filename: str) -> web.StreamResponse:
        if not re.fullmatch(r"\d+_[a-f0-9]{20}\.(jpg|mp4)", filename):
            raise web.HTTPNotFound()
        hass = request.app[KEY_HASS]
        instance = hass.data.get(DOMAIN, {}).get("runtime")
        if instance is None:
            raise web.HTTPNotFound()
        path = instance.dispatcher.media_dir / filename
        if not await hass.async_add_executor_job(path.is_file):
            raise web.HTTPNotFound()
        user = request["hass_user"]
        if not user.is_admin:
            try:
                metadata = json.loads(
                    await hass.async_add_executor_job(path.with_name(filename + ".json").read_text)
                )
            except (OSError, ValueError):
                raise web.HTTPForbidden() from None
            camera = metadata.get("camera_entity_id")
            if (
                not isinstance(camera, str)
                or not camera.startswith("camera.")
                or not user.permissions.check_entity(camera, POLICY_READ)
            ):
                raise web.HTTPForbidden()
        return web.FileResponse(
            path,
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    hass.data.setdefault(DOMAIN, {})
    async_register_admin_service(
        hass,
        DOMAIN,
        "arm_profile",
        partial(_arm_profile, hass),
        schema=vol.Schema({vol.Required("profile_id"): str}),
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "set_mode",
        partial(_set_mode, hass),
        schema=vol.Schema(
            {
                vol.Required("mode"): str,
                vol.Optional("code"): str,
            }
        ),
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "clear_quarantine",
        partial(_clear_quarantine, hass),
        schema=vol.Schema({vol.Optional("entity_id"): cv.entity_id}),
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "trigger_test_level",
        partial(_test_level, hass),
        schema=vol.Schema(
            {
                vol.Required("level"): str,
                vol.Optional("dry_run", default=True): bool,
                vol.Optional("profile_id"): str,
            }
        ),
    )
    return True


def _iqhome_active(hass: HomeAssistant) -> bool:
    """Hide IQAlarm's own sidebar link when IQHome acts as the umbrella sidebar entry."""
    return any(
        getattr(entry, "disabled_by", None) is None
        for entry in hass.config_entries.async_entries("iqhome")
    )


async def _async_register_panel(hass: HomeAssistant, *, hide_sidebar: bool) -> None:
    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=DOMAIN,
        webcomponent_name="iqalarm-panel",
        sidebar_title=None if hide_sidebar else "IQAlarm",
        sidebar_icon=None if hide_sidebar else "mdi:shield-check",
        module_url=f"/iqalarm_static/iqalarm-panel.js?v={VERSION}",
        require_admin=True,
        config_panel_domain=DOMAIN,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    data = hass.data.setdefault(DOMAIN, {})
    instance = IQAlarmRuntime(hass, entry)
    entry.runtime_data = instance
    try:
        await instance.start()
    except (OSError, HomeAssistantError) as err:
        await instance.stop(save=False)
        raise ConfigEntryNotReady(f"IQAlarm-Speicher konnte nicht geladen werden: {err}") from err
    except Exception as err:
        # Invalid saved data does not heal by retrying; tell the user what to do.
        await instance.stop(save=False)
        reason = str(err) or type(err).__name__
        set_issue(hass, "storage_invalid", True, reason=reason)
        _LOGGER.exception("IQAlarm could not start with its saved data")
        raise ConfigEntryError(f"IQAlarm-Daten sind ungültig: {reason}") from err
    set_issue(hass, "storage_invalid", False)
    data["runtime"] = instance
    panel_registered = platforms_loaded = False
    sidebar_hidden = _iqhome_active(hass)
    try:
        if not data.get("api_registered"):
            await hass.http.async_register_static_paths(
                [
                    StaticPathConfig(
                        "/iqalarm_static", str(Path(__file__).parent / "frontend"), False
                    )
                ]
            )
            hass.http.register_view(IQAlarmMediaView())
            hass.http.register_view(IQAlarmFloorPlanView())
            hass.http.register_view(IQAlarmFloorPlanUploadView())
            hass.http.register_view(IQAlarmBackupView())
            register(hass)
            data["api_registered"] = True
        if DOMAIN in hass.data.get(frontend.DATA_PANELS, {}):
            raise HomeAssistantError("Der Seitenpanel-Pfad /iqalarm ist bereits belegt")
        await _async_register_panel(hass, hide_sidebar=sidebar_hidden)
        panel_registered = True
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        platforms_loaded = True
        card_url = f"/iqalarm_static/iqalarm-card.js?v={VERSION}"
        frontend.add_extra_js_url(hass, card_url)
        data["card_module_url"] = card_url
    except Exception:
        if platforms_loaded:
            await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        if panel_registered:
            frontend.async_remove_panel(hass, DOMAIN)
        await instance.stop()
        data.pop("runtime", None)
        raise

    async def _sync_sidebar(hide: bool) -> None:
        if instance.stopped:
            return
        frontend.async_remove_panel(hass, DOMAIN)
        await _async_register_panel(hass, hide_sidebar=hide)
        instance.publish()

    @callback
    def _on_entry_changed(_change: object, changed_entry: object) -> None:
        nonlocal sidebar_hidden
        if instance.stopped or getattr(changed_entry, "domain", None) not in ("iqhome", "iqlight"):
            return
        now_hidden = _iqhome_active(hass)
        if now_hidden != sidebar_hidden:
            sidebar_hidden = now_hidden
            hass.async_create_task(_sync_sidebar(now_hidden), "IQAlarm sidebar sync")
        else:
            instance.publish()

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _on_entry_changed)
    )
    instance.publish()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.stop()
    if card_url := hass.data[DOMAIN].pop("card_module_url", None):
        frontend.remove_extra_js_url(hass, card_url)
    frontend.async_remove_panel(hass, DOMAIN)
    hass.data[DOMAIN].pop("runtime", None)
    entry.runtime_data.publish()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Sign off from the external watchdog and delete everything IQAlarm stored."""
    store = IQAlarmStore(hass)
    try:
        await store.async_load()
        await sign_off(hass, store.config, store.state.get("external_monitor"))
    except Exception:
        _LOGGER.warning("IQAlarm could not sign off from external monitoring", exc_info=True)
    await store.async_remove()
    for folder in (".iqalarm_media", ".iqalarm_floorplans"):
        await hass.async_add_executor_job(
            partial(shutil.rmtree, hass.config.path(folder), ignore_errors=True)
        )
    for issue in ("storage_failed", "storage_invalid", "external_monitoring_failed"):
        set_issue(hass, issue, False)


async def _set_mode(hass: HomeAssistant, call: ServiceCall) -> None:
    try:
        if call.data["mode"] == "active":
            await runtime(hass).activate()
        else:
            await runtime(hass).set_mode(
                call.data["mode"], call.data.get("code"), call.context.user_id
            )
    except ValueError as err:
        raise invalid_request(err) from err


async def _arm_profile(hass: HomeAssistant, call: ServiceCall) -> None:
    try:
        await runtime(hass).set_profile(call.data["profile_id"])
    except ValueError as err:
        raise invalid_request(err) from err


async def _clear_quarantine(hass: HomeAssistant, call: ServiceCall) -> None:
    instance = runtime(hass)
    instance.engine.clear_quarantine(call.data.get("entity_id"), instance.now())
    await instance.flush()


async def _test_level(hass: HomeAssistant, call: ServiceCall) -> None:
    try:
        await runtime(hass).test_level(
            call.data["level"], call.data["dry_run"], call.data.get("profile_id")
        )
    except ValueError as err:
        raise invalid_request(err) from err
