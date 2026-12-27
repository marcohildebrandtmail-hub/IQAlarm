"""Download and restore the configuration with its floorplans as one ZIP file.

The PIN, the credentials of external monitoring, events and camera files are
deliberately not part of the archive.
"""

import json
import tempfile
import zipfile
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.http import KEY_HASS

from .const import DOMAIN, VERSION
from .floorplan_image import prepare_image, write_image

CONFIG_FILE = "iqalarm_config.json"
IMAGE_FOLDER = "floorplans/"
MAX_ARCHIVE = 200 * 1024 * 1024
MAX_CONFIG = 20 * 1024 * 1024
# Stored plans are uncompressed-size bounded PNGs and may exceed the upload limit.
MAX_IMAGE = 100 * 1024 * 1024
MAX_PLANS = 20
_CHUNK = 256 * 1024
_IN_MEMORY = 8 * 1024 * 1024


def write_archive(target, config: dict, images: Path) -> None:
    created = datetime.now(UTC).isoformat(timespec="seconds")
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            CONFIG_FILE,
            json.dumps(
                {"metadata": {"created_at": created, "version": VERSION}, "config": config},
                ensure_ascii=False,
                indent=2,
            ),
        )
        for plan in config["floorplans"].values():
            if plan.get("image") and (images / plan["image"]).is_file():
                archive.write(
                    images / plan["image"], IMAGE_FOLDER + plan["image"], zipfile.ZIP_STORED
                )
    target.seek(0)


def _read_member(archive: zipfile.ZipFile, name: str, limit: int) -> bytes:
    with archive.open(name) as member:
        payload = member.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("Die Sicherung enthält eine zu große Datei")
    return payload


def read_archive(source, images: Path) -> tuple[dict, list[str], list[str]]:
    """Return configuration, newly written image files and plans without an image."""
    written: list[str] = []
    missing: list[str] = []
    try:
        with zipfile.ZipFile(source) as archive:
            names = set(archive.namelist())
            if CONFIG_FILE not in names:
                raise ValueError("Die Datei ist keine IQAlarm-Sicherung")
            data = json.loads(_read_member(archive, CONFIG_FILE, MAX_CONFIG))
            config = data.get("config") if isinstance(data, dict) else None
            if not isinstance(config, dict) or not isinstance(config.get("rooms"), dict):
                raise ValueError("Die Datei ist keine IQAlarm-Sicherung")
            plans = config.get("floorplans") or {}
            if not isinstance(plans, dict) or len(plans) > MAX_PLANS:
                raise ValueError("Die Sicherung enthält ungültige Grundrisse")
            for key, plan in plans.items():
                if not isinstance(plan, dict):
                    raise ValueError("Die Sicherung enthält ungültige Grundrisse")
                image = plan.get("image")
                if not image:
                    continue
                # scripts/backup_config.py puts the plan id in front of the name.
                member = next(
                    (
                        name
                        for name in (f"{IMAGE_FOLDER}{image}", f"{IMAGE_FOLDER}{key}_{image}")
                        if name in names
                    ),
                    None,
                )
                if member is None:
                    plan["image"] = None
                    missing.append(str(plan.get("name", key)))
                    continue
                pixels, width, height = prepare_image(
                    _read_member(archive, member, MAX_IMAGE), MAX_IMAGE
                )
                # Never use a file name from the archive.
                filename = uuid4().hex + ".png"
                write_image(images, filename, pixels)
                written.append(filename)
                plan.update(image=filename, width=width, height=height)
            return config, written, missing
    except Exception as err:
        remove_images(images, written)
        if isinstance(err, (zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError)) or (
            isinstance(err, (RuntimeError, NotImplementedError, EOFError))
        ):
            raise ValueError("Die Sicherung ist beschädigt oder keine ZIP-Datei") from err
        raise


def remove_images(images: Path, names: list[str]) -> None:
    for name in names:
        (images / name).unlink(missing_ok=True)


class IQAlarmBackupView(HomeAssistantView):
    url = "/api/iqalarm/backup"
    name = "api:iqalarm:backup"
    requires_auth = True

    def _instance(self, request):
        if not request["hass_user"].is_admin:
            raise web.HTTPForbidden()
        instance = request.app[KEY_HASS].data.get(DOMAIN, {}).get("runtime")
        if instance is None:
            raise web.HTTPNotFound()
        return instance

    async def get(self, request):
        instance = self._instance(request)
        hass = instance.hass
        images = Path(hass.config.path(".iqalarm_floorplans"))
        with tempfile.SpooledTemporaryFile(max_size=_IN_MEMORY) as archive:
            async with instance.lock:  # No image may be replaced while it is copied.
                config = deepcopy(instance.config.to_dict())
                await hass.async_add_executor_job(write_archive, archive, config, images)
            stamp = datetime.now().strftime("%Y-%m-%d")
            response = web.StreamResponse(
                headers={
                    "Content-Type": "application/zip",
                    "Content-Disposition": f'attachment; filename="iqalarm-sicherung-{stamp}.zip"',
                    "Cache-Control": "private, no-store",
                    "X-Content-Type-Options": "nosniff",
                }
            )
            await response.prepare(request)
            while chunk := await hass.async_add_executor_job(archive.read, _CHUNK):
                await response.write(chunk)
            await response.write_eof()
            return response

    async def post(self, request):
        instance = self._instance(request)
        hass = instance.hass
        images = Path(hass.config.path(".iqalarm_floorplans"))
        try:
            revision = int(request.headers.get("X-IQAlarm-Revision", "-1"))
            if instance.engine.reactions_enabled or revision != instance.config.revision:
                raise ValueError("Anlage aktiv oder Konfiguration geändert; bitte neu laden")
            with tempfile.SpooledTemporaryFile(max_size=_IN_MEMORY) as upload:
                size = 0
                async for chunk in request.content.iter_chunked(_CHUNK):
                    size += len(chunk)
                    if size > MAX_ARCHIVE:
                        raise web.HTTPRequestEntityTooLarge(max_size=MAX_ARCHIVE, actual_size=size)
                    await hass.async_add_executor_job(upload.write, chunk)
                config, written, missing = await hass.async_add_executor_job(
                    read_archive, upload, images
                )
            try:
                await instance.update_config(config, revision)
            except Exception:
                await hass.async_add_executor_job(remove_images, images, written)
                raise
            return self.json({**instance.snapshot(), "missing_images": missing})
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OSError,
            HomeAssistantError,
        ) as err:
            message = str(err) if isinstance(err, (ValueError, HomeAssistantError)) else ""
            return self.json(
                {"message": message or "Die Sicherung konnte nicht eingelesen werden"},
                status_code=400,
            )
