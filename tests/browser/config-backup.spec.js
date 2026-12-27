import {test,expect} from "@playwright/test";
import {readFile} from "node:fs/promises";

const get=page=>page.evaluate(()=>window.iqTest.request({type:"iqalarm/get"}));

test("configuration can be downloaded and restored in the panel",async({page})=>{
  await page.goto("/iqalarm-test");await expect(page.getByText("Live verbunden · lokal")).toBeVisible();
  const original=(await get(page)).config,room=Object.keys(original.rooms)[0];
  await page.getByRole("tab",{name:"Profile & System"}).click();
  const downloading=page.waitForEvent("download");
  await page.getByRole("button",{name:"Herunterladen",exact:true}).click();
  const download=await downloading;
  expect(download.suggestedFilename()).toMatch(/^iqalarm-sicherung-\d{4}-\d\d-\d\d\.zip$/);
  const archive=await readFile(await download.path());

  const changed=structuredClone(original);changed.rooms[room].name="Versehentlich geändert";
  await page.evaluate(({config,revision})=>window.iqTest.request({type:"iqalarm/config/save",config,revision}),{config:changed,revision:original.revision});
  await expect.poll(async()=>(await get(page)).config.rooms[room].name).toBe("Versehentlich geändert");
  await page.reload();await expect(page.getByText("Live verbunden · lokal")).toBeVisible();
  await page.getByRole("tab",{name:"Profile & System"}).click();
  const dialog=page.getByRole("dialog");

  await page.getByRole("button",{name:"Einspielen",exact:true}).click();
  await dialog.locator('input[name="backup"]').setInputFiles({name:"falsch.zip",mimeType:"application/zip",buffer:Buffer.from("kein Archiv")});
  await dialog.getByRole("button",{name:"Einspielen",exact:true}).click();
  await expect(page.locator("#toast")).toContainText("beschädigt");await expect(dialog).toBeVisible();

  await dialog.locator('input[name="backup"]').setInputFiles({name:"sicherung.zip",mimeType:"application/zip",buffer:archive});
  await dialog.getByRole("button",{name:"Einspielen",exact:true}).click();
  await expect(page.locator("#toast")).toContainText("Sicherung eingespielt");await expect(dialog).not.toBeVisible();
  const restored=(await get(page)).config;
  expect(restored.rooms).toEqual(original.rooms);expect(restored.profiles).toEqual(original.profiles);
});
