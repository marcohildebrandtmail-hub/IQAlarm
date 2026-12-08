import test from "node:test";
import assert from "node:assert/strict";

let Panel;
globalThis.HTMLElement = class {};
globalThis.customElements = {
  get() { return undefined; },
  define(name, value) { if (name === "iqalarm-panel") Panel = value; },
};
await import("../../custom_components/iqalarm/frontend/iqalarm-panel.js");

function setup({raw = false, last = 100, confirmed = false, visible = true, active = false} = {}) {
  const panel = Object.create(Panel.prototype);
  panel.data = {
    config: {
      rooms: {tv: {id: "tv", name: "Wohnzimmer TV"}}, windows: {},
      sensors: {"binary_sensor.motion": {entity_id: "binary_sensor.motion", role: "interior_motion", room_id: "tv"}},
      settings: {floorplan_disarmed_motion: visible},
    },
    information: [],
    status: {active, raw: {"binary_sensor.motion": raw}, last_active: {"binary_sensor.motion": last}, quarantine: {},
      rooms: {tv: {level: 2, confirmed, motion: raw === true ? ["binary_sensor.motion"] : [], open: [], persons: [], quarantined: []}}},
  };
  return panel;
}
const plan = {width: 100, height: 100, zones: {tv: [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9]]}};

function timedPanel({role="perimeter_sensor",until=280}={}) {
  const panel=setup({active:true});
  panel.data.config.secure_stage_id="secure";
  panel.data.config.stages=[{id:"off",name:"Aus"},{id:"secure",name:"Sicher"},{id:"outside",name:"Außen"},{id:"inside",name:"Innen"}];
  panel.data.status.level=2;
  panel.data.status.stage_id="outside";
  panel.data.status.rooms.tv.recognitions=[{level:2,stage_id:"outside",expires_at:until,confirmed:false,event:"active",sources:[{entity_id:"binary_sensor.motion",role}]}];
  return panel;
}

test("armed floorplan follows level evidence beyond sensor recent time and fades before expiry",()=>{
  const panel=timedPanel();
  const held=display(panel,200);
  assert.equal(held.color,"#f59e0b");
  assert.match(held.label,/Bewegung/);
  assert.equal(panel._recognitionDisplayData(200).status.level,2);
  const fading=panel._roomPresentation("tv",278.6);
  assert.equal(fading.color,"#14b8a6");
  assert.ok(Math.abs(fading.fadeSeconds-1.4)<.0001);
  assert.match(display(panel,278.6).label,/Bewegung/);
  assert.equal(panel._recognitionDisplayData(278.6).status.level,2);
  assert.equal(panel._recognitionDisplayData(280).status.level,1);
  assert.doesNotMatch(display(panel,280).label,/Bewegung/);
  assert.equal(panel._roomPresentation("tv",280).fadeSeconds,0);
});

test("armed interior movement and person labels use the original trigger role",()=>{
  const person=display(timedPanel({role:"perimeter_camera"}),200);
  assert.match(person.label,/Person/);
  assert.equal(person.color,"#ef4444");
  const motion=display(timedPanel({role:"interior_motion"}),200);
  assert.match(motion.label,/Bewegung/);
  assert.equal(motion.color,"#ef4444");
});

test("one expired room cannot clear another room or its global level",()=>{
  const panel=timedPanel({until:150});
  panel.data.status.rooms.other={recognitions:[{level:2,stage_id:"outside",expires_at:200,sources:[]}]};
  assert.equal(display(panel,151).color,"#14b8a6");
  assert.equal(panel._recognitionDisplayData(151).status.level,2);
  assert.equal(panel._recognitionDisplayData(200).status.level,1);
});

test("expiry falls back to a remaining lower stage in the same room",()=>{
  const panel=timedPanel();
  panel.data.status.level=3;
  panel.data.status.rooms.tv.recognitions.push({level:3,stage_id:"inside",expires_at:150,sources:[{role:"interior_motion"}]});
  assert.equal(panel._roomPresentation("tv",149).color,"#f59e0b");
  assert.ok(panel._roomPresentation("tv",149).subLines.some(line=>line.text==="Bewegung"));
  assert.equal(panel._recognitionDisplayData(151).status.level,2);
  assert.match(display(panel,151).label,/Bewegung/);
});

test("disarmed floorplan ignores stored alarm deadlines and keeps its live 30s solid purple + 120s fade",()=>{
  const panel=timedPanel();panel.data.status.active=false;
  assert.equal(display(panel,129).color,"#a855f7");
  assert.notEqual(display(panel,190).color,"#a855f7");
  assert.notEqual(display(panel,190).color,"#14b8a6");
  assert.equal(display(panel,250).color,"#14b8a6");
  assert.doesNotMatch(display(panel,260).label,/Bewegung/);
});

function display(panel, now) {
  const shared = panel._roomPresentation("tv", now);
  return {
    color: shared.color,
    shape: panel._zoneSVG(plan, "tv", plan.zones.tv, true, 1, shared),
    label: panel._zoneLabelSVG(plan, "tv", plan.zones.tv, true, 1, shared),
  };
}

for (const [now, phase] of [[100, "solid"], [129.999, "solid"], [190, "fade"], [250, "calm"], [260, "calm"]]) {
  test(`motion text and room color agree at ${now - 100} seconds (${phase}) despite level 2`, () => {
    const result = display(setup(), now);
    if (phase === "solid") {
      assert.equal(result.color, "#a855f7");
      assert.equal(result.shape.includes('fill="#a855f7"'), true);
    } else if (phase === "fade") {
      assert.notEqual(result.color, "#a855f7");
      assert.notEqual(result.color, "#14b8a6");
    } else {
      assert.equal(result.color, "#14b8a6");
      assert.equal(result.shape.includes('fill="#a855f7" fill-opacity=".26"'), false);
    }
    assert.equal(result.label.includes("Bewegung"), phase !== "calm");
    assert.equal(result.label.includes("Ruhig"), false);
    assert.match(result.label, /Wohnzimmer TV/);
    assert.doesNotMatch(result.label, /Sensoren?/);
  });
}
test("still active motion remains visible after 15 seconds", () => {
  assert.equal(display(setup({raw: true}), 200).color, "#a855f7");
});
test("a completed contact pulse has no second visual hold interval",()=>{
  const panel=setup({raw:false,last:110});
  panel.data.config.sensors["binary_sensor.motion"].activation_mode="change";
  const result=display(panel,111);
  assert.equal(result.color,"#14b8a6");assert.doesNotMatch(result.label,/Bewegung/);
});

for(const settings of [
  {sensor_kind:"light_switch",activation_mode:"press"},
  {sensor_kind:"light_switch",activation_mode:"change"},
  {sensor_kind:"generic",activation_mode:"change"},
])test(`interaction labels distinguish physical inputs from motion: ${JSON.stringify(settings)}`,()=>{
  const panel=setup({raw:true});
  Object.assign(panel.data.config.sensors["binary_sensor.motion"],settings);
  const result=display(panel,105);
  assert.match(result.label,/Interaktion/);
  assert.doesNotMatch(result.label,/Bewegung/);
  assert.equal(result.color,"#a855f7");
  panel.data.status.raw["binary_sensor.motion"]=false;
  panel.data.status.rooms.tv.motion=[];
  assert.doesNotMatch(display(panel,106).label,/Interaktion|Bewegung/);
});

test("motion and interaction use separate status lines and expire independently",()=>{
  const panel=setup({raw:true});
  const id="binary_sensor.drawer";
  panel.data.config.sensors[id]={entity_id:id,role:"interior_motion",room_id:"tv",activation_mode:"change"};
  panel.data.status.raw[id]=true;
  panel.data.status.rooms.tv.motion.push(id);
  assert.deepEqual(panel._roomPresentation("tv",105).subLines.filter(line=>["motion","interaction"].includes(line.kind)).map(line=>line.text),["Bewegung","Interaktion"]);
  panel.data.status.raw[id]=false;
  panel.data.status.rooms.tv.motion=panel.data.status.rooms.tv.motion.filter(key=>key!==id);
  assert.equal(panel._roomPresentation("tv",106).subLines.find(line=>line.kind==="motion").text,"Bewegung");
});

test("armed recognition retains the interaction source label until its existing expiry",()=>{
  const panel=timedPanel({role:"interior_motion",until:280});
  Object.assign(panel.data.config.sensors["binary_sensor.motion"],{sensor_kind:"light_switch",activation_mode:"press"});
  assert.match(display(panel,200).label,/Interaktion/);
  assert.doesNotMatch(display(panel,200).label,/Bewegung/);
  panel.data.config.sensors["binary_sensor.other"]={entity_id:"binary_sensor.other",role:"interior_motion",room_id:"tv"};
  panel.data.status.rooms.tv.recognitions[0].sources.push({entity_id:"binary_sensor.other",role:"interior_motion"});
  assert.deepEqual(panel._roomPresentation("tv",200).subLines.filter(line=>["motion","interaction"].includes(line.kind)).map(line=>line.text),["Bewegung","Interaktion"]);
  assert.doesNotMatch(display(panel,280).label,/Interaktion|Bewegung/);
});
test("a new motion restarts the shared interval", () => {
  const panel = setup();
  assert.equal(display(panel, 250).color, "#14b8a6");
  panel.data.status.last_active["binary_sensor.motion"] = 251;
  assert.equal(display(panel, 280).color, "#a855f7");
  assert.equal(display(panel, 401).color, "#14b8a6");
});
test("unavailable or hidden motion does not retain a colored room", () => {
  for (const panel of [setup({raw: null}), setup({visible: false})]) {
    const result = display(panel, 105);
    assert.equal(result.color, "#14b8a6");
    assert.equal(result.label.includes("Bewegung"), false);
  }
});
test("a confirmed alarm stays red with an explicit label after motion expires", () => {
  const result = display(setup({confirmed: true, active: true}), 200);
  assert.equal(result.color, "#ef4444");
  assert.match(result.label, /Bestätigter Alarm/);
  assert.equal(result.label.includes("Ruhig"), false);
});

test("observation hides the correlation caption while showing actual activity", () => {
  const result=display(setup({confirmed:true}),105);
  assert.doesNotMatch(result.label,/Bestätigte Korrelation/);
  assert.match(result.label,/Bewegung/);
});

test("a disarmed correlation cannot keep the room colored after its motion text expires", () => {
  const panel=setup({confirmed:true});
  for(const [now, active] of [[129.999, true], [190, true], [250, false], [300, false]]){
    const result=display(panel,now);
    if (!active) assert.equal(result.color,"#14b8a6");
    else if (now < 130) assert.equal(result.color,"#a855f7");
    assert.equal(result.label.includes("Bewegung"),active);
    assert.doesNotMatch(result.label,/Bestätigter Alarm/);
  }
});

test("an old disarmed correlation does not override hidden motion or a visible contact",()=>{
  const panel=setup({confirmed:true,visible:false});
  assert.equal(display(panel,105).color,"#14b8a6");
  panel.data.config.sensors["binary_sensor.window"]={entity_id:"binary_sensor.window",role:"entry_contact",room_id:"tv",name:"Fenster"};
  panel.data.status.raw["binary_sensor.window"]=true;
  panel.data.status.rooms.tv.open=["binary_sensor.window"];
  const result=display(panel,200);
  assert.equal(result.color,"#f59e0b");
  assert.match(result.label,/Fenster offen/);
});

function receive(panel,serverTime,clientTime) {
  const original=Date.now;
  Date.now=()=>clientTime*1000;
  try{panel.data={...panel.data,status:{...panel.data.status,server_time:serverTime}};}
  finally{Date.now=original;}
}

test("the active-to-recent transition never clears text or red color when HA is slightly ahead",()=>{
  const panel=setup({raw:true,last:100.08});
  const sensor=panel.data.config.sensors["binary_sensor.motion"];sensor.enabled=true;
  receive(panel,100.075,100);
  assert.equal(panel._sensorLabel(sensor,true,100),"Aktiv");
  panel.data.status.raw[sensor.entity_id]=false;
  panel.data.status.rooms.tv.motion=[];
  receive(panel,100.075,100);
  for(const now of [100,100.001,100.08,100.9,129.9]){
    assert.equal(panel._sensorLabel(sensor,true,now),"Kürzlich");
    const result=display(panel,now);
    assert.match(result.label,/Bewegung/);
    assert.equal(result.color,"#a855f7");
  }
  const ended=display(panel,250.1);
  assert.doesNotMatch(ended.label,/Bewegung/);
  assert.equal(ended.color,"#14b8a6");
  assert.equal(panel._sensorLabel(sensor,true,130.1),"Ruhig");
});

test("display age follows the received server clock in either clock direction and while a tab is hidden",()=>{
  for(const serverTime of [10,10000]){
    const panel=setup({last:serverTime});
    const sensor=panel.data.config.sensors["binary_sensor.motion"];sensor.enabled=true;
    receive(panel,serverTime,100);
    assert.equal(panel._sensorLabel(sensor,true,100),"Kürzlich");
    assert.match(display(panel,129.9).label,/Bewegung/);
    assert.doesNotMatch(display(panel,250).label,/Bewegung/);
    assert.equal(panel._sensorLabel(sensor,true,130.1),"Ruhig");
    assert.equal(display(panel,260).color,"#14b8a6");
  }
});

test("clock alignment does not accept an activity beyond its server snapshot or unavailable sources",()=>{
  const panel=setup({last:101});
  receive(panel,100,100);
  assert.equal(display(panel,100).color,"#14b8a6");
  assert.equal(display(panel,101).color,"#14b8a6");
  panel.data.status.last_active["binary_sensor.motion"]=100;
  panel.data.status.raw["binary_sensor.motion"]=null;
  assert.equal(display(panel,100).color,"#14b8a6");
});

function perimeter(camera, motion) {
  const panel=setup({last:0});
  panel.data.config.sensors["binary_sensor.person"]={entity_id:"binary_sensor.person",name:"Person",role:"perimeter_camera",front_of:["tv"]};
  panel.data.config.sensors["binary_sensor.outside_motion"]={entity_id:"binary_sensor.outside_motion",name:"Außenbewegung",role:"perimeter_sensor",room_id:"tv",camera_entity_id:"camera.roof"};
  Object.assign(panel.data.status.raw,{"binary_sensor.person":camera,"binary_sensor.outside_motion":motion});
  panel.data.status.rooms.tv.persons=["binary_sensor.person","binary_sensor.outside_motion"];
  return panel;
}

test("outdoor motion is never presented as a camera even with a linked camera",()=>{
  const result=display(perimeter(false,true),200);
  assert.match(result.label,/Bewegung/);
  assert.doesNotMatch(result.label,/Kamera aktiv|Person/);
  assert.equal(result.color,"#f59e0b");
});

test("camera detection and outdoor motion remain separate simultaneous reports",()=>{
  const result=display(perimeter(true,true),200);
  assert.match(result.label,/Person/);assert.match(result.label,/Bewegung/);
});

test("a person detection does not invent a motion sensor report",()=>{
  const result=display(perimeter(true,false),200);
  assert.match(result.label,/Person/);assert.doesNotMatch(result.label,/Bewegung/);
  assert.equal(result.color,"#ef4444");
});

test("stale or unavailable perimeter states and isolated sensors do not appear active",()=>{
  const panel=perimeter(null,false);
  assert.equal(display(panel,200).color,"#14b8a6");
  panel.data.status.raw["binary_sensor.outside_motion"]=true;
  panel.data.config.sensors["binary_sensor.outside_motion"].enabled=false;
  assert.equal(display(panel,200).color,"#14b8a6");
});

test("outdoor display settings remain independent of interior motion",()=>{
  const panel=perimeter(false,true);
  panel.data.config.settings.floorplan_disarmed_motion=false;
  assert.match(display(panel,200).label,/Bewegung/);
  panel.data.config.settings.floorplan_disarmed_cameras=false;
  assert.doesNotMatch(display(panel,200).label,/Bewegung/);
  assert.equal(display(panel,200).color,"#14b8a6");
});

test("Hue (10s) and Shelly (30s) equalize to identical 30s solid purple + 120s smooth fade", () => {
  const panel = Object.create(Panel.prototype);
  panel._displayClockOffset = 0;
  panel.data = {
    config: {
      rooms: {hue_room: {id: "hue_room", name: "Flur"}, shelly_room: {id: "shelly_room", name: "Büro"}},
      windows: {},
      room_connections: [],
      sensors: {
        "binary_sensor.hue": {entity_id: "binary_sensor.hue", role: "interior_motion", room_id: "hue_room", enabled: true},
        "binary_sensor.shelly": {entity_id: "binary_sensor.shelly", role: "interior_motion", room_id: "shelly_room", enabled: true},
      },
      settings: {floorplan_disarmed_motion: true},
    },
    information: [],
    status: {
      active: false,
      raw: {"binary_sensor.hue": false, "binary_sensor.shelly": false},
      last_triggered: {"binary_sensor.hue": 100, "binary_sensor.shelly": 100},
      last_active: {"binary_sensor.hue": 110, "binary_sensor.shelly": 130},
      sensor_hold: {"binary_sensor.hue": 10, "binary_sensor.shelly": 30},
      quarantine: {},
      rooms: {
        hue_room: {level: 0, confirmed: false, motion: [], open: [], persons: [], quarantined: []},
        shelly_room: {level: 0, confirmed: false, motion: [], open: [], persons: [], quarantined: []},
      },
    },
  };

  // At t=129: Hue already went off at 110 (still solid purple via 20s compensation), Shelly is still hardware-ON until 130
  panel.data.status.raw["binary_sensor.shelly"] = true;
  panel.data.status.last_active["binary_sensor.shelly"] = 100;
  assert.equal(panel._roomPresentation("hue_room", 129).color, "#a855f7");
  assert.equal(panel._roomPresentation("shelly_room", 129).color, "#a855f7");

  // At t=130: Shelly goes off (last_active=130, sensor_hold=30 -> 0s extra hold).
  // Both begin fading at exact t=130 -> identical mid-fade intensity at t=190 (60s into 120s fade)!
  panel.data.status.raw["binary_sensor.shelly"] = false;
  panel.data.status.last_active["binary_sensor.shelly"] = 130;
  const hueMid = panel._roomPresentation("hue_room", 190);
  const shellyMid = panel._roomPresentation("shelly_room", 190);
  assert.equal(hueMid.color, shellyMid.color);
  assert.equal(hueMid.overlayColor, "#a855f7");
  assert.ok(Math.abs(hueMid.overlayIntensity - 0.5) < 0.001);
  assert.notEqual(hueMid.color, "#a855f7");
  assert.notEqual(hueMid.color, "#14b8a6");

  // Both calm teal at t=250 (30s solid + 120s fade complete); label hides 15s earlier at t=235 while color still fades
  assert.ok(panel._roomPresentation("hue_room", 234.9).subLines.some(l => l.text === "Bewegung"));
  const hueLateFade = panel._roomPresentation("hue_room", 235);
  assert.equal(hueLateFade.subLines.some(l => l.text === "Bewegung"), false);
  assert.ok(hueLateFade.overlayIntensity > 0);
  assert.notEqual(hueLateFade.color, "#14b8a6");
  assert.equal(panel._roomPresentation("hue_room", 250).color, "#14b8a6");
  assert.equal(panel._roomPresentation("shelly_room", 250).color, "#14b8a6");
});

test("connected neighbor handoff fades old room in 10s even while Shelly stays ON, unconnected room tracks second person", () => {
  const panel = Object.create(Panel.prototype);
  panel._displayClockOffset = 0;
  panel.data = {
    config: {
      rooms: {
        flur: {id: "flur", name: "Flur EG"},
        wohn: {id: "wohn", name: "Wohnzimmer"},
        hwr: {id: "hwr", name: "HWR"},
      },
      windows: {},
      // Flur connects to Wohnzimmer, NOT Wohnzimmer to HWR
      room_connections: [["flur", "wohn"]],
      sensors: {
        "binary_sensor.flur": {entity_id: "binary_sensor.flur", role: "interior_motion", room_id: "flur", enabled: true},
        "binary_sensor.wohn": {entity_id: "binary_sensor.wohn", role: "interior_motion", room_id: "wohn", enabled: true},
        "binary_sensor.hwr": {entity_id: "binary_sensor.hwr", role: "interior_motion", room_id: "hwr", enabled: true},
      },
      settings: {floorplan_disarmed_motion: true},
    },
    information: [],
    status: {
      active: false,
      // At t=110: Flur Shelly is still hardware-ON, Wohn & HWR Hue sensors are also still hardware-ON until 115/116
      raw: {"binary_sensor.flur": true, "binary_sensor.wohn": true, "binary_sensor.hwr": true},
      last_triggered: {"binary_sensor.flur": 100, "binary_sensor.wohn": 105, "binary_sensor.hwr": 106},
      last_active: {"binary_sensor.flur": 100, "binary_sensor.wohn": 105, "binary_sensor.hwr": 106},
      sensor_hold: {"binary_sensor.flur": 30, "binary_sensor.wohn": 10, "binary_sensor.hwr": 10},
      quarantine: {},
      rooms: {
        flur: {level: 0, confirmed: false, motion: ["binary_sensor.flur"], open: [], persons: [], quarantined: []},
        wohn: {level: 0, confirmed: false, motion: ["binary_sensor.wohn"], open: [], persons: [], quarantined: []},
        hwr: {level: 0, confirmed: false, motion: ["binary_sensor.hwr"], open: [], persons: [], quarantined: []},
      },
    },
  };

  // At t=110 (5s after Wohnzimmer triggered): Flur is halfway faded (without "Bewegung" text since remaining <= 15s), Wohnzimmer & HWR are both solid purple!
  const flurMid = panel._roomPresentation("flur", 110);
  assert.notEqual(flurMid.color, "#a855f7");
  assert.notEqual(flurMid.color, "#14b8a6");
  assert.equal(flurMid.subLines.some(l => l.text === "Bewegung"), false);
  assert.equal(panel._roomPresentation("wohn", 110).color, "#a855f7");
  assert.equal(panel._roomPresentation("wohn", 110).subLines.some(l => l.text === "Bewegung"), true);
  assert.equal(panel._roomPresentation("hwr", 110).color, "#a855f7");

  // At t=115..135: Wohn & HWR go off at 115/116, Flur Shelly is STILL hardware-ON until 130,
  // yet Flur is completely calm at t=115 while Wohn & HWR stay solid purple until 135/136!
  panel.data.status.raw["binary_sensor.wohn"] = false;
  panel.data.status.last_active["binary_sensor.wohn"] = 115;
  panel.data.status.raw["binary_sensor.hwr"] = false;
  panel.data.status.last_active["binary_sensor.hwr"] = 116;
  assert.equal(panel._roomPresentation("flur", 115).color, "#14b8a6");
  assert.equal(panel._roomPresentation("wohn", 134).color, "#a855f7");
  assert.equal(panel._roomPresentation("hwr", 135).color, "#a855f7");
});

test("sibling room zones inside the same room hand off over 10s when person moves between zones", () => {
  const bedroomPlan = {
    id: "og",
    name: "Obergeschoss",
    image: null,
    width: 1000,
    height: 600,
    zones: {bedroom: [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]},
    room_zones: {
      left: {id: "left", room_id: "bedroom", name: "Bett links", points: [[0.1, 0.1], [0.45, 0.1], [0.45, 0.9], [0.1, 0.9]], sensor_ids: ["binary_sensor.left"]},
      right: {id: "right", room_id: "bedroom", name: "Bett rechts", points: [[0.55, 0.1], [0.9, 0.1], [0.9, 0.9], [0.55, 0.9]], sensor_ids: ["binary_sensor.right"]},
    },
  };
  const panel = Object.create(Panel.prototype);
  panel._displayClockOffset = 0;
  panel.imageURLs = new Map();
  panel.data = {
    config: {
      rooms: {bedroom: {id: "bedroom", name: "Schlafzimmer"}},
      windows: {},
      floorplans: {og: bedroomPlan},
      room_connections: [],
      sensors: {
        "binary_sensor.left": {entity_id: "binary_sensor.left", role: "interior_motion", room_id: "bedroom", enabled: true},
        "binary_sensor.right": {entity_id: "binary_sensor.right", role: "interior_motion", room_id: "bedroom", enabled: true},
      },
      settings: {floorplan_disarmed_motion: true},
    },
    information: [],
    status: {
      active: false,
      raw: {"binary_sensor.left": true, "binary_sensor.right": true},
      last_triggered: {"binary_sensor.left": 100, "binary_sensor.right": 105},
      last_active: {"binary_sensor.left": 100, "binary_sensor.right": 105},
      sensor_hold: {"binary_sensor.left": 30, "binary_sensor.right": 30},
      quarantine: {},
      rooms: {bedroom: {level: 0, confirmed: false, motion: ["binary_sensor.left", "binary_sensor.right"], open: [], persons: [], quarantined: []}},
    },
  };

  // At t=115 (10s after moving to right zone): left zone has faded completely to 0 even though Shelly raw=true, right zone is full purple!
  const svg = panel._renderPlanSvg(bedroomPlan, true, false, true, 115).svg;
  assert.match(svg, /data-room-zone="left"[\s\S]*?fill-opacity="0"/);
  assert.match(svg, /data-room-zone="right"[\s\S]*?fill-opacity="\.32"/);
});

test("return walk through still-ON hallway Shelly hands off old room without ghosting two people", () => {
  const panel = Object.create(Panel.prototype);
  panel._displayClockOffset = 0;
  panel.data = {
    config: {
      rooms: {
        buero: {id: "buero", name: "Büro"},
        flur: {id: "flur", name: "Flur EG"},
        wohn: {id: "wohn", name: "Wohnzimmer"},
      },
      windows: {},
      room_connections: [["buero", "flur"], ["flur", "wohn"]],
      sensors: {
        "binary_sensor.buero": {entity_id: "binary_sensor.buero", role: "interior_motion", room_id: "buero", enabled: true},
        "binary_sensor.flur": {entity_id: "binary_sensor.flur", role: "interior_motion", room_id: "flur", enabled: true},
        "binary_sensor.wohn": {entity_id: "binary_sensor.wohn", role: "interior_motion", room_id: "wohn", enabled: true},
      },
      settings: {floorplan_disarmed_motion: true},
    },
    information: [],
    status: {
      active: false,
      // Walk: Büro(100) -> Flur Shelly(103, stays hardware-ON until 142!) -> Wohn(106) -> back via Flur(112, still ON!) -> Büro(115)
      raw: {"binary_sensor.buero": true, "binary_sensor.flur": true, "binary_sensor.wohn": false},
      last_triggered: {"binary_sensor.buero": 115, "binary_sensor.flur": 103, "binary_sensor.wohn": 106},
      last_active: {"binary_sensor.buero": 115, "binary_sensor.flur": 103, "binary_sensor.wohn": 116},
      sensor_hold: {"binary_sensor.buero": 10, "binary_sensor.flur": 30, "binary_sensor.wohn": 10},
      quarantine: {},
      rooms: {
        buero: {level: 0, confirmed: false, motion: ["binary_sensor.buero"], open: [], persons: [], quarantined: []},
        flur: {level: 0, confirmed: false, motion: ["binary_sensor.flur"], open: [], persons: [], quarantined: []},
        wohn: {level: 0, confirmed: false, motion: [], open: [], persons: [], quarantined: []},
      },
    },
  };

  // At t=120 (5s after returning to Büro): Wohnzimmer is halfway through 10s handoff fade without label; Büro is solid purple
  const wohnMid = panel._roomPresentation("wohn", 120);
  assert.equal(wohnMid.subLines.some(l => l.text === "Bewegung"), false);
  assert.notEqual(wohnMid.color, "#a855f7");
  assert.notEqual(wohnMid.color, "#14b8a6");
  assert.equal(panel._roomPresentation("buero", 120).color, "#a855f7");

  // At t=125 (10s after returning to Büro): Wohnzimmer is completely calm teal!
  assert.equal(panel._roomPresentation("wohn", 125).color, "#14b8a6");

  // At t=145: Flur Shelly has finally gone off at t=142; Wohnzimmer must NEVER pop back on!
  panel.data.status.raw["binary_sensor.flur"] = false;
  panel.data.status.last_active["binary_sensor.flur"] = 142;
  panel.data.status.raw["binary_sensor.buero"] = false;
  panel.data.status.last_active["binary_sensor.buero"] = 125;
  assert.equal(panel._roomPresentation("wohn", 145).color, "#14b8a6");
  assert.equal(panel._roomPresentation("buero", 144).color, "#a855f7");

  // Contrast: if Flur was OFF well before Büro triggered (two separate people!), Wohnzimmer stays active!
  panel.data.status.last_active["binary_sensor.flur"] = 108;
  assert.notEqual(panel._roomPresentation("wohn", 145).color, "#14b8a6");
});
