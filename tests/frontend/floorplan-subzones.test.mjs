import test from "node:test";
import assert from "node:assert/strict";

let Panel;
globalThis.HTMLElement = class {};
globalThis.customElements = {
  get() { return undefined; },
  define(name, value) { if (name === "iqalarm-panel") Panel = value; },
};
const panelModule = await import("../../custom_components/iqalarm/frontend/iqalarm-panel.js");
const {evaluateRoomZones, roomZoneLiveSVG} = await import("../../custom_components/iqalarm/frontend/floorplan-subzones.js");

const plan = {
  id: "eg",
  name: "Erdgeschoss",
  image: null,
  width: 1000,
  height: 600,
  zones: {
    bedroom: [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]],
  },
  room_zones: {
    z_left: {
      id: "z_left",
      room_id: "bedroom",
      name: "Bett links",
      points: [[0.1, 0.1], [0.45, 0.1], [0.45, 0.9], [0.1, 0.9]],
      sensor_ids: ["binary_sensor.bed_left"],
    },
    z_right: {
      id: "z_right",
      room_id: "bedroom",
      name: "Bett rechts",
      points: [[0.55, 0.1], [0.9, 0.1], [0.9, 0.9], [0.55, 0.9]],
      sensor_ids: ["binary_sensor.bed_right"],
    },
  },
};

function makePanel({
  leftRaw = false,
  rightRaw = false,
  windowOpen = false,
  leftLast = 0,
  rightLast = 0,
  active = false,
  confirmed = false,
  recognitions = null,
} = {}) {
  const panel = Object.create(Panel.prototype);
  panel._displayClockOffset = 0;
  panel.imageURLs = new Map();
  panel.data = {
    config: {
      rooms: {bedroom: {id: "bedroom", name: "Schlafzimmer"}},
      windows: {},
      floorplans: {eg: plan},
      sensors: {
        "binary_sensor.bed_left": {entity_id: "binary_sensor.bed_left", role: "interior_motion", room_id: "bedroom", name: "Bett links", enabled: true},
        "binary_sensor.bed_right": {entity_id: "binary_sensor.bed_right", role: "interior_motion", room_id: "bedroom", name: "Bett rechts", enabled: true},
        "binary_sensor.window": {entity_id: "binary_sensor.window", role: "entry_contact", room_id: "bedroom", name: "Fenster", enabled: true},
      },
      settings: {floorplan_disarmed_motion: true, floorplan_disarmed_contacts: true},
    },
    information: [],
    status: {
      active,
      raw: {
        "binary_sensor.bed_left": leftRaw,
        "binary_sensor.bed_right": rightRaw,
        "binary_sensor.window": windowOpen,
      },
      last_active: {
        "binary_sensor.bed_left": leftLast,
        "binary_sensor.bed_right": rightLast,
      },
      quarantine: {},
      rooms: {
        bedroom: {
          level: active ? 3 : 0,
          confirmed,
          motion: [
            ...(leftRaw ? ["binary_sensor.bed_left"] : []),
            ...(rightRaw ? ["binary_sensor.bed_right"] : []),
          ],
          open: windowOpen ? ["binary_sensor.window"] : [],
          persons: [],
          quarantined: [],
          ...(recognitions !== null ? {recognitions} : {}),
        },
      },
    },
  };
  return panel;
}

test("idle room zones are invisible and have no label", () => {
  const panel = makePanel();
  const badge = panel._roomPresentation("bedroom", 200);
  const {roomPresentation, zoneStates} = evaluateRoomZones(panel, plan, "bedroom", 200, badge);
  assert.equal(roomPresentation.color, "#14b8a6");
  assert.equal(zoneStates.length, 2);
  for (const state of zoneStates) {
    assert.equal(state.visible, false);
    const svg = roomZoneLiveSVG(plan, state.zone, state);
    assert.match(svg, /fill-opacity="0"/);
    assert.match(svg, /stroke-opacity="0"/);
    assert.doesNotMatch(svg, /<text/);
    assert.doesNotMatch(svg, /Bett links|Bett rechts/);
  }
});

test("motion on one zoned sensor lights only that zone red while keeping the rest of the room calm", () => {
  const panel = makePanel({leftRaw: true, leftLast: 200});
  const badge = panel._roomPresentation("bedroom", 200);
  const {roomPresentation, zoneStates} = evaluateRoomZones(panel, plan, "bedroom", 200, badge);

  // Room badge still shows room-level motion (purple in disarmed view)
  assert.equal(badge.color, "#a855f7");
  assert.ok(badge.subLines.some(line => line.text === "Bewegung"));

  // Parent room polygon stays calm teal
  assert.equal(roomPresentation.color, "#14b8a6");
  assert.equal(roomPresentation.activeAlert, false);

  const left = zoneStates.find(s => s.zone.id === "z_left");
  const right = zoneStates.find(s => s.zone.id === "z_right");
  assert.equal(left.visible, true);
  assert.equal(left.color, "#a855f7");
  assert.equal(right.visible, false);

  const leftSvg = roomZoneLiveSVG(plan, left.zone, left);
  assert.match(leftSvg, /fill="#a855f7"/);
  assert.match(leftSvg, /stroke-opacity="\.95"/);
  assert.doesNotMatch(leftSvg, /<text/);
});

test("unassigned room sensor still highlights the whole room alongside an active zone", () => {
  const panel = makePanel({leftRaw: true, leftLast: 200, windowOpen: true});
  const badge = panel._roomPresentation("bedroom", 200);
  const {roomPresentation, zoneStates} = evaluateRoomZones(panel, plan, "bedroom", 200, badge);

  assert.equal(roomPresentation.color, "#f59e0b");
  assert.equal(roomPresentation.activeAlert, true);
  assert.equal(zoneStates.find(s => s.zone.id === "z_left").visible, true);
  assert.equal(zoneStates.find(s => s.zone.id === "z_left").color, "#a855f7");
  assert.equal(zoneStates.find(s => s.zone.id === "z_right").visible, false);
});

test("confirmed armed alarm highlights the entire room even when triggered by zoned sensors", () => {
  const panel = makePanel({
    active: true,
    confirmed: true,
    recognitions: [{
      level: 4,
      stage_id: "4",
      confirmed: true,
      expires_at: 300,
      event: "active",
      sources: [{entity_id: "binary_sensor.bed_left", role: "interior_motion"}],
    }],
  });
  const badge = panel._roomPresentation("bedroom", 200);
  const {roomPresentation, zoneStates} = evaluateRoomZones(panel, plan, "bedroom", 200, badge);
  assert.equal(roomPresentation.color, "#ef4444");
  assert.equal(roomPresentation.activeAlert, true);
  assert.equal(zoneStates.find(s => s.zone.id === "z_left").visible, true);
});

test("armed recognition fades the active sub-zone out smoothly before expiry", () => {
  const panel = makePanel({
    active: true,
    recognitions: [{
      level: 3,
      stage_id: "3",
      confirmed: false,
      expires_at: 280,
      event: "active",
      sources: [{entity_id: "binary_sensor.bed_right", role: "interior_motion"}],
    }],
  });
  const activeEval = evaluateRoomZones(panel, plan, "bedroom", 200, panel._roomPresentation("bedroom", 200));
  assert.equal(activeEval.roomPresentation.color, "#14b8a6");
  assert.equal(activeEval.zoneStates.find(s => s.zone.id === "z_right").visible, true);
  assert.equal(activeEval.zoneStates.find(s => s.zone.id === "z_right").color, "#ef4444");

  const fadingEval = evaluateRoomZones(panel, plan, "bedroom", 279, panel._roomPresentation("bedroom", 279));
  const fadingRight = fadingEval.zoneStates.find(s => s.zone.id === "z_right");
  assert.equal(fadingRight.visible, false);
  assert.ok(Math.abs(fadingRight.fadeSeconds - 1) < 0.001);
});

test("renderLiveFloorplan for dashboard card renders active disarmed sub-zone purple and parent room calm", () => {
  const panel = makePanel({rightRaw: true, rightLast: 200});
  const result = panelModule.renderLiveFloorplan(panel.data, plan, {now: 200});
  assert.match(result.svg, /data-room="bedroom"[\s\S]*?fill="#14b8a6"/);
  assert.match(result.svg, /data-room-zone="z_right"[\s\S]*?fill="#a855f7" fill-opacity="\.32"/);
  assert.match(result.svg, /data-room-zone="z_left"[\s\S]*?fill-opacity="0"/);
});
