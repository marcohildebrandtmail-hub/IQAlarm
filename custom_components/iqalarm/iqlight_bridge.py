"""Room and light-group bridge from IQLight to IQAlarm.

Kept free of Home Assistant imports so the matching and timer summarization
can be tested directly alongside the independent correlation engine.
"""

from __future__ import annotations

import math
import re
from typing import Any

_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_STOP_WORDS = frozenset({"und", "der", "die", "das", "im", "am", "mit", "zimmer", "raum"})
_UMLAUTS = (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss"))
_KNOWN_SOURCES = frozenset({"switch", "contact", "motion", "mode", "scene", "other", "base"})


def _norm(text: Any) -> str:
    raw = str(text or "").strip().lower()
    for src, dst in _UMLAUTS:
        raw = raw.replace(src, dst)
    return _NON_ALNUM.sub(" ", raw).strip()


def _tokens(text: Any) -> set[str]:
    out: set[str] = set()
    for word in _norm(text).split():
        if len(word) >= 2 and word not in _STOP_WORDS:
            out.add(word)
            if len(word) >= 5 and word.endswith("s"):
                out.add(word[:-1])
    return out


def _as_dict(obj: Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    return to_dict() if callable(to_dict) else {}


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _alarm_inputs_by_room(config: dict[str, Any]) -> dict[str, set[str]]:
    rooms = config.get("rooms") or {}
    out: dict[str, set[str]] = {str(rid): set() for rid in rooms}
    for sensor in (config.get("sensors") or {}).values():
        s = _as_dict(sensor)
        eid = s.get("entity_id")
        if not isinstance(eid, str) or not eid:
            continue
        rid = s.get("room_id")
        if isinstance(rid, str) and rid in out:
            out[rid].add(eid)
        for front in s.get("front_of") or ():
            if isinstance(front, str) and front in out:
                out[front].add(eid)
    for window in (config.get("windows") or {}).values():
        w = _as_dict(window)
        rid = w.get("room_id")
        if not isinstance(rid, str) or rid not in out:
            continue
        candidates = [
            w.get("contact_entity_id"),
            *(w.get("handle_entity_ids") or ()),
            w.get("lock_entity_id"),
            w.get("availability_entity_id"),
        ]
        for eid in candidates:
            if isinstance(eid, str) and eid:
                out[rid].add(eid)
    return out


def _effective_alarm_area(
    room: dict[str, Any],
    room_inputs: set[str],
    entity_areas: dict[str, str],
) -> str | None:
    explicit = room.get("area_id")
    if isinstance(explicit, str) and explicit:
        return explicit
    if not room_inputs or not entity_areas:
        return None
    counts: dict[str, int] = {}
    for eid in room_inputs:
        area = entity_areas.get(eid)
        if isinstance(area, str) and area:
            counts[area] = counts.get(area, 0) + 1
    if not counts:
        return None
    best_area, best_count = max(counts.items(), key=lambda item: item[1])
    total = sum(counts.values())
    return best_area if best_count * 2 > total else None


def _light_room_inputs(room: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for key in ("motion_sensors", "switches", "windows"):
        for eid in room.get(key) or ():
            if isinstance(eid, str) and eid:
                out.add(eid)
    return out


def _group_inputs(light_room: dict[str, Any], group: dict[str, Any]) -> set[str]:
    if "motion_sensors" in group or "switches" in group:
        return {
            eid
            for key in ("motion_sensors", "switches")
            for eid in (group.get(key) or ())
            if isinstance(eid, str) and eid
        }
    lights = {eid for eid in (group.get("lights") or ()) if isinstance(eid, str) and eid}
    if not lights:
        return set()
    all_lights = [eid for eid in (light_room.get("lights") or ()) if isinstance(eid, str)]
    motion_targets = light_room.get("motion_targets") or {}
    switch_targets = light_room.get("switch_targets") or {}
    inputs: set[str] = set()
    for sensor in light_room.get("motion_sensors") or ():
        targets = motion_targets.get(sensor, all_lights)
        if lights.intersection(targets):
            inputs.add(sensor)
    for switch in light_room.get("switches") or ():
        targets = switch_targets.get(switch, all_lights)
        if lights.intersection(targets):
            inputs.add(switch)
    return inputs


def match_rooms(
    config: Any,
    iqlight_rooms: list[dict[str, Any]],
    *,
    entity_areas: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Map IQAlarm room_id -> matching IQLight room dict without user config."""
    cfg = _as_dict(config)
    raw_rooms = cfg.get("rooms") or {}
    alarm_rooms = [_as_dict(r) for r in raw_rooms.values() if _as_dict(r).get("id")]
    light_rooms = [r for r in iqlight_rooms if isinstance(r, dict) and r.get("id")]
    if not alarm_rooms or not light_rooms:
        return {}

    areas_map = entity_areas or {}
    inputs_by_room = _alarm_inputs_by_room(cfg)
    alarm_areas = {
        r["id"]: _effective_alarm_area(r, inputs_by_room.get(r["id"], set()), areas_map)
        for r in alarm_rooms
    }

    light_area_counts: dict[str, int] = {}
    for lr in light_rooms:
        area = lr.get("area_id")
        if not lr.get("automation_room") and isinstance(area, str) and area:
            light_area_counts[area] = light_area_counts.get(area, 0) + 1

    alarm_area_counts: dict[str, int] = {}
    for area in alarm_areas.values():
        if area:
            alarm_area_counts[area] = alarm_area_counts.get(area, 0) + 1

    matched: dict[str, dict[str, Any]] = {}

    # Pass 1: Exact normalized name (including 0-light rooms so they do not fall through)
    # or unique 1:1 Home Assistant area_id.
    for ar in alarm_rooms:
        arid = str(ar["id"])
        aname = _norm(ar.get("name"))
        for lr in light_rooms:
            if aname and _norm(lr.get("name")) == aname:
                matched[arid] = lr
                break
        if arid in matched:
            continue
        area = alarm_areas.get(arid)
        if area and light_area_counts.get(area) == 1 and alarm_area_counts.get(area) == 1:
            for lr in light_rooms:
                if not lr.get("automation_room") and lr.get("area_id") == area:
                    matched[arid] = lr
                    break

    # Pass 2: Whole-word token subset (e.g. "Elternbad" / "Dusche" -> "Elternbad & Dusche",
    # "Sophie" -> "Sophies Zimmer", "Terrasse" -> "Terrasse & Garten").
    for ar in alarm_rooms:
        arid = str(ar["id"])
        if arid in matched:
            continue
        atoks = _tokens(ar.get("name"))
        if not atoks:
            continue
        asens = inputs_by_room.get(arid, set())
        candidates: list[tuple[int, int, dict[str, Any]]] = []
        for lr in light_rooms:
            if lr.get("automation_room"):
                continue
            ltoks = _tokens(lr.get("name"))
            if atoks <= ltoks:
                overlap = len(asens & _light_room_inputs(lr))
                candidates.append((overlap, -len(ltoks), lr))
        if candidates:
            candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            matched[arid] = candidates[0][2]

    # Pass 3: Unclaimed IQLight rooms with lights that share sensors/switches.
    claimed_light_ids = {str(lr["id"]) for lr in matched.values()}
    for ar in alarm_rooms:
        arid = str(ar["id"])
        if arid in matched:
            continue
        asens = inputs_by_room.get(arid, set())
        if not asens:
            continue
        best: tuple[tuple[float, int], dict[str, Any]] | None = None
        for lr in light_rooms:
            lrid = str(lr["id"])
            if lr.get("automation_room") or not lr.get("lights") or lrid in claimed_light_ids:
                continue
            l_inputs = _light_room_inputs(lr)
            shared = asens & l_inputs
            if shared:
                score = (len(shared) / max(1, len(l_inputs)), len(shared))
                if best is None or score > best[0]:
                    best = (score, lr)
        if best is not None:
            matched[arid] = best[1]

    return matched


def summarize_groups(
    groups: list[dict[str, Any]],
    *,
    clock_offset: float = 0.0,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Collapse active IQLight control groups of a room into one floorplan badge state."""
    best_key: tuple[int, float] | None = None
    best_summary: dict[str, Any] | None = None

    for group in groups:
        if not isinstance(group, dict):
            continue
        on = [eid for eid in (group.get("lights_on") or ()) if isinstance(eid, str) and eid]
        if not on:
            continue
        base_set = {eid for eid in (group.get("base_lights") or ()) if isinstance(eid, str)}
        non_base = [eid for eid in on if eid not in base_set]
        if not non_base:
            candidates = [("base", False, None, None, None)]
        else:
            raw_source = str(group.get("source") or "other")
            source = (
                "other" if raw_source == "base" or raw_source not in _KNOWN_SOURCES else raw_source
            )
            motion_active = bool(group.get("motion")) if source == "motion" else False
            raw_off_at = (
                _finite(group.get("off_at")) if source == "motion" and not motion_active else None
            )
            if raw_off_at is not None and now is not None and raw_off_at <= now:
                raw_off_at = None
            off_action = (
                str(group["off_action"])
                if isinstance(group.get("off_action"), str) and group.get("off_action")
                else None
            )
            off_minutes = _finite(group.get("off_minutes")) if source == "motion" else None
            if (
                source == "motion"
                and not motion_active
                and raw_off_at is None
                and off_action != "keep"
            ):
                source = "other"
            candidates = [(source, motion_active, raw_off_at, off_minutes, off_action)]

        for source, motion_active, raw_off_at, off_minutes, off_action in candidates:
            if source == "switch":
                rank, tie = 60, 0.0
            elif source == "contact":
                rank, tie = 50, 0.0
            elif source == "motion" and (motion_active or off_action == "keep"):
                rank, tie = 40, off_minutes or 0.0
            elif source == "motion" and raw_off_at is not None:
                rank, tie = 30, raw_off_at
            elif source in ("mode", "scene", "other"):
                rank, tie = 20, 0.0
            else:
                rank, tie = 10, 0.0

            key = (rank, tie)
            if best_key is None or key > best_key:
                best_key = key
                aligned_off_at = (
                    round(raw_off_at + clock_offset, 2) if raw_off_at is not None else None
                )
                best_summary = {
                    "source": source,
                    "motion": motion_active,
                    "off_at": aligned_off_at,
                    "off_minutes": round(off_minutes, 2) if off_minutes is not None else None,
                    "off_action": off_action,
                }

    return best_summary


def match_room_lights(
    config: Any,
    iqlight_snapshot: dict[str, Any] | None,
    *,
    entity_areas: dict[str, str] | None = None,
    clock_offset: float = 0.0,
    now: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Return active IQLight summaries keyed by IQAlarm room_id."""
    if not isinstance(iqlight_snapshot, dict):
        return {}
    raw_rooms = iqlight_snapshot.get("rooms")
    room_status = iqlight_snapshot.get("room_status")
    if not isinstance(raw_rooms, list) or not isinstance(room_status, dict):
        return {}

    cfg = _as_dict(config)
    matched = match_rooms(cfg, raw_rooms, entity_areas=entity_areas)
    if not matched:
        return {}

    inputs_by_alarm_room = _alarm_inputs_by_room(cfg)
    by_light_room: dict[str, list[str]] = {}
    for arid, lr in matched.items():
        by_light_room.setdefault(str(lr["id"]), []).append(arid)

    result: dict[str, dict[str, Any]] = {}
    for lrid, alarm_room_ids in by_light_room.items():
        lr = matched[alarm_room_ids[0]]
        status = room_status.get(lrid)
        if not isinstance(status, dict):
            continue
        # IQLight splits control groups per light for display only. An explicit []
        # means all lights moved away; even a room without controls can receive them.
        if "display_groups" in status:
            groups = status["display_groups"]
        elif lr.get("lights"):
            groups = status.get("groups")
        else:
            continue
        if not isinstance(groups, list):
            continue
        groups = [group for group in groups if isinstance(group, dict)]
        if not groups:
            continue

        if len(alarm_room_ids) == 1:
            selected_map = {alarm_room_ids[0]: groups}
        else:
            group_inputs = [_group_inputs(lr, g) for g in groups]
            direct_claims: dict[str, list[int]] = {}
            claimed_indices: set[int] = set()
            for arid in alarm_room_ids:
                asens = inputs_by_alarm_room.get(arid, set())
                hits = [idx for idx, gin in enumerate(group_inputs) if asens & gin]
                if hits:
                    direct_claims[arid] = hits
                    claimed_indices.update(hits)
            unclaimed = [idx for idx in range(len(groups)) if idx not in claimed_indices]
            selected_map = {}
            for arid in alarm_room_ids:
                if arid in direct_claims:
                    indices = direct_claims[arid]
                elif unclaimed:
                    indices = unclaimed
                else:
                    indices = list(range(len(groups)))
                selected_map[arid] = [groups[i] for i in indices]

        for arid, selected_groups in selected_map.items():
            summary = summarize_groups(selected_groups, clock_offset=clock_offset, now=now)
            if summary is not None:
                result[arid] = summary

    return result
