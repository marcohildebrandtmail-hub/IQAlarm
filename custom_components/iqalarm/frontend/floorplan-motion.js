/* Purely visual floorplan motion timing with hardware-hold equalization (30 s solid + 15 s fade). */

export const MOTION_SOLID_SECONDS = 30;
export const MOTION_FADE_SECONDS = 15;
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

export function sensorMotionVisual(panel, sensor, now = Date.now() / 1000) {
  const status = panel.data?.status || {};
  if (!isTrackableMotionSensor(sensor, status)) {
    return {active: false, fading: false, intensity: 0, showLabel: false};
  }
  const id = sensor.entity_id;
  const raw = status.raw?.[id];
  if (raw == null) return {active: false, fading: false, intensity: 0, showLabel: false};

  // Still actively detecting motion/presence: always solid bright purple with label.
  if (raw === true) {
    return {active: true, fading: false, intensity: 1, showLabel: true};
  }

  const serverTime = status.server_time;
  const at = now + (panel._displayClockOffset || 0);
  const triggeredAt = validTimestamp(status.last_triggered?.[id], serverTime, at);
  const lastActive = validTimestamp(status.last_active?.[id], serverTime, at);
  if (lastActive === null) {
    return {active: false, fading: false, intensity: 0, showLabel: false};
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
    return {active: true, fading: false, intensity: 1, showLabel: remaining > MOTION_LABEL_EARLY_HIDE_SECONDS};
  }
  if (remaining > 0) {
    const intensity = Math.max(0, Math.min(1, remaining / MOTION_FADE_SECONDS));
    return {active: true, fading: true, intensity, showLabel: remaining > MOTION_LABEL_EARLY_HIDE_SECONDS};
  }
  return {active: false, fading: false, intensity: 0, showLabel: false};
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
