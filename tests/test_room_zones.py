"""Visual room zones validate cleanly and never alter alarm correlation."""

import pytest
from iqalarm_core.correlation_engine import CorrelationEngine
from iqalarm_core.models import (
    Configuration,
    FloorPlan,
    Room,
    RoomZone,
    SensorConfig,
    Settings,
)


def _bedroom_config(with_zones: bool = True) -> Configuration:
    rooms = {"bedroom": Room("bedroom", "Schlafzimmer"), "hall": Room("hall", "Flur")}
    sensors = {
        "binary_sensor.bed_left": SensorConfig(
            "binary_sensor.bed_left",
            "interior_motion",
            room_id="bedroom",
            name="Bett links",
            source_id="src_left",
        ),
        "binary_sensor.bed_right": SensorConfig(
            "binary_sensor.bed_right",
            "interior_motion",
            room_id="bedroom",
            name="Bett rechts",
            source_id="src_right",
        ),
        "binary_sensor.bedroom_window": SensorConfig(
            "binary_sensor.bedroom_window",
            "entry_contact",
            room_id="bedroom",
            name="Fenster",
            source_id="src_win",
        ),
        "binary_sensor.hall_motion": SensorConfig(
            "binary_sensor.hall_motion",
            "interior_motion",
            room_id="hall",
            name="Flur",
            source_id="src_hall",
        ),
    }
    room_zones = (
        {
            "z_left": RoomZone(
                id="z_left",
                room_id="bedroom",
                name="Bett links",
                points=[[0.1, 0.1], [0.45, 0.1], [0.45, 0.9], [0.1, 0.9]],
                sensor_ids=["binary_sensor.bed_left"],
            ),
            "z_right": RoomZone(
                id="z_right",
                room_id="bedroom",
                name="Bett rechts",
                points=[[0.5, 0.1], [0.9, 0.1], [0.9, 0.9], [0.5, 0.9]],
                sensor_ids=["binary_sensor.bed_right"],
            ),
        }
        if with_zones
        else {}
    )
    floorplans = {
        "eg": FloorPlan(
            id="eg",
            name="Erdgeschoss",
            width=1000,
            height=600,
            zones={"bedroom": [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]},
            room_zones=room_zones,
        )
    }
    cfg = Configuration(
        rooms=rooms,
        sensors=sensors,
        floorplans=floorplans,
        settings=Settings(startup_delay_seconds=0),
    )
    cfg.validate()
    return cfg


def test_room_zones_roundtrip_and_backwards_compatibility():
    cfg = _bedroom_config(with_zones=True)
    reloaded = Configuration.from_dict(cfg.to_dict())
    assert reloaded.to_dict() == cfg.to_dict()
    assert set(reloaded.floorplans["eg"].room_zones) == {"z_left", "z_right"}

    legacy = cfg.to_dict()
    del legacy["floorplans"]["eg"]["room_zones"]
    loaded_legacy = Configuration.from_dict(legacy)
    assert loaded_legacy.floorplans["eg"].room_zones == {}


def test_room_zone_validation_rejects_bad_geometry_and_unknown_room():
    with pytest.raises(ValueError, match="3 bis 64"):
        RoomZone("z1", "bedroom", "Links", [[0.1, 0.1], [0.5, 0.5]])
    with pytest.raises(ValueError, match="Fläche"):
        RoomZone("z1", "bedroom", "Links", [[0.1, 0.1], [0.5, 0.1], [0.9, 0.1]])
    with pytest.raises(ValueError, match="Sensor-Zuordnung"):
        RoomZone(
            "z1",
            "bedroom",
            "Links",
            [[0.1, 0.1], [0.5, 0.1], [0.5, 0.5]],
            sensor_ids=["binary_sensor.bed_left", "binary_sensor.bed_left"],
        )

    cfg = _bedroom_config(with_zones=True)
    data = cfg.to_dict()
    data["floorplans"]["eg"]["room_zones"]["z_left"]["room_id"] = "missing"
    with pytest.raises(ValueError, match="unbekannten Raum"):
        Configuration.from_dict(data)


def test_room_zone_prunes_moved_or_deleted_sensors():
    cfg = _bedroom_config(with_zones=True)
    data = cfg.to_dict()
    # Add a sensor from another room and a removed sensor: validate() prunes both cleanly.
    data["floorplans"]["eg"]["room_zones"]["z_left"]["sensor_ids"] = [
        "binary_sensor.bed_left",
        "binary_sensor.hall_motion",
        "binary_sensor.deleted_sensor",
    ]
    loaded = Configuration.from_dict(data)
    assert loaded.floorplans["eg"].room_zones["z_left"].sensor_ids == ["binary_sensor.bed_left"]


def test_room_zones_never_affect_alarm_correlation():
    base_cfg = _bedroom_config(with_zones=False)
    zoned_cfg = _bedroom_config(with_zones=True)

    def run_sequence(cfg: Configuration):
        engine = CorrelationEngine(cfg)
        engine.set_mode("armed_away", 100.0)
        engine.feed("binary_sensor.bed_left", True, 110.0)
        s1 = (engine.level, engine.stage_id, engine.confirmed)
        e1 = [e.kind for e in engine.drain()]
        engine.feed("binary_sensor.bed_right", True, 112.0)
        s2 = (engine.level, engine.stage_id, engine.confirmed)
        e2 = [e.kind for e in engine.drain()]
        engine.feed("binary_sensor.bedroom_window", True, 115.0)
        s3 = (engine.level, engine.stage_id, engine.confirmed)
        e3 = [e.kind for e in engine.drain()]
        return (s1, s2, s3, e1, e2, e3)

    assert run_sequence(zoned_cfg) == run_sequence(base_cfg)


def test_engine_tracks_last_triggered_and_learns_hardware_hold_for_visuals():
    cfg = _bedroom_config(with_zones=True)
    engine = CorrelationEngine(cfg)

    # Hue-like sensor: 10s pulse
    engine.feed("binary_sensor.bed_left", True, 100.0)
    engine.feed("binary_sensor.bed_left", False, 110.0)

    # Shelly-like sensor: first stays on 50s (continuous stay), then 30s (base hold)
    engine.feed("binary_sensor.bed_right", True, 100.0)
    engine.feed("binary_sensor.bed_right", False, 150.0)
    engine.feed("binary_sensor.bed_right", True, 160.0)
    engine.feed("binary_sensor.bed_right", False, 190.0)

    snap = engine.snapshot(195.0)
    assert snap["last_triggered"]["binary_sensor.bed_left"] == 100.0
    assert snap["last_triggered"]["binary_sensor.bed_right"] == 160.0
    assert snap["sensor_hold"]["binary_sensor.bed_left"] == 10.0
    assert snap["sensor_hold"]["binary_sensor.bed_right"] == 30.0

    # Persists cleanly across restart
    restored = CorrelationEngine(cfg)
    restored.restore(engine.persistent_state(), 196.0)
    restored_snap = restored.snapshot(196.0)
    assert restored_snap["sensor_hold"]["binary_sensor.bed_left"] == 10.0
    assert restored_snap["sensor_hold"]["binary_sensor.bed_right"] == 30.0
    assert restored_snap["last_triggered"]["binary_sensor.bed_right"] == 160.0
