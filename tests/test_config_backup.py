"""Configuration archives survive a round trip and reject foreign files."""

import ast
import io
import json
import zipfile
from pathlib import Path

import pytest
from iqalarm_core.models import Configuration, FloorPlan, Room
from PIL import Image


def load():
    path = Path(__file__).resolve().parents[1] / "custom_components/iqalarm/config_backup.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    tree.body = [
        node
        for node in tree.body
        if not (
            isinstance(node, ast.ImportFrom)
            and (node.module or "").split(".")[0] in ("homeassistant", "aiohttp")
        )
    ]
    namespace = {"__package__": "iqalarm_core", "HomeAssistantView": object}
    exec(compile(tree, str(path), "exec"), namespace)
    return namespace


BACKUP = load()
IMAGE = "a" * 32 + ".png"


def png(size=(40, 30)):
    output = io.BytesIO()
    Image.new("RGB", size, "white").save(output, "PNG")
    return output.getvalue()


def configuration():
    config = Configuration()
    config.rooms["r"] = Room("r", "Küche")
    config.floorplans["eg"] = FloorPlan("eg", "Erdgeschoss", IMAGE, 40, 30)
    config.validate()
    return config.to_dict()


def archive(members):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as target:
        for name, content in members.items():
            target.writestr(name, content)
    output.seek(0)
    return output


def test_round_trip_keeps_configuration_and_writes_images_under_new_names(tmp_path):
    source, target = tmp_path / "old", tmp_path / "new"
    source.mkdir()
    (source / IMAGE).write_bytes(png())
    config, output = configuration(), io.BytesIO()
    BACKUP["write_archive"](output, config, source)
    restored, written, missing = BACKUP["read_archive"](output, target)
    assert missing == [] and len(written) == 1 and written[0] != IMAGE
    assert (target / written[0]).is_file()
    restored["floorplans"]["eg"]["image"] = IMAGE
    assert Configuration.from_dict(restored).to_dict() == Configuration.from_dict(config).to_dict()


def test_archive_of_the_backup_script_is_accepted(tmp_path):
    members = {
        "iqalarm_config.json": json.dumps({"config": configuration()}),
        f"floorplans/eg_{IMAGE}": png(),
    }
    config, written, missing = BACKUP["read_archive"](archive(members), tmp_path)
    assert config["floorplans"]["eg"]["image"] == written[0] and not missing


def test_missing_image_keeps_the_plan_and_is_reported(tmp_path):
    members = {"iqalarm_config.json": json.dumps({"config": configuration()})}
    config, written, missing = BACKUP["read_archive"](archive(members), tmp_path)
    assert missing == ["Erdgeschoss"] and not written
    assert Configuration.from_dict(config).floorplans["eg"].image is None


@pytest.mark.parametrize(
    "members",
    [
        {},
        {"other.json": "{}"},
        {"iqalarm_config.json": "[]"},
        {"iqalarm_config.json": "no json"},
        {"iqalarm_config.json": '{"config": {"rooms": {}, "floorplans": {"x": 1}}}'},
    ],
)
def test_foreign_archives_are_rejected(tmp_path, members):
    with pytest.raises(ValueError):
        BACKUP["read_archive"](archive(members), tmp_path)


def test_no_zip_and_broken_images_leave_nothing_behind(tmp_path):
    with pytest.raises(ValueError, match="ZIP"):
        BACKUP["read_archive"](io.BytesIO(b"no archive"), tmp_path)
    config = configuration()
    config["floorplans"]["og"] = {**config["floorplans"]["eg"], "id": "og"}
    config["floorplans"]["og"]["image"] = "b" * 32 + ".png"
    members = {
        "iqalarm_config.json": json.dumps({"config": config}),
        f"floorplans/{IMAGE}": png(),
        f"floorplans/{'b' * 32}.png": b"broken",
    }
    with pytest.raises(ValueError, match="Bild"):
        BACKUP["read_archive"](archive(members), tmp_path)
    assert list(tmp_path.iterdir()) == []
