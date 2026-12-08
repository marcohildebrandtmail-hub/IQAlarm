/* Purely visual floorplan motion timing, hardware-hold equalization, and topology-aware handoff. */

export const MOTION_SOLID_SECONDS = 30;
export const MOTION_FADE_SECONDS = 120;
export const MOTION_HANDOFF_FADE_SECONDS = 10;
export const MOTION_LABEL_EARLY_HIDE_SECONDS = 15;
export const DISARMED_MOTION_COLOR = "#a855f7";
const DEFAULT_SENSOR_HOLD_SECONDS = 10;

function validTimestamp(value, serverTime, at) {
  if (!Number.isFinite(value)) return null;
  if (Number.isFinite(serverTime) && value > serverTime + 0.01) return null;
  const rounding = Number.isFinite(serverTime) ? 0.01 : 0;
  if (at - value < -rounding) return null;
  return value;
}

function isTrackableMotionSensor(sensor, status) {
  if (!sensor || sensor.enabled === false) return false;
  if (!["interior_motion", "interior_mmwave"].includes(sensor.role)) return false;
  if (["change", "press"].includes(sensor.activation_mode)) return false;
  if (status.robot_paused_sensors?.includes(sensor.entity_id)) return false;
  if (status.quarantine?.[sensor.entity_id]) return false;
  return true;
}

function connectedRoomSet(config, roomId) {
  const result = new Set();
  if (!roomId) return result;
  for (const pair of config?.room_connections || []) {
    if (Array.isArray(pair) && pair.length === 2) {
      if (pair[0] === roomId && pair[1] !== roomId) result.add(pair[1]);
      else if (pair[1] === roomId && pair[0] !== roomId) result.add(pair[0]);
    }
  }
  return result;
}

function siblingZoneTransfer(plan, roomId, sourceSensorId, otherSensorId) {
  if (!plan?.room_zones || !roomId) return false;
  const zones = Object.values(plan.room_zones).filter(z => z && z.room_id === roomId && Array.isArray(z.sensor_ids));
  if (zones.length < 2) return false;
  const sourceZones = zones.filter(z => z.sensor_ids.includes(sourceSensorId));
  if (!sourceZones.length) return false;
  const otherZones = zones.filter(z => z.sensor_ids.includes(otherSensorId));
  if (!otherZones.length) return false;
  // Transfer only when the newer sensor belongs to at least one zone the older sensor is NOT in.
  return otherZones.some(z => !z.sensor_ids.includes(sourceSensorId));
}

const TRANSIT_BRIDGE_GRACE_SECONDS = 5;

function roomWasActiveAt(sensors, status, roomId, targetTime, serverTime, at) {
  for (const s of sensors) {
    if (s.room_id !== roomId) continue;
    if (!isTrackableMotionSensor(s, status)) continue;
    const raw = status.raw?.[s.entity_id];
    if (raw == null) continue;
    const trig = validTimestamp(status.last_triggered?.[s.entity_id], serverTime, at);
    const last = validTimestamp(status.last_active?.[s.entity_id], serverTime, at);
    const refTrig = trig ?? last;
    if (refTrig === null || refTrig > targetTime + 0.05) continue;
    if (raw === true) return true;
    if (last !== null && last >= targetTime - TRANSIT_BRIDGE_GRACE_SECONDS) return true;
  }
  return false;
}

function findHandoffTime(panel, sensor, triggeredAt, at, plan) {
  if (triggeredAt === null || !sensor.room_id) return null;
  const status = panel.data?.status || {};
  const config = panel.data?.config || {};
  const serverTime = status.server_time;
  const neighbors = connectedRoomSet(config, sensor.room_id);
  const allPlans = plan ? [plan] : Object.values(config.floorplans || {});
  const sensors = panel._displaySensors ? panel._displaySensors() : Object.values(config.sensors || {});
  let earliest = null;

  for (const other of sensors) {
    if (other.entity_id === sensor.entity_id || !other.room_id) continue;
    if (!isTrackableMotionSensor(other, status)) continue;
    if (status.raw?.[other.entity_id] == null) continue;
    const otherTriggered = validTimestamp(status.last_triggered?.[other.entity_id], serverTime, at);
    if (otherTriggered === null || otherTriggered <= triggeredAt) continue;
    if (at - otherTriggered > MOTION_SOLID_SECONDS + MOTION_FADE_SECONDS) continue;

    let plausible = false;
    if (other.room_id !== sensor.room_id) {
      if (neighbors.has(other.room_id)) {
        plausible = true;
      } else {
        // 2-hop bridge when an intermediate transit room (e.g. hallway Shelly) is still
        // hardware-ON / in its blind window at the time of the return walk and therefore
        // could not emit a fresh off->on edge.
        const otherNeighbors = connectedRoomSet(config, other.room_id);
        for (const mid of neighbors) {
          if (mid === other.room_id || !otherNeighbors.has(mid)) continue;
          if (roomWasActiveAt(sensors, status, mid, otherTriggered, serverTime, at)) {
            plausible = true;
            break;
          }
        }
      }
    } else {
      plausible = allPlans.some(fp => siblingZoneTransfer(fp, sensor.room_id, sensor.entity_id, other.entity_id));
    }
    if (!plausible) continue;
    if (earliest === null || otherTriggered < earliest) earliest = otherTriggered;
  }
  return earliest;
}

export function sensorMotionVisual(panel, sensor, now = Date.now() / 1000, plan = null) {
  const status = panel.data?.status || {};
  if (!isTrackableMotionSensor(sensor, status)) {
    return {active: false, fading: false, intensity: 0, handedOff: false, showLabel: false};
  }
  const id = sensor.entity_id;
  const raw = status.raw?.[id];
  if (raw == null) return {active: false, fading: false, intensity: 0, handedOff: false, showLabel: false};

  const serverTime = status.server_time;
  const at = now + (panel._displayClockOffset || 0);
  const triggeredAt = validTimestamp(status.last_triggered?.[id], serverTime, at);
  const lastActive = validTimestamp(status.last_active?.[id], serverTime, at);
  const refTrigger = triggeredAt ?? lastActive;

  if (raw !== true && lastActive === null) {
    return {active: false, fading: false, intensity: 0, handedOff: false, showLabel: false};
  }

  // Topology-aware handoff to a directly connected room or sibling zone in the same room.
  const handoffAt = findHandoffTime(panel, sensor, refTrigger, at, plan);
  if (handoffAt !== null) {
    const elapsed = Math.max(0, at - handoffAt);
    const remaining = MOTION_HANDOFF_FADE_SECONDS - elapsed;
    if (remaining <= 0) {
      return {active: false, fading: false, intensity: 0, handedOff: true, showLabel: false};
    }
    const intensity = Math.max(0, Math.min(1, remaining / MOTION_HANDOFF_FADE_SECONDS));
    return {active: true, fading: true, intensity, handedOff: true, showLabel: remaining > MOTION_LABEL_EARLY_HIDE_SECONDS};
  }

  // Still actively detecting motion/presence: always solid bright purple with label.
  if (raw === true) {
    return {active: true, fading: false, intensity: 1, handedOff: false, showLabel: true};
  }

  // Equalize hardware hold times (e.g. Hue ~10 s + 20 s = 30 s, Shelly 30 s + 0 s = 30 s).
  const measuredHold = status.sensor_hold?.[id];
  const hwHold = Number.isFinite(measuredHold)
    ? Math.max(0, Math.min(MOTION_SOLID_SECONDS, Number(measuredHold)))
    : (triggeredAt !== null ? DEFAULT_SENSOR_HOLD_SECONDS : 0);
  const extraHold = Math.max(0, MOTION_SOLID_SECONDS - hwHold);
  const solidUntil = triggeredAt !== null
    ? Math.max(triggeredAt + MOTION_SOLID_SECONDS, lastActive + extraHold)
    : lastActive + extraHold;
  const endAt = solidUntil + MOTION_FADE_SECONDS;
  const remaining = endAt - at;

  if (at < solidUntil) {
    return {active: true, fading: false, intensity: 1, handedOff: false, showLabel: remaining > MOTION_LABEL_EARLY_HIDE_SECONDS};
  }
  if (remaining > 0) {
    const intensity = Math.max(0, Math.min(1, remaining / MOTION_FADE_SECONDS));
    return {active: true, fading: true, intensity, handedOff: false, showLabel: remaining > MOTION_LABEL_EARLY_HIDE_SECONDS};
  }
  return {active: false, fading: false, intensity: 0, handedOff: false, showLabel: false};
}

export function mixHex(fromHex, toHex, factor) {
  const t = Math.max(0, Math.min(1, factor));
  const parse = hex => [
    parseInt(hex.slice(1, 3), 16),
    parseInt(hex.slice(3, 5), 16),
    parseInt(hex.slice(5, 7), 16),
  ];
  const a = parse(fromHex), b = parse(toHex);
  const mix = i => Math.round(a[i] + (b[i] - a[i]) * t).toString(16).padStart(2, "0");
  return `#${mix(0)}${mix(1)}${mix(2)}`;
}
