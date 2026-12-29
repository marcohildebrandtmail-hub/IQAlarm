"""Tests for the zero-config IQLight -> IQAlarm room and timer bridge."""

from types import SimpleNamespace

import pytest
from iqalarm_core.dashboard import dashboard_snapshot
from iqalarm_core.iqlight_bridge import match_room_lights, match_rooms, summarize_groups


def test_matches_exact_names_unique_areas_tokens_and_shared_sensors_without_false_matches():
    alarm_config = {
        "rooms": {
            "living": {"id": "living", "name": "Wohnzimmer", "area_id": "wohnzimmer"},
            "tv": {"id": "tv", "name": "Wohnzimmer TV", "area_id": None},
            "wc": {"id": "wc", "name": "WC", "area_id": "gaste_wc"},
            "bath": {"id": "bath", "name": "Elternbad", "area_id": "elternbad"},
            "shower": {"id": "shower", "name": "Dusche", "area_id": None},
            "sophie": {"id": "sophie", "name": "Sophie", "area_id": None},
            "terrace": {"id": "terrace", "name": "Terrasse", "area_id": None},
            "front": {"id": "front", "name": "Vorgarten", "area_id": None},
            "side": {"id": "side", "name": "Garten Büroseite", "area_id": None},
            "garage": {"id": "garage", "name": "Garage", "area_id": "garage"},
            "courtyard": {"id": "courtyard", "name": "Garagenhof", "area_id": None},
            "roof": {"id": "roof", "name": "Garagendach", "area_id": None},
            "kitchen": {"id": "kitchen", "name": "Küche", "area_id": None},
        },
        "sensors": {
            "binary_sensor.shower_motion": {
                "entity_id": "binary_sensor.shower_motion",
                "room_id": "shower",
            },
            "binary_sensor.bath_motion_2": {
                "entity_id": "binary_sensor.bath_motion_2",
                "room_id": "bath",
            },
            "binary_sensor.sophie_motion": {
                "entity_id": "binary_sensor.sophie_motion",
                "room_id": "sophie",
            },
            "binary_sensor.terrace_motion": {
                "entity_id": "binary_sensor.terrace_motion",
                "room_id": "terrace",
            },
            "binary_sensor.front_person": {
                "entity_id": "binary_sensor.front_person",
                "room_id": "front",
            },
            "binary_sensor.side_motion": {
                "entity_id": "binary_sensor.side_motion",
                "room_id": "side",
            },
            "binary_sensor.back_person": {
                "entity_id": "binary_sensor.back_person",
                "room_id": "courtyard",
            },
            "binary_sensor.roof_motion": {
                "entity_id": "binary_sensor.roof_motion",
                "room_id": "roof",
            },
            "binary_sensor.kitchen_win": {
                "entity_id": "binary_sensor.kitchen_win",
                "room_id": "kitchen",
            },
        },
        "windows": {},
    }

    iqlight_rooms = [
        {
            "id": "wohnzimmer_mitte",
            "name": "Wohnzimmer Mitte",
            "area_id": "wohnzimmer",
            "lights": ["light.wz"],
        },
        {
            "id": "wohnzimmer_tv",
            "name": "Wohnzimmer TV",
            "area_id": "wohnzimmer_tv",
            "lights": ["light.tv"],
        },
        {"id": "gaste_wc", "name": "Gäste WC", "area_id": "gaste_wc", "lights": ["light.wc"]},
        {
            "id": "elternbad",
            "name": "Elternbad & Dusche",
            "area_id": "badezimmer",
            "lights": ["light.bad", "light.dusche"],
            "motion_sensors": ["binary_sensor.bath_group", "binary_sensor.shower_motion"],
            "motion_targets": {
                "binary_sensor.bath_group": ["light.bad"],
                "binary_sensor.shower_motion": ["light.dusche"],
            },
        },
        {
            "id": "sophie",
            "name": "Sophies Zimmer",
            "area_id": "sophie",
            "lights": ["light.sophie"],
            "motion_sensors": ["binary_sensor.sophie_motion"],
        },
        {
            "id": "terrasse",
            "name": "Terrasse & Garten",
            "area_id": "draussen",
            "lights": ["light.terrasse"],
            "motion_sensors": ["binary_sensor.terrace_motion"],
        },
        {
            "id": "haus_vorne",
            "name": "Haus Vorne & Eingang",
            "area_id": "draussen",
            "lights": ["light.vorne"],
            "motion_sensors": ["binary_sensor.front_person", "binary_sensor.back_person"],
        },
        {
            "id": "lagerplatz",
            "name": "Lagerplatz",
            "area_id": "draussen",
            "lights": ["light.lager"],
            "motion_sensors": ["binary_sensor.side_motion"],
        },
        {"id": "garage", "name": "Garage", "area_id": "garage", "lights": ["light.garage"]},
        {"id": "garagenhof", "name": "Garagenhof", "area_id": None, "lights": []},
        {"id": "kuche_id", "name": "Kochbereich", "area_id": "kuche", "lights": ["light.kuche"]},
        {
            "id": "autos",
            "name": "Automatisierungen",
            "area_id": None,
            "lights": [],
            "automation_room": True,
        },
    ]

    matched = match_rooms(
        alarm_config,
        iqlight_rooms,
        entity_areas={"binary_sensor.kitchen_win": "kuche"},
    )
    assert matched["living"]["id"] == "wohnzimmer_mitte"
    assert matched["tv"]["id"] == "wohnzimmer_tv"
    assert matched["wc"]["id"] == "gaste_wc"
    assert matched["bath"]["id"] == "elternbad"
    assert matched["shower"]["id"] == "elternbad"
    assert matched["sophie"]["id"] == "sophie"
    assert matched["terrace"]["id"] == "terrasse"
    assert matched["front"]["id"] == "haus_vorne"
    assert matched["side"]["id"] == "lagerplatz"
    assert matched["garage"]["id"] == "garage"
    # Garagenhof matches its 0-light room and does NOT steal Haus Vorne via back_person!
    assert matched["courtyard"]["id"] == "garagenhof"
    # Garagendach must NOT falsely match Garage by substring!
    assert "roof" not in matched
    # Inferred via sensor HA area_id when name differs and room area_id is None
    assert matched["kitchen"]["id"] == "kuche_id"


def test_splits_shared_light_room_by_control_groups_for_bath_and_shower():
    alarm_config = {
        "rooms": {
            "bath": {"id": "bath", "name": "Elternbad", "area_id": "elternbad"},
            "shower": {"id": "shower", "name": "Dusche", "area_id": None},
        },
        "sensors": {
            "binary_sensor.shower_motion": {
                "entity_id": "binary_sensor.shower_motion",
                "room_id": "shower",
            },
            "binary_sensor.bath_motion_2": {
                "entity_id": "binary_sensor.bath_motion_2",
                "room_id": "bath",
            },
        },
        "windows": {},
    }
    # Works both with 0.47.0 (motion_targets only) and 0.48.0+ (group.motion_sensors)
    iqlight_snapshot = {
        "rooms": [
            {
                "id": "elternbad",
                "name": "Elternbad & Dusche",
                "area_id": "badezimmer",
                "lights": ["light.bad", "light.dusche"],
                "motion_sensors": ["binary_sensor.bath_group", "binary_sensor.shower_motion"],
                "motion_targets": {
                    "binary_sensor.bath_group": ["light.bad"],
                    "binary_sensor.shower_motion": ["light.dusche"],
                },
            }
        ],
        "room_status": {
            "elternbad": {
                "groups": [
                    {
                        "lights": ["light.bad"],
                        "lights_on": [],
                        "base_lights": [],
                        "source": "motion",
                        "motion": False,
                        "off_at": None,
                    },
                    {
                        "lights": ["light.dusche"],
                        "lights_on": ["light.dusche"],
                        "base_lights": [],
                        "source": "motion",
                        "motion": False,
                        "off_at": 1245.0,
                        "off_minutes": 5.0,
                        "off_action": "off",
                    },
                ]
            }
        },
    }

    lights = match_room_lights(alarm_config, iqlight_snapshot, clock_offset=10.0, now=1000.0)
    assert "bath" not in lights
    assert lights["shower"] == {
        "source": "motion",
        "motion": False,
        "off_at": 1255.0,
        "off_minutes": 5.0,
        "off_action": "off",
    }


@pytest.mark.parametrize(
    ("active", "expected"),
    [
        ([], set()),
        (["wled_device.outside"], {"yard"}),
        (["wled_device.inside"], {"inside"}),
        (["light.ceiling"], {"inside"}),
        (["wled_device.inside", "wled_device.outside"], {"inside", "yard"}),
        (["light.ceiling", "wled_device.outside"], {"inside", "yard"}),
    ],
)
def test_display_groups_split_wled_lights_even_for_automation_room(active, expected):
    config = {
        "rooms": {
            "inside": {"id": "inside", "name": "Garage"},
            "yard": {"id": "yard", "name": "Garagenhof"},
        }
    }

    def group(*lights, source="other"):
        return {
            "lights": list(lights),
            "lights_on": [light for light in lights if light in active],
            "source": source,
        }

    outside, inside = "wled_device.outside", "wled_device.inside"
    ceiling = group("light.ceiling", source="switch")
    controls = [ceiling, group(inside, outside)]
    snapshot = {
        "rooms": [
            {"id": "garage", "name": "Garage", "lights": ["light.ceiling", inside, outside]},
            {"id": "hof", "name": "Garagenhof", "lights": [], "automation_room": True},
        ],
        "display_rooms": {outside: "hof"},
        "room_status": {
            "garage": {"groups": controls, "display_groups": [ceiling, group(inside)]},
            "hof": {"groups": [group()], "display_groups": [group(outside)]},
        },
    }
    lights = match_room_lights(config, snapshot)
    assert set(lights) == expected
    if "yard" in lights:
        assert lights["yard"]["source"] == "other"
    if "light.ceiling" in active:
        assert lights["inside"]["source"] == "switch"
    assert controls[1] == group(inside, outside)


def test_empty_display_groups_never_fall_back_to_controls_and_old_snapshots_still_work():
    config = {"rooms": {"a": {"id": "a", "name": "Garage"}}}
    status = {
        "groups": [{"lights_on": ["light.strip"], "source": "switch"}],
        "display_groups": [],
    }
    snapshot = {
        "rooms": [{"id": "garage", "name": "Garage", "lights": ["light.strip"]}],
        "room_status": {"garage": status},
    }
    assert match_room_lights(config, snapshot) == {}
    del status["display_groups"]
    assert match_room_lights(config, snapshot)["a"]["source"] == "switch"


def test_display_group_retains_motion_timer_in_new_room():
    config = {"rooms": {"outside": {"id": "outside", "name": "Garagenhof"}}}
    snapshot = {
        "rooms": [{"id": "hof", "name": "Garagenhof", "lights": [], "automation_room": True}],
        "room_status": {
            "hof": {
                "display_groups": [
                    {
                        "lights_on": ["light.strip"],
                        "source": "motion",
                        "off_at": 200.0,
                        "off_minutes": 5,
                    }
                ]
            }
        },
    }
    lights = match_room_lights(config, snapshot, clock_offset=10, now=150)
    assert lights["outside"]["off_at"] == 210
    assert lights["outside"]["source"] == "motion"


def test_group_summarization_prioritizes_switch_over_timer_over_base_light():
    # Pure Grundlicht
    base_only = summarize_groups(
        [
            {
                "lights": ["light.flur_1", "light.flur_2"],
                "lights_on": ["light.flur_1"],
                "base_lights": ["light.flur_1"],
                "source": "base",
            }
        ]
    )
    assert base_only == {
        "source": "base",
        "motion": False,
        "off_at": None,
        "off_minutes": None,
        "off_action": None,
    }

    # Mixed Grundlicht + active motion timer -> active countdown wins over Grundlicht
    mixed_timer = summarize_groups(
        [
            {
                "lights": ["light.flur_1"],
                "lights_on": ["light.flur_1"],
                "base_lights": ["light.flur_1"],
                "source": "base",
            },
            {
                "lights": ["light.flur_2"],
                "lights_on": ["light.flur_2"],
                "base_lights": [],
                "source": "motion",
                "motion": False,
                "off_at": 500.0,
                "off_minutes": 3.0,
                "off_action": "base",
            },
        ],
        now=400.0,
    )
    assert mixed_timer["source"] == "motion"
    assert mixed_timer["off_at"] == 500.0
    assert mixed_timer["off_action"] == "base"

    # Wall switch wins over a shorter running motion timer in another group of the same room
    switch_wins = summarize_groups(
        [
            {
                "lights": ["light.bett"],
                "lights_on": ["light.bett"],
                "base_lights": [],
                "source": "motion",
                "motion": False,
                "off_at": 500.0,
            },
            {
                "lights": ["light.nachttisch"],
                "lights_on": ["light.nachttisch"],
                "base_lights": [],
                "source": "switch",
            },
        ],
        now=400.0,
    )
    assert switch_wins["source"] == "switch"
    assert switch_wins["off_at"] is None


def test_dashboard_snapshot_exposes_room_light_summary():
    fake_instance = SimpleNamespace(
        snapshot=lambda: {
            "config": {
                "secure_stage_id": "1",
                "room_connections": [],
                "floorplans": {},
                "automatic_detection": {},
                "stages": [
                    {"id": "0", "name": "Aus", "color": "#000000"},
                    {"id": "1", "name": "Sicher", "color": "#14b8a6"},
                ],
                "settings": {"startup_delay_seconds": 30},
                "rooms": {"kitchen": {"id": "kitchen", "name": "Küche"}},
                "sensors": {},
                "windows": {},
                "robots": {},
            },
            "status": {
                "server_time": 1000.0,
                "active": False,
                "mode": "inactive",
                "confirmed": False,
                "profile_id": None,
                "profile_name": "",
                "level": 0,
                "stage_id": "0",
                "stage_name": "Aus",
                "arming_until": None,
                "arming_started_at": None,
                "pending_until": None,
                "raw": {},
                "last_active": {},
                "last_triggered": {},
                "sensor_hold": {},
                "robot_paused_sensors": [],
                "ignored_windows": [],
                "coverage": {"current": 3, "target": 3},
                "alarm": None,
                "rooms": {
                    "kitchen": {
                        "level": 0,
                        "confirmed": False,
                        "open": [],
                        "motion": [],
                        "persons": [],
                        "quarantined": [],
                        "light": {
                            "source": "switch",
                            "motion": False,
                            "off_at": None,
                            "off_minutes": None,
                            "off_action": None,
                        },
                    }
                },
                "rule_progress": [],
            },
            "window_details": {},
            "information": [],
        }
    )
    snap = dashboard_snapshot(fake_instance)
    assert snap["status"]["rooms"]["kitchen"]["light"]["source"] == "switch"
