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

test("ports start private and the people badge follows only the port whose access was saved", async t => {
  const bundle = await build({
    entryPoints: ["web/integrations/exposed-ports/index.js"], bundle: true, write: false,
    format: "iife", globalName: "panel", loader: {".css": "empty"},
  });
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  const exposures = [3000, 8080].map(port => ({
    port, revision: String(port), ready:true, status:"Ingress configured",
    url:`https://p${port}.preview.example.net/`, sharing: {mode:"private", people:[]},
  }));
  await page.exposeFunction("readPanel", () => ({
    uid:"vm", revision:1, editable:true, can_edit:true, available:[], exposures,
  }));
  await page.exposeFunction("saveAccess", edit => {
    assert.equal(edit.configuration.action, "share");
    const row = exposures.find(item => item.port === edit.configuration.port);
    assert.equal(row.revision, edit.native_revision);
    row.sharing = edit.configuration.sharing;
  });
  await page.setContent('<dialog><button data-integration-close>Close</button><div data-integration-content></div></dialog>');
  await page.addScriptTag({content:bundle.outputFiles[0].text});
  await page.evaluate(() => window.panel.openPanel(document.querySelector("dialog"), {
    read:window.readPanel, apply:window.saveAccess,
  }, {state:"Running"}));
  const sharing = page.getByRole("button", {name:"Sharing for port 8080"});
  await sharing.click();
  const audience = page.getByLabel("Who can open this app?");
  assert.equal(await audience.inputValue(), "private");
  await audience.selectOption("people");
  await page.getByLabel(/Email addresses/).fill("reviewer@example.net");
  await page.getByRole("button",{name:"Save access"}).click();
  await page.getByRole("status").filter({hasText:"Access updated"}).waitFor();
  assert.deepEqual(exposures[1].sharing, {mode:"people",people:["reviewer@example.net"]});
  const badges = await page.evaluate(ports => {
    const group = document.createElement("div");
    group.innerHTML = window.panel.portBadges(ports);
    return [...group.children].map(element => [element.textContent, !!element.querySelector("svg"), element.getAttribute("aria-label")]);
  }, exposures.map(e => ({port:e.port, mode:e.sharing.mode})));
  assert.deepEqual(badges, [[":3000",false,"Port 3000 · Owner only"],[":8080",true,"Port 8080 · Specific people"]]);
  await sharing.click();
  await audience.selectOption("link");
  assert.equal(await page.getByText(/without signing in/).isVisible(), true);
  await page.getByRole("button",{name:"Save access"}).click();
  await page.getByText("Anyone with the link",{exact:true}).filter({visible:true}).first().waitFor();
  assert.deepEqual(exposures[1].sharing,{mode:"link",people:[]});
});
