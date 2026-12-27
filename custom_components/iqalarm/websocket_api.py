"""Admin-scoped, validated API with revision control and live subscriptions."""

import time
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from homeassistant.components import websocket_api
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry, device_registry, entity_registry
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .compat import vol
from .const import ALLOWED_SENSOR_DOMAINS, DOMAIN, SIGNAL_UPDATE
from .dashboard import dashboard_snapshot
from .floorplan_analysis import analyze_image
from .level_rules import LevelRule
from .models import (
    Action,
    EventLog,
    FloorPlan,
    Profile,
    RobotConfig,
    Room,
    SensorConfig,
    WindowConfig,
    construct,
)
from .sensor_discovery import classify_entity, discover_sensors, sensor_setup
from .windows import capture_position, inspect_window


def runtime(hass):
    instance = hass.data.get(DOMAIN, {}).get("runtime")
    if instance is None or instance.stopped:
        raise HomeAssistantError(
            "IQAlarm ist nicht geladen", translation_domain=DOMAIN, translation_key="not_loaded"
        )
    return instance


def register(hass) -> None:
    for handler in (
        ws_get,
        ws_subscribe,
        ws_dashboard_get,
        ws_dashboard_subscribe,
        ws_config,
        ws_crud,
        ws_import_areas,
        ws_mode,
        ws_profile,
        ws_quarantine,
        ws_test,
        ws_test_telegram,
        ws_catalog,
        ws_analyze_floorplan,
        ws_discover_sensors,
        ws_window_preview,
        ws_window_capture,
    ):
        websocket_api.async_register_command(hass, handler)


def window_preview(hass, data):
    instance = runtime(hass)
    window = construct(WindowConfig, data)
    if window.room_id not in instance.config.rooms:
        raise ValueError("Bitte zuerst einen vorhandenen Raum auswählen")
    now = time.time()
    states = {source: hass.states.get(source) for source in window.members}
    raw = {source: state.state if state else "unavailable" for source, state in states.items()}
    result = inspect_window(window, raw)
    result["stable"] = all(
        states[source] and now - states[source].last_changed.timestamp() >= window.settle_seconds
        for source in window.position_inputs
    )
    result["can_capture"] = result["stable"] and result["available"]
    return window, raw, result


@websocket_api.websocket_command({"type": "iqalarm/window/preview", vol.Required("window"): dict})
@websocket_api.require_admin
@callback
def ws_window_preview(hass, connection, msg):
    try:
        _, _, preview = window_preview(hass, msg["window"])
        connection.send_result(msg["id"], preview)
    except (ValueError, TypeError, KeyError, HomeAssistantError) as err:
        connection.send_error(msg["id"], "invalid_window", str(err))


@websocket_api.websocket_command(
    {"type": "iqalarm/window/capture", vol.Required("window"): dict, vol.Required("state"): str}
)
@websocket_api.require_admin
@callback
def ws_window_capture(hass, connection, msg):
    try:
        window, raw, preview = window_preview(hass, msg["window"])
        if not preview["stable"]:
            raise ValueError("Bitte warten, bis alle Signale stabil sind")
        rule = capture_position(window, raw, msg["state"])
        connection.send_result(msg["id"], {"mapping": rule, "preview": preview})
    except (ValueError, TypeError, KeyError, HomeAssistantError) as err:
        connection.send_error(msg["id"], "invalid_window", str(err))


@websocket_api.websocket_command(
    {
        "type": "iqalarm/floorplan/analyze",
        vol.Required("plan_id"): str,
        vol.Optional("gap", default=None): vol.Any(None, vol.All(int, vol.Range(min=0, max=40))),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_analyze_floorplan(hass, connection, msg) -> None:
    """Return local geometry proposals without persisting or changing assignments."""
    try:
        instance = runtime(hass)
        plan = instance.config.floorplans.get(msg["plan_id"])
        if plan is None or not plan.image:
            raise ValueError("Zuerst ein Grundrissbild hochladen")
        image = plan.image
        result = await hass.async_add_executor_job(
            analyze_image, Path(hass.config.path(".iqalarm_floorplans", image)), msg["gap"]
        )
        current = instance.config.floorplans.get(plan.id)
        if current is None or current.image != image:
            raise ValueError("Grundriss wurde inzwischen geändert; Analyse erneut starten")
        connection.send_result(
            msg["id"],
            {
                **result,
                "plan_id": plan.id,
                "image": image,
                "revision": instance.config.revision,
            },
        )
    except (ValueError, OSError, HomeAssistantError) as err:
        connection.send_error(msg["id"], "floorplan_analysis_failed", str(err))


@websocket_api.websocket_command({"type": "iqalarm/get"})
@websocket_api.require_admin
@callback
def ws_get(hass, connection, msg) -> None:
    connection.send_result(msg["id"], runtime(hass).snapshot())


@websocket_api.websocket_command({"type": "iqalarm/subscribe"})
@websocket_api.require_admin
@callback
def ws_subscribe(hass, connection, msg) -> None:
    _subscribe(hass, connection, msg, lambda instance: instance.snapshot())


@websocket_api.websocket_command({"type": "iqalarm/dashboard/get"})
@callback
def ws_dashboard_get(hass, connection, msg) -> None:
    connection.send_result(msg["id"], dashboard_snapshot(runtime(hass)))


@websocket_api.websocket_command({"type": "iqalarm/dashboard/subscribe"})
@callback
def ws_dashboard_subscribe(hass, connection, msg) -> None:
    _subscribe(hass, connection, msg, dashboard_snapshot)


def _subscribe(hass, connection, msg, snapshot) -> None:
    runtime(hass)

    @callback
    def updated() -> None:
        try:
            current = snapshot(runtime(hass))
        except HomeAssistantError:
            current = {"available": False}
        connection.send_event(msg["id"], current)

    connection.subscriptions[msg["id"]] = async_dispatcher_connect(hass, SIGNAL_UPDATE, updated)
    connection.send_result(msg["id"])
    updated()


@websocket_api.websocket_command(
    {"type": "iqalarm/config/save", vol.Required("config"): dict, vol.Required("revision"): int}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_config(hass, connection, msg) -> None:
    try:
        instance = runtime(hass)
        await instance.update_config(msg["config"], msg["revision"])
        connection.send_result(msg["id"], instance.snapshot())
    except (ValueError, TypeError, AttributeError, HomeAssistantError) as err:
        connection.send_error(msg["id"], "invalid_configuration", str(err))


@websocket_api.websocket_command(
    {
        "type": "iqalarm/crud",
        vol.Required("collection"): vol.In(
            ["rooms", "sensors", "actions", "profiles", "floorplans", "windows", "rules", "robots"]
        ),
        vol.Required("operation"): vol.In(["save", "delete"]),
        vol.Required("revision"): int,
        vol.Optional("item", default={}): dict,
        vol.Optional("key"): str,
        vol.Optional("remove_sources", default=False): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_crud(hass, connection, msg) -> None:
    try:
        instance = runtime(hass)
        data = deepcopy(instance.config.to_dict())
        collection = msg["collection"]
        if msg["operation"] == "delete":
            key = msg.get("key")
            if key not in data[collection]:
                raise ValueError("Eintrag nicht vorhanden")
            if collection == "profiles" and key == data["settings"]["observation_profile_id"]:
                raise ValueError("Zuerst ein anderes Hintergrund-Beobachtungsprofil auswählen")
            if collection == "rules":
                for profile in data["profiles"].values():
                    if profile.get("rule_ids") is not None:
                        profile["rule_ids"] = [r for r in profile["rule_ids"] if r != key]
            if collection == "profiles":
                for action_id, action in list(data["actions"].items()):
                    if action.get("profile_ids") is not None:
                        action["profile_ids"] = [p for p in action["profile_ids"] if p != key]
                        if not action["profile_ids"]:
                            del data["actions"][action_id]
                            for profile in data["profiles"].values():
                                if profile.get("action_ids") is not None:
                                    profile["action_ids"] = [
                                        a for a in profile["action_ids"] if a != action_id
                                    ]
            if collection == "rooms":
                data["room_connections"] = [
                    pair for pair in data["room_connections"] if key not in pair
                ]
                data["outside_inside_links"] = [
                    pair for pair in data.get("outside_inside_links", []) if key not in pair
                ]
                if any(
                    s["room_id"] == key or key in s["front_of"] for s in data["sensors"].values()
                ):
                    raise ValueError(
                        "Zuerst Sensoren und Vorfeld-Zuordnungen dieses Raums entfernen"
                    )
                for room in data["rooms"].values():
                    room["adjacent"] = [r for r in room["adjacent"] if r != key]
                for plan in data["floorplans"].values():
                    plan["zones"].pop(key, None)
                    plan.get("labels", {}).pop(key, None)
                    if "room_zones" in plan:
                        plan["room_zones"] = {
                            zone_id: zone
                            for zone_id, zone in plan["room_zones"].items()
                            if zone.get("room_id") != key
                        }
                for profile in data["profiles"].values():
                    profile["confirmation_paths"] = [
                        path for path in profile.get("confirmation_paths", []) if key not in path
                    ]
                if "room_order" in data.get("settings", {}):
                    data["settings"]["room_order"] = [
                        r for r in data["settings"]["room_order"] if r != key
                    ]
            reference = {"rooms": "room_ids", "sensors": "sensor_ids", "actions": "action_ids"}.get(
                collection
            )
            if reference:
                for profile in data["profiles"].values():
                    if profile.get(reference) is not None:
                        profile[reference] = [value for value in profile[reference] if value != key]
            if collection == "windows":
                virtual = f"binary_sensor.iqalarm_window_{key}"
                removed = {virtual}
                if msg.get("remove_sources"):
                    members = set(instance.config.windows[key].members)
                    members.update(
                        item["entity_id"]
                        for item in instance.snapshot().get("window_details", {}).get(key, [])
                    )
                    shared = {
                        source
                        for window_id, window in instance.config.windows.items()
                        if window_id != key
                        for source in window.members
                    }
                    for source in members - shared:
                        data["sensors"].pop(source, None)
                        removed.add(source)
                for profile in data["profiles"].values():
                    if profile.get("sensor_ids") is not None:
                        profile["sensor_ids"] = [
                            value for value in profile["sensor_ids"] if value not in removed
                        ]
                prune_rule_sources(data, removed)
                prune_room_zone_sensors(data, removed)
            if collection == "sensors":
                prune_rule_sources(data, {key})
                prune_room_zone_sensors(data, {key})
            if collection == "rooms":
                for rule in (data.get("rules") or {}).values():
                    if rule.get("room_ids") is not None:
                        rule["room_ids"] = [r for r in rule["room_ids"] if r != key]
                        if not rule["room_ids"]:
                            rule["enabled"] = False
                    rule["paths"] = [path for path in rule["paths"] if key not in path]
            del data[collection][key]
        else:
            item = dict(msg["item"])
            if collection in (
                "rooms",
                "actions",
                "profiles",
                "floorplans",
                "windows",
                "rules",
                "robots",
            ):
                item.setdefault("id", uuid4().hex)
            key = item["entity_id" if collection == "sensors" else "id"]
            if collection == "profiles":
                item.pop("id")
                construct(Profile, item)
            else:
                cls = {
                    "rooms": Room,
                    "sensors": SensorConfig,
                    "actions": Action,
                    "floorplans": FloorPlan,
                    "windows": WindowConfig,
                    "rules": LevelRule,
                    "robots": RobotConfig,
                }[collection]
                construct(cls, item)
            data[collection][key] = item
        await instance.update_config(data, msg["revision"])
        connection.send_result(msg["id"], instance.snapshot())
    except (ValueError, KeyError, TypeError, HomeAssistantError) as err:
        connection.send_error(msg["id"], "invalid_configuration", str(err))


def prune_rule_sources(data, removed):
    for rule in (data.get("rules") or {}).values():
        for condition in rule["conditions"]:
            condition["sensor_ids"] = [s for s in condition["sensor_ids"] if s not in removed]
            if not condition["roles"] and len(condition["sensor_ids"]) < condition["count"]:
                rule["enabled"] = False


def prune_room_zone_sensors(data, removed):
    for plan in data.get("floorplans", {}).values():
        for zone in plan.get("room_zones", {}).values():
            if "sensor_ids" in zone:
                zone["sensor_ids"] = [s for s in zone["sensor_ids"] if s not in removed]


@websocket_api.websocket_command(
    {"type": "iqalarm/import_areas", vol.Required("revision"): int, vol.Optional("area_ids"): [str]}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_import_areas(hass, connection, msg) -> None:
    try:
        instance = runtime(hass)
        data = instance.config.to_dict()
        imported = {r["area_id"] for r in data["rooms"].values()}
        for area in area_registry.async_get(hass).async_list_areas():
            if area.id not in imported and ("area_ids" not in msg or area.id in msg["area_ids"]):
                room = Room(uuid4().hex, area.name, area_id=area.id)
                data["rooms"][room.id] = {
                    "id": room.id,
                    "name": room.name,
                    "area_id": room.area_id,
                    "adjacent": [],
                    "home_enabled": False,
                }
        await instance.update_config(data, msg["revision"])
        connection.send_result(msg["id"], instance.snapshot())
    except (ValueError, HomeAssistantError) as err:
        connection.send_error(msg["id"], "import_failed", str(err))


@websocket_api.websocket_command(
    {
        "type": "iqalarm/set_mode",
        vol.Required("mode"): str,
        vol.Optional("code"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_mode(hass, connection, msg) -> None:
    try:
        instance = runtime(hass)
        if msg["mode"] == "active":
            await instance.activate()
        else:
            await instance.set_mode(msg["mode"], msg.get("code"), connection.user.id)
        connection.send_result(msg["id"], instance.snapshot())
    except (ValueError, HomeAssistantError) as err:
        connection.send_error(msg["id"], "mode_failed", str(err))


@websocket_api.websocket_command(
    {
        "type": "iqalarm/arm_profile",
        vol.Required("profile_id"): str,
        vol.Optional("switch_active", default=False): bool,
        vol.Optional("code"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_profile(hass, connection, msg) -> None:
    try:
        instance = runtime(hass)
        await instance.set_profile(
            msg["profile_id"],
            msg.get("code"),
            switch_active=msg["switch_active"],
            user_id=connection.user.id,
        )
        connection.send_result(msg["id"], instance.snapshot())
    except (ValueError, HomeAssistantError) as err:
        connection.send_error(msg["id"], "profile_failed", str(err))


@websocket_api.websocket_command(
    {"type": "iqalarm/clear_quarantine", vol.Optional("entity_id"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_quarantine(hass, connection, msg) -> None:
    instance = runtime(hass)
    instance.engine.clear_quarantine(msg.get("entity_id"), instance.now())
    await instance.flush()
    connection.send_result(msg["id"], instance.snapshot())


@websocket_api.websocket_command(
    {
        "type": "iqalarm/test_level",
        vol.Required("level"): str,
        vol.Optional("dry_run", default=True): bool,
        vol.Optional("profile_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_test(hass, connection, msg) -> None:
    try:
        instance = runtime(hass)
        result = await instance.test_level(msg["level"], msg["dry_run"], msg.get("profile_id"))
        connection.send_result(msg["id"], {"dry_run": msg["dry_run"], "actions": result})
    except (ValueError, HomeAssistantError) as err:
        connection.send_error(msg["id"], "test_failed", str(err))


@websocket_api.websocket_command(
    {
        "type": "iqalarm/test_telegram",
        vol.Required("level"): str,
        vol.Required("chat_id"): str,
        vol.Required("title"): str,
        vol.Required("message"): str,
        vol.Optional("bot_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_test_telegram(hass, connection, msg) -> None:
    """Send a marked test of the unsaved Telegram action only."""
    try:
        instance = runtime(hass)
        level = msg["level"]
        if level != "diagnostic":
            instance.config.stage(level)
        action = Action(
            "telegram_test",
            level,
            "telegram",
            msg["chat_id"],
            title=msg["title"],
            message=msg["message"],
            telegram_bot_id=msg.get("bot_id"),
        )
        event = EventLog(
            time.time(),
            "test",
            0 if level == "diagnostic" else instance.config.stage_rank(level),
            instance.engine.mode.value,
            "Manueller Telegram-Test",
            profile_name="Test",
        )
        variables = instance.dispatcher.variables(event)
        await instance.dispatcher.execute(
            replace(action, title="Test · " + action.title[:193]), variables, instance.generation
        )
        connection.send_result(msg["id"])
    except (ValueError, HomeAssistantError, TimeoutError, OSError) as err:
        connection.send_error(
            msg["id"], "test_failed", str(err) or "Telegram-Dienst antwortet nicht"
        )


@websocket_api.websocket_command({"type": "iqalarm/catalog"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_catalog(hass, connection, msg) -> None:
    from .button_inputs import mqtt_button_sources, press_types

    domains = ALLOWED_SENSOR_DOMAINS | {
        "vacuum",
        "lawn_mower",
        "input_boolean",
        "input_select",
        "select",
        "sensor",
        "siren",
        "switch",
        "script",
        "automation",
        "light",
        "cover",
        "notify",
        "tts",
        "media_player",
    }
    ent_reg = entity_registry.async_get(hass)
    dev_reg = device_registry.async_get(hass)
    entities = []
    for s in hass.states.async_all():
        if s.domain not in domains or s.entity_id.startswith(
            ("sensor.iqalarm", "binary_sensor.iqalarm")
        ):
            continue
        entry = ent_reg.async_get(s.entity_id)
        area_id = None
        if entry:
            area_id = entry.area_id
            if not area_id and entry.device_id:
                dev = dev_reg.async_get(entry.device_id)
                if dev:
                    area_id = dev.area_id
        options = s.attributes.get("options")
        if isinstance(options, list):
            options = [str(x) for x in options if isinstance(x, (str, int, float, bool))]
        elif s.domain == "event":
            options = press_types(s.attributes.get("event_types"))
        elif s.domain == "cover":
            options = ["open", "opening", "closing", "closed"]
        elif s.domain == "lock":
            options = ["unlocked", "open", "locked"]
        else:
            options = None
        entities.append(
            {
                "entity_id": s.entity_id,
                "name": s.attributes.get("friendly_name", s.entity_id),
                "state": s.state,
                "platform": entry.platform if entry else None,
                "role": classify_entity(
                    s.entity_id,
                    s.attributes.get("friendly_name", s.entity_id),
                    s.attributes.get("device_class"),
                ),
                **sensor_setup(s, entry.device_id if entry else None),
                "options": options,
                "area_id": area_id,
                "attributes": {
                    k: v
                    for k, v in s.attributes.items()
                    if isinstance(v, (str, int, float, bool))
                    and k not in {"access_token", "entity_picture"}
                },
            }
        )
    entities.extend(await mqtt_button_sources(hass))
    notify = [
        f"notify.{service}"
        for service in hass.services.async_services().get("notify", {})
        if service not in ("notify", "send_message")
    ]
    areas = [{"id": a.id, "name": a.name} for a in area_registry.async_get(hass).async_list_areas()]
    bots = [
        {"id": entry.entry_id, "name": entry.title}
        for entry in hass.config_entries.async_entries("telegram_bot")
        if not entry.disabled_by
    ]
    connection.send_result(
        msg["id"],
        {"entities": entities, "notify_services": notify, "areas": areas, "telegram_bots": bots},
    )


@websocket_api.websocket_command({"type": "iqalarm/sensors/discover"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_discover_sensors(hass, connection, msg) -> None:
    try:
        from .button_inputs import mqtt_button_sources

        instance = runtime(hass)
        candidates = discover_sensors(
            hass,
            instance.config.sensors | dict.fromkeys(instance.config.window_members()),
            instance.config.rooms,
        )
        for source in await mqtt_button_sources(hass):
            if source["entity_id"] in instance.config.sensors:
                continue
            room = next(
                (
                    r
                    for r in instance.config.rooms.values()
                    if r.area_id and r.area_id == source["area_id"]
                ),
                None,
            )
            candidates.append(
                {
                    **source,
                    "room_id": room.id if room else None,
                    "room_name": room.name if room else None,
                    "integration_name": "MQTT",
                    "setup_required": False,
                }
            )
        connection.send_result(
            msg["id"],
            {
                "candidates": candidates,
                "revision": instance.config.revision,
            },
        )
    except Exception as err:
        connection.send_error(msg["id"], "sensor_discovery_failed", str(err))
