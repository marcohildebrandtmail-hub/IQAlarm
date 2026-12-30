import { test, expect } from "@playwright/test";

test("the IQ app switcher stays centered while live data loads", async ({ page }) => {
  await page.goto("/iqalarm-test");
  await page.waitForFunction(() => document.querySelector("iqalarm-panel")?.data?.config);
  // Reuse the disposable HA snapshot with a delayed first subscription message.
  await page.evaluate(() => {
    const loaded = document.querySelector("iqalarm-panel");
    const snapshot = structuredClone(loaded.data);
    snapshot.companion_paths = { iqhome: "/iqhome", iqlight: "/iqlight" };
    const panel = document.createElement("iqalarm-panel");
    panel.hass = {
      panels: { iqhome: {}, iqlight: {}, iqalarm: {} },
      callWS: async () => loaded.catalog,
      connection: {
        subscribeMessage: async (cb) => {
          window.deliver = () => cb(structuredClone(snapshot));
          return () => {};
        },
      },
    };
    loaded.replaceWith(panel);
    window.visits = [];
    window.addEventListener("location-changed", () => window.visits.push(location.pathname));
  });
  const switcher = page.getByRole("navigation", { name: "IQ-Apps" });
  await expect(switcher.locator(".iq-app-pill")).toHaveCount(3);
  const widths = [320, 375, 412, 768, 880, 1280];
  const positions = async () => {
    const boxes = [];
    for (const width of widths) {
      await page.setViewportSize({ width, height: 900 });
      const { x, width: size } = await switcher.boundingBox();
      expect(x + size / 2).toBeCloseTo(width / 2, 1);
      const logo = await page.locator(".brandmark").boundingBox();
      expect(logo.x + logo.width).toBeLessThanOrEqual(x);
      boxes.push(await switcher.locator(".iq-app-pill").evaluateAll(items =>
        items.map(el => el.getBoundingClientRect().toJSON())
      ));
    }
    return boxes;
  };
  const button = switcher.locator('[data-app-path="/iqlight"]');
  await button.focus();
  const before = await positions();
  await page.evaluate(() => window.deliver());
  expect(await positions()).toEqual(before);
  await expect(button).toBeFocused();
  await button.click();
  expect(await page.evaluate(() => window.visits)).toEqual(["/iqlight"]);
});
