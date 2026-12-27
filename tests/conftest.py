"""Load the independent engine without importing Home Assistant's integration entrypoint."""

import sys
import types
from pathlib import Path

import pytest

# Repair issues are the only Home Assistant import inside the independent engine code.
issue_calls = []
issue_registry = types.ModuleType("homeassistant.helpers.issue_registry")
issue_registry.IssueSeverity = types.SimpleNamespace(ERROR="error")
issue_registry.async_create_issue = lambda hass, domain, key, **kwargs: issue_calls.append(
    (key, True)
)
issue_registry.async_delete_issue = lambda hass, domain, key: issue_calls.append((key, False))
helpers = types.ModuleType("homeassistant.helpers")
helpers.issue_registry = issue_registry
sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
sys.modules.setdefault("homeassistant.helpers", helpers)
sys.modules.setdefault("homeassistant.helpers.issue_registry", issue_registry)

package = types.ModuleType("iqalarm_core")
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "iqalarm")]
sys.modules["iqalarm_core"] = package

from iqalarm_core.correlation_engine import CorrelationEngine  # noqa: E402
from iqalarm_core.models import AlarmStage, Configuration, Room, SensorConfig  # noqa: E402
from iqalarm_core.models import Settings as ScenarioSettings  # noqa: E402


@pytest.fixture
def issues():
    issue_calls.clear()
    return issue_calls


@pytest.fixture
def config():
    result = Configuration(
        settings=ScenarioSettings(startup_delay_seconds=0),
        secure_stage_id="0",
        rules=None,
        stages=[
            AlarmStage("0", "Sicher", "#16816a"),
            AlarmStage("1", "Vorfeld-Erkennung", "#2986bb"),
            AlarmStage("2", "Verdacht / Einzelsensor", "#b87808"),
            AlarmStage("3", "Bestätigter Alarm", "#d34454", True, True, True),
        ],
        rooms={
            "living": Room("living", "Wohnzimmer", adjacent=["hall"]),
            "hall": Room("hall", "Flur"),
            "bed": Room("bed", "Schlafzimmer"),
        },
        sensors={
            "binary_sensor.window": SensorConfig(
                "binary_sensor.window", "entry_contact", "living", name="Fenster Wohnzimmer"
            ),
            "binary_sensor.lock": SensorConfig(
                "binary_sensor.lock", "lock_contact", "hall", name="MACO Haustür"
            ),
            "binary_sensor.motion": SensorConfig(
                "binary_sensor.motion", "interior_motion", "living", name="Bewegung Wohnzimmer"
            ),
            "binary_sensor.hall_motion": SensorConfig(
                "binary_sensor.hall_motion", "interior_motion", "hall"
            ),
            "binary_sensor.bed_motion": SensorConfig(
                "binary_sensor.bed_motion", "interior_motion", "bed"
            ),
            "binary_sensor.terrace": SensorConfig(
                "binary_sensor.terrace",
                "perimeter_camera",
                front_of=["living"],
                name="Kamera Terrasse",
            ),
        },
    )

    result.validate()
    for profile in result.profiles.values():
        profile.stage_targets["fault"] = "0"
    return result


@pytest.fixture
def engine(config):
    instance = CorrelationEngine(config)
    for entity_id in config.sensors:
        instance.seed(entity_id, False)
    return instance
