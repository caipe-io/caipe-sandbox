import assert from "node:assert/strict";
import test from "node:test";
import { build } from "esbuild";
import { chromium } from "playwright-core";

test("route readiness controls launch and removing one port keeps the other app open", async t => {
  const bundle = await build({
    entryPoints: ["web/integrations/exposed-ports/index.js"],
    bundle: true, write: false, format: "iife", globalName: "panel", loader: {".css": "empty"},
  });
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const context = await browser.newContext();
  const page = await context.newPage();
  const exposures = new Map([
    [3000, {port: 3000, revision: "first", ready: false, status: "Ingress configured"}],
    [8080, {port: 8080, revision: "second", ready: true, status: "Route observed"}],
  ]);
  const url = port => `https://p${port}.example.test/`;
  const edits = [];
  await page.exposeFunction("readPanel", () => ({
    uid: "sandbox-uid", revision: 1, can_edit: true, editable: true, available: [],
    exposures: [...exposures.values()].map(row => ({...row, url: url(row.port)})),
  }));
  await page.exposeFunction("applyEdit", edit => {
    edits.push(edit);
    exposures.delete(edit.configuration.port);
  });
  await page.exposeFunction("launchPort", port => ({action: url(port), ticket: "test-ticket"}));
  await context.route(/^https:\/\/p\d+\.example\.test\//, route => {
    const port = Number(new URL(route.request().url()).hostname.split(".")[0].slice(1));
    return route.fulfill({body: exposures.has(port) ? `Application ${port}` : "Removed",
      status: exposures.has(port) ? 200 : 403, contentType: "text/plain"});
  });
  await page.setContent('<dialog><button data-integration-close>Close</button><div data-integration-content></div></dialog>');
  await page.addScriptTag({content: bundle.outputFiles[0].text});
  await page.evaluate(() => window.panel.openPanel(document.querySelector("dialog"), {
    read: window.readPanel, apply: window.applyEdit, launch: window.launchPort,
  }, {state: "Running"}));

  const row = port => page.getByRole("listitem").filter({has: page.getByText(String(port), {exact: true})});
  const openButton = port => row(port).getByRole("button", {name: "Open app"});
  assert.equal(await openButton(3000).isDisabled(), true);
  assert.equal(await row(3000).locator(".port-state.configured").count(), 0);
  assert.equal(await openButton(8080).isEnabled(), true);
  assert.equal(await row(8080).locator(".port-state.configured").count(), 1);
  // Only ready changes. The same display wording must now allow launch.
  exposures.get(3000).ready = true;
  await page.getByRole("button", {name: "Refresh port status"}).click();
  await row(3000).locator(".port-state.configured").waitFor();
  async function open(port) {
    const popup = context.waitForEvent("page");
    await openButton(port).click();
    const app = await popup;
    await app.getByText(`Application ${port}`, {exact: true}).waitFor();
    return app;
  }
  const first = await open(3000);
  const second = await open(8080);
  await page.getByRole("button", {name: "Remove port 3000"}).click();
  await row(3000).waitFor({state: "detached"});
  assert.deepEqual(edits, [{uid: "sandbox-uid", revision: 1, native_revision: "first",
    configuration: {action: "remove", port: 3000}}]);
  assert.equal(await openButton(8080).isEnabled(), true);
  assert.equal((await first.reload()).status(), 403);
  assert.equal((await second.reload()).status(), 200);
  assert.equal(await second.locator("body").innerText(), "Application 8080");
});
