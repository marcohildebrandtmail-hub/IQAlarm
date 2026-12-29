import test from "node:test";
import assert from "node:assert/strict";

let Panel;
globalThis.HTMLElement = class {};
globalThis.customElements = {
  get() { return undefined; },
  define(name, value) { if (name === "iqalarm-panel") Panel = value; },
};
const {formatRoomLight, renderLiveFloorplan} = await import("../../custom_components/iqalarm/frontend/iqalarm-panel.js");

const PLAN = {
  id: "eg",
  name: "Erdgeschoss",
  width: 1000,
  height: 600,
  zones: {kitchen: [[0.1, 0.1], [0.5, 0.1], [0.5, 0.5], [0.1, 0.5]]},
};

function makeData(light = null, extraRoom = {}) {
  return {
    config: {
      secure_stage_id: "1",
      stages: [{id: "0", name: "Aus", color: "#000000"}, {id: "1", name: "Sicher", color: "#14b8a6"}],
      rooms: {kitchen: {id: "kitchen", name: "Küche"}},
      windows: {},
      sensors: {},
      settings: {floorplan_disarmed_motion: true, floorplan_disarmed_contacts: true},
      floorplans: {eg: PLAN},
    },
    information: [],
    status: {
      server_time: 1000,
      active: false,
      raw: {},
      last_active: {},
      quarantine: {},
      rooms: {
        kitchen: {
          level: 0,
          confirmed: false,
          motion: [],
          open: [],
          persons: [],
          quarantined: [],
          ...(light ? {light} : {}),
          ...extraRoom,
        },
      },
    },
  };
}

test("formatRoomLight formats countdowns, switch, motion, modes and subtle base light", () => {
  assert.equal(formatRoomLight(null, 100), null);
  assert.deepEqual(formatRoomLight({source: "base"}, 100), {text: "Grundlicht", kind: "light-base"});
  assert.deepEqual(formatRoomLight({source: "switch"}, 100), {text: "Licht · Schalter", kind: "light"});
  assert.deepEqual(formatRoomLight({source: "contact"}, 100), {text: "Licht · Kontakt", kind: "light"});
  assert.deepEqual(formatRoomLight({source: "mode"}, 100), {text: "Licht · Modus", kind: "light"});
  assert.deepEqual(formatRoomLight({source: "scene"}, 100), {text: "Licht · Szene", kind: "light"});
  assert.deepEqual(formatRoomLight({source: "other"}, 100), {text: "Licht an", kind: "light"});
  assert.deepEqual(formatRoomLight({source: "motion", motion: true, off_minutes: 3}, 100), {
    text: "Licht · Automatik",
    kind: "light",
  });
  assert.deepEqual(formatRoomLight({source: "motion", motion: false, off_at: 265}, 100), {
    text: "Licht 02:45",
    kind: "light",
  });
  assert.deepEqual(formatRoomLight({source: "motion", motion: false, off_at: 3825}, 100), {
    text: "Licht 1:02:05",
    kind: "light",
  });
  assert.equal(formatRoomLight({source: "motion", motion: false, off_at: 95, off_action: "off"}, 100), null);
  assert.deepEqual(formatRoomLight({source: "motion", motion: false, off_at: 95, off_action: "base"}, 100), {
    text: "Grundlicht",
    kind: "light-base",
  });
});

test("live floorplan badge displays IQLight status without altering security polygon colors", () => {
  const timerData = makeData({source: "motion", motion: false, off_at: 1125});
  const viewAt1000 = renderLiveFloorplan(timerData, PLAN, {now: 1000});
  assert.match(viewAt1000.svg, /class="room-sub light">Licht 02:05<\/tspan>/);
  assert.match(viewAt1000.svg, /stroke="#14b8a6"/);

  const viewAt1001 = renderLiveFloorplan(timerData, PLAN, {now: 1001});
  assert.match(viewAt1001.svg, /class="room-sub light">Licht 02:04<\/tspan>/);

  const switchData = makeData({source: "switch"});
  const switchView = renderLiveFloorplan(switchData, PLAN, {now: 1000});
  assert.match(switchView.svg, /class="room-sub light">Licht · Schalter<\/tspan>/);

  const baseData = makeData({source: "base"});
  const baseView = renderLiveFloorplan(baseData, PLAN, {now: 1000});
  assert.match(baseView.svg, /class="room-sub light-base">Grundlicht<\/tspan>/);
  assert.match(baseView.svg, /stroke="#14b8a6"/);
});

test("panel clock offset aligns IQLight countdowns and coexists with open contacts", () => {
  const panel = Object.create(Panel.prototype);
  const d = makeData({source: "motion", motion: false, off_at: 5060}, {open: ["binary_sensor.win"]});
  d.config.sensors["binary_sensor.win"] = {
    entity_id: "binary_sensor.win",
    name: "Küchenfenster",
    role: "entry_contact",
    room_id: "kitchen",
  };
  d.status.raw["binary_sensor.win"] = true;
  panel._data = d;
  panel._displayClockOffset = 4000; // server at 5000 when client is at 1000
  const pres = panel._roomPresentation("kitchen", 1000, PLAN);
  assert.equal(pres.color, "#f59e0b"); // open window warning preserved
  assert.deepEqual(
    pres.subLines.map(l => l.text),
    ["Fenster offen", "Licht 01:00"],
  );
});
