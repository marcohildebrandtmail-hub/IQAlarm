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

test("the bar stays below the phone's status bar while the page scrolls", async ({ page }) => {
  await page.setViewportSize({ width: 384, height: 820 });
  await page.goto("/iqalarm-test");
  await page.waitForFunction(() => document.querySelector("iqalarm-panel")?.data?.config);
  // Home Assistant pads the panel by the height of the status bar.
  await page.evaluate(() => {
    document.documentElement.style.setProperty("--safe-area-inset-top", "41px");
    document.body.style.paddingTop = "41px";
    document.querySelector("iqalarm-panel").shadowRoot.querySelector("main").style.minHeight = "3000px";
  });
  const tops = () => page.evaluate(() => {
    const root = document.querySelector("iqalarm-panel").shadowRoot;
    const top = selector => Math.round(root.querySelector(selector).getBoundingClientRect().top);
    return { scroll: scrollY, bar: top("#iq-nav"), tabs: top(".tabs"), behindStatusBar: root.elementFromPoint(190, 15)?.id };
  });
  const before = await tops();
  expect(before).toEqual({ scroll: 0, bar: 41, tabs: before.tabs, behindStatusBar: "iq-nav" });
  await page.evaluate(() => window.scrollTo(0, 600));
  expect(await tops()).toEqual({ scroll: 600, bar: 41, tabs: before.tabs - 600, behindStatusBar: "iq-nav" });
});
