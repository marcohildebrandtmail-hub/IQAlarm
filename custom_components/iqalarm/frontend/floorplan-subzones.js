/* Purely visual sub-zones inside rooms on a floorplan; never affects alarm logic. */
import {roomVisualCenter} from "./floorplan-rooms.js?v=2.19.0";
import {DISARMED_MOTION_COLOR, mixHex, sensorMotionVisual} from "./floorplan-motion.js?v=2.19.0";

const RECOGNITION_FADE_SECONDS = 1.5;
const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const fmtOpacity = value => {
  const clamped = Math.max(0, Math.min(1, value));
  if (clamped <= 0.001) return "0";
  return String(Math.round(clamped * 1000) / 1000).replace(/^0\./, ".");
};

export const SUBZONE_VIEW_CSS = `
.plan-wrap .room-subzone-live{pointer-events:none}
.plan-wrap .room-subzone-edit{cursor:pointer}
.plan-wrap .room-subzone-edit polygon{fill:#a855f730;stroke:#c084fc;stroke-width:2;stroke-dasharray:6 4;vector-effect:non-scaling-stroke}
.plan-wrap .room-subzone-edit.selected polygon{fill:#38bdf844;stroke:#38bdf8;stroke-width:3;stroke-dasharray:none}
.plan-wrap .room-subzone-edit text{fill:#f8fafc;stroke:#07101d;stroke-width:3px;font-weight:700;pointer-events:none}
`;

export const SUBZONE_EDITOR_CSS = `
.plan-room-zones{margin-top:14px;padding:14px;border:1px solid var(--iq-border);border-radius:12px}
.plan-room-zones summary{cursor:pointer;font-weight:650}
.subzone-sensors{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:8px;margin-top:8px}
`;

export function planRoomZones(plan, roomId = null) {
  const entries = Object.values(plan?.room_zones || {}).filter(
    zone => zone && Array.isArray(zone.points) && zone.points.length >= 3 && (!roomId || zone.room_id === roomId)
  );
  return entries.sort((a, b) => (a.room_id || "").localeCompare(b.room_id || "", "de") || (a.name || "").localeCompare(b.name || "", "de"));
}

function setActivity(map, id, severity, intensity = 1, fading = false, color = null) {
  if (!id || !severity || intensity <= 0) return;
  const prev = map.get(id);
  if (!prev) {
    map.set(id, {severity, intensity, fading, color});
    return;
  }
  if (prev.severity === "alert" && severity !== "alert") return;
  if (severity === "alert" && prev.severity !== "alert") {
    map.set(id, {severity, intensity, fading, color});
    return;
  }
  if (prev.color === "#ef4444" && color !== "#ef4444") return;
  if (
    (color === "#ef4444" && prev.color !== "#ef4444") ||
    intensity > prev.intensity ||
    (intensity === prev.intensity && !fading && prev.fading)
  ) {
    map.set(id, {severity, intensity, fading, color});
  }
}

function collectRecognition(recognition) {
  const severities = new Map();
  let hasUnzonedAlert = false;
  let hasUnzonedWarn = false;
  const hasConfirmedAlarm = Boolean(recognition?.confirmed);
  for (const source of recognition?.sources || []) {
    const severity = ["interior_motion", "interior_mmwave", "perimeter_camera"].includes(source.role) ? "alert" : "warn";
    if (source.entity_id) setActivity(severities, source.entity_id, severity, 1, false, severity === "alert" ? "#ef4444" : "#f59e0b");
    else if (severity === "alert") hasUnzonedAlert = true;
    else hasUnzonedWarn = true;
  }
  if (recognition?.faults) hasUnzonedWarn = true;
  return {severities, hasUnzonedAlert, hasUnzonedWarn, hasConfirmedAlarm};
}

function collectLiveRoomSensors(panel, room, now, plan) {
  const status = panel.data.status?.rooms?.[room] || {};
  const isArmed = Boolean(panel.data.status?.active);
  const settings = panel.data.config?.settings || {};
  const showMotion = isArmed || (settings.floorplan_disarmed_motion ?? true);
  const showContact = isArmed || (settings.floorplan_disarmed_contacts ?? true);
  const showLock = isArmed || (settings.floorplan_disarmed_locks ?? false);
  const showCamera = isArmed || (settings.floorplan_disarmed_cameras ?? true);
  const motionColor = isArmed ? "#ef4444" : DISARMED_MOTION_COLOR;
  const sensors = panel._displaySensors();
  const roomSensors = sensors.filter(s => s.room_id === room);
  const frontSensors = sensors.filter(s => s.front_of?.includes(room));
  const allSensors = [...roomSensors, ...frontSensors];
  const raw = panel.data.status?.raw || {};
  const severities = new Map();

  if (showCamera) {
    const activePerimeterIds = (status.persons || []).concat(
      allSensors.filter(s => (s.role === "perimeter_camera" || s.role === "perimeter_sensor") && raw[s.entity_id] === true).map(s => s.entity_id)
    );
    for (const id of new Set(activePerimeterIds)) {
      const s = panel._sensorRecord(id);
      if (!s || s.enabled === false || raw[s.entity_id] !== true) continue;
      const isCam = s.role === "perimeter_camera";
      setActivity(severities, id, isCam ? "alert" : "warn", 1, false, isCam ? "#ef4444" : "#f59e0b");
    }
  }

  if (showContact) {
    for (const id of status.open || []) {
      const s = panel._sensorRecord(id);
      if (s ? s.role === "entry_contact" : !id.startsWith("lock.")) setActivity(severities, id, "warn", 1, false, "#f59e0b");
    }
  }

  if (showLock) {
    for (const id of status.open || []) {
      const s = panel._sensorRecord(id);
      if (s ? s.role === "lock_contact" : id.startsWith("lock.")) setActivity(severities, id, "warn", 1, false, "#f59e0b");
    }
  }

  if (showMotion) {
    for (const id of status.motion || []) {
      const s = panel._sensorRecord(id);
      if (!s || ["change", "press"].includes(s.activation_mode) || s.sensor_kind === "light_switch") {
        setActivity(severities, id, "alert", 1, false, motionColor);
      }
    }
    for (const s of roomSensors) {
      if (["change", "press"].includes(s.activation_mode) || !["interior_motion", "interior_mmwave"].includes(s.role)) continue;
      const visual = sensorMotionVisual(panel, s, now, plan);
      if (visual.active) setActivity(severities, s.entity_id, "alert", visual.intensity, visual.fading, motionColor);
    }
  }

  for (const id of status.quarantined || []) setActivity(severities, id, "warn", 1, false, "#f59e0b");

  return {
    severities,
    hasUnzonedAlert: false,
    hasUnzonedWarn: false,
    hasConfirmedAlarm: Boolean(status.confirmed && isArmed),
  };
}

function zoneActivity(zone, severities) {
  let alert = null;
  let warn = null;
  for (const sensorId of zone.sensor_ids || []) {
    const entry = severities.get(sensorId);
    if (!entry) continue;
    if (entry.severity === "alert") {
      if (
        !alert ||
        (entry.color === "#ef4444" && alert.color !== "#ef4444") ||
        (entry.color === alert.color && (entry.intensity > alert.intensity || (entry.intensity === alert.intensity && !entry.fading && alert.fading)))
      ) {
        alert = entry;
      }
    } else if (entry.severity === "warn") {
      if (!warn || entry.intensity > warn.intensity) warn = entry;
    }
  }
  return alert || warn;
}

function unzonedRoomActivity(activity, zonedIds) {
  if (activity.hasConfirmedAlarm || activity.hasUnzonedAlert) {
    return {alert: {severity: "alert", intensity: 1, fading: false, color: "#ef4444"}, warn: null};
  }
  let alert = null;
  let warn = activity.hasUnzonedWarn ? {severity: "warn", intensity: 1, fading: false, color: "#f59e0b"} : null;
  for (const [id, entry] of activity.severities.entries()) {
    if (zonedIds.has(id)) continue;
    if (entry.severity === "alert") {
      if (
        !alert ||
        (entry.color === "#ef4444" && alert.color !== "#ef4444") ||
        (entry.color === alert.color && (entry.intensity > alert.intensity || (entry.intensity === alert.intensity && !entry.fading && alert.fading)))
      ) {
        alert = entry;
      }
    } else if (entry.severity === "warn") {
      if (!warn || entry.intensity > warn.intensity) warn = entry;
    }
  }
  return {alert, warn};
}

export function evaluateRoomZones(panel, plan, room, now, presentation) {
  const zones = planRoomZones(plan, room);
  if (!zones.length) return {roomPresentation: presentation, zoneStates: []};

  const status = panel.data.status?.rooms?.[room] || {};
  const isArmed = Boolean(panel.data.status?.active);
  const settings = panel.data.config?.settings || {};
  const timed = isArmed && Object.hasOwn(status, "recognitions");
  const recognition = timed ? panel._armedRoomRecognition(room, now) : null;
  const remaining = recognition?.expires_at == null ? null : Math.max(0, recognition.expires_at - now - (panel._displayClockOffset || 0));
  const fading = Boolean(timed && remaining !== null && remaining <= RECOGNITION_FADE_SECONDS);
  const activity = timed ? collectRecognition(recognition) : collectLiveRoomSensors(panel, room, now, plan);
  const fallbackActivity = fading ? collectRecognition(panel._armedRoomRecognition(room, now + remaining + 0.00001)) : null;
  const allowAnim = isArmed ? (settings.floorplan_armed_animation ?? true) : (settings.floorplan_disarmed_animation ?? false);
  const zonedIds = new Set(zones.flatMap(zone => zone.sensor_ids || []));

  const zoneStates = zones.map(zone => {
    const current = zoneActivity(zone, activity.severities);
    const next = fading ? zoneActivity(zone, fallbackActivity.severities) : current;
    const effective = fading ? next : current;
    const intensity = effective ? effective.intensity : 0;
    const visible = intensity > 0;
    const activeEntry = effective || current;
    const color = activeEntry?.color || (activeEntry?.severity === "warn" ? "#f59e0b" : (isArmed ? "#ef4444" : DISARMED_MOTION_COLOR));
    const isFading = Boolean(fading || effective?.fading);
    const animClass = visible && !isFading && allowAnim ? " anim-pulse" : "";
    const fadeSeconds = timed
      ? (fading ? remaining : current ? RECOGNITION_FADE_SECONDS : 0)
      : (effective?.fading ? 1.05 : RECOGNITION_FADE_SECONDS);
    return {zone, visible, intensity, color, animClass, fadeSeconds};
  });

  const currentRoom = unzonedRoomActivity(activity, zonedIds);
  const nextRoom = fading ? unzonedRoomActivity(fallbackActivity, zonedIds) : currentRoom;
  const activeRoom = fading ? nextRoom : currentRoom;
  let roomColor = "#14b8a6";
  let roomBaseColor = "#14b8a6";
  let roomOverlayColor = null;
  let roomOverlayIntensity = 0;
  let roomGlowOpacity = ".14";
  let roomHasBreach = false;
  let roomActiveAlert = false;
  let roomFading = fading;
  if (activeRoom.alert) {
    roomHasBreach = true;
    roomActiveAlert = true;
    const alertColor = activeRoom.alert.color || "#ef4444";
    roomBaseColor = activeRoom.warn ? "#f59e0b" : "#14b8a6";
    if (!timed && alertColor === DISARMED_MOTION_COLOR) {
      roomOverlayColor = DISARMED_MOTION_COLOR;
      roomOverlayIntensity = activeRoom.alert.intensity;
      roomColor = activeRoom.alert.intensity >= 0.999 ? DISARMED_MOTION_COLOR : mixHex(roomBaseColor, DISARMED_MOTION_COLOR, activeRoom.alert.intensity);
    } else {
      roomColor = activeRoom.alert.intensity >= 0.999 ? alertColor : mixHex(roomBaseColor, alertColor, activeRoom.alert.intensity);
    }
    roomGlowOpacity = fmtOpacity(0.14 + 0.12 * activeRoom.alert.intensity);
    if (activeRoom.alert.fading) roomFading = true;
  } else if (activeRoom.warn) {
    roomActiveAlert = true;
    roomColor = "#f59e0b";
    roomBaseColor = "#f59e0b";
    roomGlowOpacity = ".26";
  }
  const roomAnimClass = roomActiveAlert && !roomFading && allowAnim ? " anim-pulse" : "";
  const roomPresentation = {
    ...presentation,
    hasBreach: roomHasBreach,
    activeAlert: roomActiveAlert,
    animClass: roomAnimClass,
    color: roomColor,
    baseColor: roomBaseColor,
    overlayColor: roomOverlayColor,
    overlayIntensity: roomOverlayIntensity,
    glowOpacity: roomGlowOpacity,
    fillId: roomHasBreach ? "alert" : roomActiveAlert ? "warn" : "ok",
    fadeSeconds: timed ? presentation.fadeSeconds : (roomFading ? 1.05 : RECOGNITION_FADE_SECONDS),
  };

  return {roomPresentation, zoneStates};
}

export function roomZoneLiveSVG(plan, zone, state) {
  const width = plan.width || 1000, height = plan.height || 600;
  const ptsAttr = zone.points.map(([x, y]) => `${Math.round(x * width * 10) / 10},${Math.round(y * height * 10) / 10}`).join(" ");
  const intensity = state.visible ? (state.intensity ?? 1) : 0;
  const glowFill = fmtOpacity(0.32 * intensity);
  const glowStroke = fmtOpacity(0.36 * intensity);
  const mainFill = fmtOpacity(0.24 * intensity);
  const mainStroke = fmtOpacity(0.95 * intensity);
  return `<g data-room-zone="${esc(zone.id)}" data-zone-room="${esc(zone.room_id)}" class="room-subzone-live" style="--room-fade-duration:${state.fadeSeconds ?? 1.5}s"><polygon class="room-glow room-subzone-glow${state.animClass}" points="${ptsAttr}" fill="${state.color}" fill-opacity="${glowFill}" stroke="${state.color}" stroke-width="${intensity > 0 ? 7 : 0}" stroke-opacity="${glowStroke}" stroke-linejoin="round" vector-effect="non-scaling-stroke"/><polygon class="room-subzone-fill" points="${ptsAttr}" fill="${state.color}" fill-opacity="${mainFill}" stroke="${state.color}" stroke-width="2.5" stroke-opacity="${mainStroke}" stroke-linejoin="round" vector-effect="non-scaling-stroke"/></g>`;
}

export function roomZoneEditorSVG(plan, panel, scale = 1) {
  const zones = planRoomZones(plan);
  if (!zones.length) return "";
  const width = plan.width || 1000;
  const height = plan.height || 600;
  const fontSize = Math.max(10, Math.min(18, Math.max(width, height) * scale * 0.016));
  return zones.map(zone => {
    const selected = panel._subZoneId === zone.id;
    const ptsAttr = zone.points.map(([x, y]) => `${Math.round(x * width * 10) / 10},${Math.round(y * height * 10) / 10}`).join(" ");
    const center = roomVisualCenter(zone.points);
    const cx = Math.round(center[0] * width * 10) / 10;
    const cy = Math.round(center[1] * height * 10) / 10;
    return `<g data-room-zone-edit="${esc(zone.id)}" class="room-subzone-edit${selected ? " selected" : ""}" role="button" tabindex="0" aria-label="Raumzone ${esc(zone.name)} bearbeiten"><polygon points="${ptsAttr}"/><text x="${cx}" y="${cy}" text-anchor="middle" dominant-baseline="central" font-size="${Math.round(fontSize * 10) / 10}">${esc(zone.name)}</text></g>`;
  }).join("");
}

export function roomZoneEditor(panel, plan) {
  const rooms = panel.data.config.rooms || {};
  const planRoomIds = Object.keys(plan.zones || {}).filter(id => rooms[id]);
  const availableRooms = (planRoomIds.length ? planRoomIds.map(id => rooms[id]) : Object.values(rooms))
    .slice()
    .sort((a, b) => a.name.localeCompare(b.name, "de"));
  const zones = planRoomZones(plan);
  const activeRoom = panel._subZoneRoom && rooms[panel._subZoneRoom] ? panel._subZoneRoom : (availableRooms[0]?.id || "");
  const sensors = activeRoom ? panel._orderedSensors(activeRoom) : [];
  const selectedSensors = new Set(panel._subZoneSensors || []);
  const points = panel._subZonePoints || [];
  const editing = Boolean(panel._subZoneId && plan.room_zones?.[panel._subZoneId]);

  const editorControls = panel._roomZoneMode ? `
    <div class="form-grid" style="margin-top:14px">
      <label class="field">Raum
        <select id="subzone-room" data-config>
          ${availableRooms.map(r => `<option value="${esc(r.id)}"${r.id === activeRoom ? " selected" : ""}>${esc(r.name)}</option>`).join("") || '<option value="">Kein Raum vorhanden</option>'}
        </select>
      </label>
      <label class="field">Zonenname
        <input id="subzone-name" maxlength="100" value="${esc(panel._subZoneName || "")}" placeholder="z. B. Bett links" data-config>
      </label>
      <div class="wide">
        <strong>Sensoren dieser Zone</strong>
        ${sensors.length ? `<div class="subzone-sensors">${sensors.map(s => `<label class="check"><input type="checkbox" data-subzone-sensor value="${esc(s.entity_id)}"${selectedSensors.has(s.entity_id) ? " checked" : ""} data-config><span>${esc(s.name || s.entity_id)}</span></label>`).join("")}</div>` : "<p>Diesem Raum sind noch keine Sensoren zugeordnet.</p>"}
      </div>
    </div>
    <div class="row" style="margin-top:14px">
      <button type="button" class="primary" data-command="room-zone-save" data-config>${editing ? "Zone aktualisieren" : "Zone speichern"}</button>
      <button type="button" data-command="room-zone-undo" data-config ${!points.length ? "disabled" : ""}>Letzter Punkt zurück</button>
      <button type="button" data-command="room-zone-clear" data-config ${!points.length ? "disabled" : ""}>Neu zeichnen</button>
      ${editing ? `<button type="button" data-command="room-zone-new" data-config>Neue Zone</button><button type="button" class="danger" data-command="room-zone-delete" data-id="${esc(panel._subZoneId)}" data-config>Zone löschen</button>` : ""}
      <span class="muted" id="subzone-points-status">${points.length < 3 ? `Eckpunkte im Grundriss anklicken (${points.length}/3)` : `${points.length} Eckpunkte gesetzt`}</span>
    </div>
  ` : "";

  const listHtml = zones.length
    ? zones.map(zone => {
      const roomName = rooms[zone.room_id]?.name || zone.room_id;
      const count = (zone.sensor_ids || []).length;
      return `<div class="row between"><span><strong>${esc(roomName)}</strong> · ${esc(zone.name)} <span class="muted">(${count} ${count === 1 ? "Sensor" : "Sensoren"})</span></span><div class="row"><button type="button" class="small" data-command="room-zone-edit" data-id="${esc(zone.id)}" data-config>Bearbeiten</button><button type="button" class="small danger" data-command="room-zone-delete" data-id="${esc(zone.id)}" data-config>Entfernen</button></div></div>`;
    }).join("")
    : "<p>Noch keine Raumzonen angelegt.</p>";

  return `<details class="plan-room-zones"${panel._roomZoneMode ? " open" : ""}><summary>Raumzonen · ${zones.length}</summary><p>Optische Teilbereiche innerhalb eines Raums für den Live-Grundriss. Raumzonen greifen nicht in die Alarmlogik ein.</p><div class="row" style="margin-top:12px"><button type="button" class="${panel._roomZoneMode ? "primary" : ""}" data-command="room-zone-mode" aria-pressed="${Boolean(panel._roomZoneMode)}" data-config>${panel._roomZoneMode ? "Raumzonen beenden" : "Raumzonen bearbeiten"}</button></div>${editorControls}<div class="checks" style="margin-top:14px">${listHtml}</div></details>`;
}
