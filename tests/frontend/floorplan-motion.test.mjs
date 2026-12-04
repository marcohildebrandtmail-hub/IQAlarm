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

test("disarmed floorplan ignores stored alarm deadlines and keeps its short live activity",()=>{
  const panel=timedPanel();panel.data.status.active=false;
  assert.equal(display(panel,114).color,"#ef4444");
  assert.equal(display(panel,115).color,"#14b8a6");
  assert.doesNotMatch(display(panel,200).label,/Bewegung/);
});

function display(panel, now) {
  const shared = panel._roomPresentation("tv", now);
  return {
    color: shared.color,
    shape: panel._zoneSVG(plan, "tv", plan.zones.tv, true, 1, shared),
    label: panel._zoneLabelSVG(plan, "tv", plan.zones.tv, true, 1, shared),
  };
}

for (const [now, motion] of [[100, true], [114.999, true], [115, false], [160, false]]) {
  test(`motion text and red room agree at ${now - 100} seconds despite level 2`, () => {
    const result = display(setup(), now);
    assert.equal(result.color, motion ? "#ef4444" : "#14b8a6");
    assert.equal(result.label.includes("Bewegung"), motion);
    assert.equal(result.label.includes("Ruhig"), false);
    assert.match(result.label, /Wohnzimmer TV/);
    assert.doesNotMatch(result.label, /Sensoren?/);
    assert.equal(result.shape.includes('fill="#ef4444"'), motion);
  });
}
test("still active motion remains visible after 15 seconds", () => {
  assert.equal(display(setup({raw: true}), 200).color, "#ef4444");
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
  assert.equal(result.color,"#ef4444");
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
  assert.equal(display(panel, 115).color, "#14b8a6");
  panel.data.status.last_active["binary_sensor.motion"] = 116;
  assert.equal(display(panel, 130).color, "#ef4444");
  assert.equal(display(panel, 131).color, "#14b8a6");
});
test("unavailable or hidden motion does not retain a red room", () => {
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

test("a disarmed correlation cannot keep the room red after its motion text expires", () => {
  const panel=setup({confirmed:true});
  for(const now of [114.999,115,160,200]){
    const motion=now<115,result=display(panel,now);
    assert.equal(result.color,motion?"#ef4444":"#14b8a6");
    assert.equal(result.label.includes("Bewegung"),motion);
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
  for(const now of [100,100.001,100.08,100.9,114.9]){
    assert.equal(panel._sensorLabel(sensor,true,now),"Kürzlich");
    const result=display(panel,now);
    assert.match(result.label,/Bewegung/);
    assert.equal(result.color,"#ef4444");
  }
  const ended=display(panel,115.1);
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
    assert.match(display(panel,114.9).label,/Bewegung/);
    assert.doesNotMatch(display(panel,115).label,/Bewegung/);
    assert.equal(panel._sensorLabel(sensor,true,130.1),"Ruhig");
    assert.equal(display(panel,200).color,"#14b8a6");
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
