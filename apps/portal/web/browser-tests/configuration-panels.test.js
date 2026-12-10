import test from "node:test";
import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright-core";
import { readFileSync } from "node:fs";

test("custom values retain their types and drafts in both panel placements", async (t) => {
  const bundle = await build({
    stdin: {
      contents:
        'export {openPanels} from "./web/configuration-panels.js"; export {mountProfileOptions} from "./web/profile-options.js";',
      resolveDir: process.cwd(),
    },
    bundle: true,
    format: "iife",
    globalName: "portal",
    write: false,
  });
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  const html = readFileSync("portal/static/index.html", "utf8");
  await page.setContent(
    html.match(/<dialog id="integration-dialog"[\s\S]*?<\/dialog>/)[0],
  );
  await page.addStyleTag({ content: readFileSync("web/style.css", "utf8") });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.evaluate(() => {
    const fields = {
      "/flag": {
        schema: { type: "boolean", title: "Enabled" },
        inherited: true,
      },
      "/count": { schema: { type: "integer", title: "Workers" }, inherited: 2 },
      "/ratio": { schema: { type: "number", title: "Ratio" }, inherited: 0.5 },
      "/args": {
        schema: {
          type: "array",
          items: { type: "string" },
          title: "Arguments",
        },
        inherited: ["one"],
      },
      "/mode": {
        schema: { type: "integer", enum: [1, 2], title: "Mode" },
        inherited: 1,
      },
    };
    const dialog = document.querySelector("dialog");
    const saved = {};
    const panels = [
      {
        id: "options",
        title: "Edit other options",
        icon: "settings",
        mount: ({ root }) => {
          const slot = document.createElement("div");
          const save = document.createElement("button");
          save.textContent = "Save";
          root.append(slot, save);
          const inputs = portal.mountProfileOptions(slot, fields, saved, {
            editable: true,
          });
          save.onclick = () => Object.assign(saved, inputs.read());
        },
      },
      {
        id: "other",
        title: "Workload settings",
        icon: "settings",
        mount: ({ root }) => {
          root.textContent = "Workload";
        },
      },
    ];
    window.openExample = (grouped) =>
      portal.openPanels(dialog, {}, panels, "options", grouped);
    window.saved = saved;
    return window.openExample(true);
  });
  const section = page.locator("[data-panel-select]");
  await page.getByLabel("Enabled").selectOption({ label: "No" });
  await page.getByLabel("Workers").fill("3");
  await page
    .getByRole("spinbutton", { name: "Ratio", exact: true })
    .fill("0.75");
  await page.getByLabel("Mode", { exact: true }).selectOption({ label: "2" });
  await page.getByRole("button", { name: "Add item" }).click();
  await page.getByLabel("Arguments", { exact: true }).last().fill("two");
  await section.selectOption("other");
  await section.selectOption("options");
  assert.equal(await page.getByLabel("Workers").inputValue(), "3");
  assert.equal(
    await page
      .getByLabel("Mode", { exact: true })
      .evaluate((e) => e.parentElement.className),
    "select-field",
  );
  await page.getByRole("button", { name: "Save", exact: true }).click();
  assert.deepEqual(await page.evaluate(() => window.saved), {
    "/flag": false,
    "/count": 3,
    "/ratio": 0.75,
    "/args": ["one", "two"],
    "/mode": 2,
  });
  await page.locator("[data-integration-close]").click();
  await page.evaluate(() => window.openExample(false));
  assert(await section.isHidden());
  assert.equal(
    await page
      .getByRole("spinbutton", { name: "Ratio", exact: true })
      .inputValue(),
    "0.75",
  );
});

test("profile and namespace selects fill equal columns and stack on mobile", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  const html = readFileSync("portal/static/index.html", "utf8");
  await page.setContent(html.match(/<dialog id="create-dialog"[\s\S]*?<\/dialog>/)[0]);
  await page.addStyleTag({content:readFileSync("web/style.css", "utf8")});
  await page.evaluate(() => {
    document.querySelector("#sandbox-profile").add(new Option("Engineering (Legacy)"));
    document.querySelector("#sandbox-namespace").add(new Option("My namespace"));
    document.querySelector("dialog").showModal();
  });
  for (const width of [1000, 390]) {
    await page.setViewportSize({width, height:800});
    const profile = await page.getByLabel("Profile", {exact:true}).boundingBox();
    const namespace = await page.getByLabel("Namespace", {exact:true}).boundingBox();
    assert.ok(Math.abs(profile.width - namespace.width) <= 1);
    if (width > 550) assert.equal(profile.y, namespace.y);
    else assert.ok(namespace.y >= profile.y + profile.height && namespace.x === profile.x);
  }
});
