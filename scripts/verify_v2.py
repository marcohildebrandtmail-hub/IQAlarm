"""Real-Core checks for observation permissions, stages and private floorplans."""

import asyncio
import zipfile
from copy import deepcopy
from io import BytesIO
from pathlib import Path

import aiohttp
from PIL import Image


async def verify_v2(hass, entry, admin_token, user_token, calls):
    runtime = entry.runtime_data
    saved = deepcopy(runtime.config.to_dict())
    data = deepcopy(saved)
    data["settings"]["startup_delay_seconds"] = 0
    data["stages"].append(
        {
            "id": "verified",
            "name": "Mein bestätigter Alarm",
            "color": "#cc0011",
            "requires_confirmation": True,
            "allow_loud": True,
            "latch": True,
        }
    )
    for profile in data["profiles"].values():
        profile["stage_targets"]["contact_motion"] = "verified"
    silent = deepcopy(data["profiles"]["armed_away"])
    silent.update(
        name="Nur sehen",
        reactions_enabled=False,
        simulation_enabled=True,
        action_ids=None,
        correlation_seconds=1,
    )
    data["profiles"]["silent"] = silent
    data["settings"]["observation_profile_id"] = "silent"
    data["settings"]["simulation_enabled"] = True
    data["settings"]["simulation_lights"] = ["light.test"]
    data["sensors"]["binary_sensor.person"]["camera_entity_id"] = "camera.test"
    data["actions"]["v2_push"] = {
        "id": "v2_push",
        "level": "verified",
        "kind": "notify",
        "target": "notify.test_phone",
    }
    data["floorplans"]["eg"] = {
        "id": "eg",
        "name": "Erdgeschoss",
        "zones": {"living": [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]},
    }
    for entity_id in data["sensors"]:
        hass.states.async_set(entity_id, "off")
    await hass.async_block_till_done()
    await runtime.update_config(data, runtime.config.revision)
    before = len(calls)
    hass.states.async_set("binary_sensor.person", "on")
    hass.states.async_set("binary_sensor.window", "on")
    hass.states.async_set("binary_sensor.motion", "on")
    await hass.async_block_till_done()
    await asyncio.wait_for(asyncio.gather(runtime.queue.join(), runtime.urgent_queue.join()), 5)
    await runtime.dispatcher.simulate(19)
    assert runtime.engine.confirmed and not runtime.engine.reactions_enabled
    assert len(calls) == before, "Observer executed an action, camera or simulation"
    assert hass.states.get("alarm_control_panel.iqalarm").state == "disarmed"
    assert hass.states.get("binary_sensor.iqalarm_active").state == "off"
    try:
        await runtime.test_level("verified", False, "silent")
    except ValueError:
        assert len(calls) == before
    else:
        raise AssertionError("Observer allowed real action test")
    await asyncio.sleep(1.25)
    assert not runtime.engine.confirmed, "Silent confirmation remained latched"

    # Signed-in viewers can read floorplan images. Changes require an administrator.
    origin = "http://127.0.0.1:18123"
    url = origin + "/api/iqalarm/floorplans/eg/image"
    admin = {"Authorization": "Bearer " + admin_token}
    user = {"Authorization": "Bearer " + user_token}
    image = BytesIO()
    Image.new("RGB", (320, 200), "white").save(image, "PNG")
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == 401
        async with session.post(url, headers=user) as response:
            assert response.status == 403
        revision = runtime.config.revision
        async with session.post(
            url, headers={**admin, "X-IQAlarm-Revision": str(revision)}, data=b"<svg/>"
        ) as response:
            assert response.status == 400
        assert runtime.config.revision == revision
        async with session.post(
            url, headers={**admin, "X-IQAlarm-Revision": str(revision)}, data=image.getvalue()
        ) as response:
            assert response.status == 200, await response.text()
        async with session.get(url, headers=user) as response:
            assert response.status == 200
            assert response.headers["Cache-Control"] == "private, no-store"
            assert (await response.read()).startswith(b"\x89PNG")
        async with session.post(
            url, headers={**admin, "X-IQAlarm-Revision": str(revision)}, data=image.getvalue()
        ) as response:
            assert response.status == 400, "Stale upload revision accepted"
        await verify_backup(session, origin, admin, user, runtime)
        jpeg = BytesIO()
        Image.new("RGB", (200, 100), "gray").save(jpeg, "JPEG")
        async with session.post(
            url,
            headers={**admin, "X-IQAlarm-Revision": str(runtime.config.revision)},
            data=jpeg.getvalue(),
        ) as response:
            assert response.status == 200
        assert runtime.config.floorplans["eg"].width == 200
        assert runtime.config.floorplans["eg"].zones["living"][0] == [0.1, 0.1]

    for entity_id in data["sensors"]:
        hass.states.async_set(entity_id, "off")
    await hass.async_block_till_done()
    data = runtime.config.to_dict()
    data["profiles"]["party"] = {
        **data["profiles"]["armed_night"],
        "name": "Mein Schutz",
        "motion_mode": "always",
        "action_ids": ["v2_push"],
    }
    await runtime.update_config(data, runtime.config.revision)
    await runtime.set_profile("party")
    hass.states.async_set("binary_sensor.window", "on")
    hass.states.async_set("binary_sensor.motion", "on")
    await hass.async_block_till_done()
    await asyncio.wait_for(asyncio.gather(runtime.queue.join(), runtime.urgent_queue.join()), 5)
    assert runtime.engine.level == 4 and runtime.engine.stage_id == "verified"
    assert any(call[:2] == ("notify", "test_phone") for call in calls[before:])
    assert hass.states.get("alarm_control_panel.iqalarm").state == "triggered"
    assert hass.states.get("binary_sensor.iqalarm_active").state == "on"
    await runtime.set_profile(None, "2468")
    for entity_id in data["sensors"]:
        hass.states.async_set(entity_id, "off")
    await hass.async_block_till_done()
    await runtime.activate()
    assert runtime.engine.profile_id == "party", "Generic activation lost the last IQAlarm profile"
    await runtime.set_profile(None, "2468")
    await hass.services.async_call(
        "alarm_control_panel",
        "alarm_arm_away",
        {"entity_id": "alarm_control_panel.iqalarm"},
        blocking=True,
    )
    assert runtime.engine.profile_id == runtime.config.ha_profile_ids["armed_away"]
    await runtime.set_profile(None, "2468")
    assert await hass.config_entries.async_reload(entry.entry_id)
    runtime = entry.runtime_data
    assert runtime.config.floorplans["eg"].width == 200
    await runtime.update_config(saved, runtime.config.revision)
    print(
        "PASS observation without devices/cameras/simulation, dynamic stage actions, generic HA on/off, private PNG/JPEG upload, geometry, revisions and restart",
        flush=True,
    )


async def verify_backup(session, origin, admin, user, runtime) -> None:
    """Download, change, restore; reject viewers, stale revisions and foreign files."""
    url = origin + "/api/iqalarm/backup"
    images = Path(runtime.hass.config.path(".iqalarm_floorplans"))

    def stored():
        return {path.name for path in images.iterdir()}

    async with session.get(url) as response:
        assert response.status == 401
    async with session.get(url, headers=user) as response:
        assert response.status == 403
    async with session.post(url, headers=user, data=b"x") as response:
        assert response.status == 403
    saved = deepcopy(runtime.config.to_dict())
    async with session.get(url, headers=admin) as response:
        assert response.status == 200 and response.content_type == "application/zip"
        archive = await response.read()
    for secret in (runtime.entry.data["pin_hash"], runtime.entry.data["pin_salt"]):
        assert secret.encode() not in zipfile.ZipFile(BytesIO(archive)).read("iqalarm_config.json")

    changed = deepcopy(saved)
    changed["floorplans"] = {}
    changed["rooms"][next(iter(saved["rooms"]))]["name"] = "Geändert"
    await runtime.update_config(changed, runtime.config.revision)
    before = await runtime.hass.async_add_executor_job(stored)
    revision = str(runtime.config.revision)
    broken = BytesIO()
    with zipfile.ZipFile(broken, "w") as target:
        target.writestr("iqalarm_config.json", '{"config": {"rooms": {"x": 1}, "stages": 5}}')
    for header, payload in (
        ("1", archive),
        (revision, b"no zip"),
        (revision, broken.getvalue()),
    ):
        async with session.post(
            url, headers={**admin, "X-IQAlarm-Revision": header}, data=payload
        ) as response:
            assert response.status == 400 and (await response.json())["message"]
        assert str(runtime.config.revision) == revision
    assert await runtime.hass.async_add_executor_job(stored) == before

    async with session.post(
        url, headers={**admin, "X-IQAlarm-Revision": revision}, data=archive
    ) as response:
        assert response.status == 200, await response.text()
        assert (await response.json())["missing_images"] == []
    restored = runtime.config.to_dict()
    plans = [plan["image"] for plan in restored["floorplans"].values() if plan["image"]]
    assert plans and set(plans) <= await runtime.hass.async_add_executor_job(stored)
    for data in (restored, saved):
        data.pop("revision")
        for plan in data["floorplans"].values():
            plan.pop("image")
    assert restored == saved
    print("PASS backup download and restore with floorplans, rights and rejections", flush=True)
