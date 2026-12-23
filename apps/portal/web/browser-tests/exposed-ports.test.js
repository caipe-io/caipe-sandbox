import assert from "node:assert/strict";
import test from "node:test";
import {readFileSync} from "node:fs";
import { build } from "esbuild";
import { chromium } from "playwright-core";

const html = readFileSync(new URL("../../portal/static/index.html", import.meta.url), "utf8");
const dialogs = html.match(/<dialog id="integration-dialog"[\s\S]*?<\/dialog>/)[0]
  + html.match(/<template id="sharing-template"[\s\S]*?<\/template>/)[0];

const styles = ["../style.css", "../integrations/exposed-ports/panel.css"]
  .map(path => readFileSync(new URL(path, import.meta.url), "utf8")).join("\n");

async function checkButtonSizes(dialog) {
  const buttons = await dialog.locator("button:visible").evaluateAll(items => items.map(button => {
    const {height, width} = button.getBoundingClientRect();
    return {name:button.outerHTML, height, width, radius:getComputedStyle(button).borderRadius,
      compact:button.classList.contains("button-compact"), icon:button.classList.contains("icon-button")};
  }));
  assert.ok(buttons.length);
  for (const button of buttons) {
    assert.equal(button.height, button.compact ? 32 : 36, button.name);
    assert.equal(button.radius, "8px", button.name);
    if (button.icon) assert.equal(button.width, button.height, button.name);
  }
}

async function checkRoutingColumns(page) {
  const port = await page.getByLabel("Application port", {exact:true}).boundingBox();
  const ingress = await page.getByLabel("Ingress class", {exact:true}).boundingBox();
  assert.ok(Math.abs(port.width - ingress.width) < 1, "Routing controls should have equal widths");
  assert.equal(ingress.y, port.y);
  assert.ok(Math.abs(ingress.x - (port.x + port.width) - 12) < 1, "Routing controls should be 12px apart");
}

async function checkDropdownLayout(select) {
  const {width, labelWidth, inset, positioned, containerWidth} = await select.evaluate(field => ({
    width:field.getBoundingClientRect().width, labelWidth:field.closest("label").getBoundingClientRect().width,
    inset:getComputedStyle(field.parentElement, "::after").insetInlineEnd,
    positioned:getComputedStyle(field.parentElement).position, containerWidth:field.parentElement.getBoundingClientRect().width,
  }));
  assert.ok(width < labelWidth, "The audience select should fit its choices");
  assert.equal(positioned, "relative");
  assert.equal(containerWidth, width);
  assert.equal(inset, "12px");
}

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
  await page.setContent(dialogs);
  await page.addStyleTag({content:styles});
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
  // The pending route schedules a real status poll while the confirmation is open.
  await row(3000).getByRole("button", {name:"Remove port 3000"}).click();
  exposures.get(3000).ready = true;
  await row(3000).locator(".port-state.configured").waitFor();
  const cancel = row(3000).getByRole("button", {name:"Cancel", exact:true});
  assert.equal(await cancel.isVisible(), true);
  assert.equal(await cancel.evaluate(button => button === document.activeElement), true);
  assert.equal(edits.length, 0);
  await cancel.click();
  assert.equal(await cancel.isVisible(), false);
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
  await page.getByRole("button", {name: "Refresh port status"}).click();
  await row(3000).getByRole("button", {name:"Remove", exact:true}).click();
  await row(3000).waitFor({state: "detached"});
  assert.deepEqual(edits, [{uid: "sandbox-uid", revision: 1, native_revision: "first",
    configuration: {action: "remove", port: 3000}}]);
  assert.equal(await openButton(8080).isEnabled(), true);
  assert.equal((await first.reload()).status(), 403);
  assert.equal((await second.reload()).status(), 200);
  assert.equal(await second.locator("body").innerText(), "Application 8080");
});

test("owners choose a class only when adding or re-exposing a port", async t => {
  const bundle = await build({
    entryPoints:["web/integrations/exposed-ports/index.js"], bundle:true, write:false,
    format:"iife", globalName:"panel", loader:{".css":"empty"},
  });
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  const exposures = [];
  const classes = [{name:"internal", label:"Internal network", url_template:"https://s-demo-p{port}.internal.example.net/"}];
  await page.exposeFunction("readPanel", () => ({
    uid:"vm", revision:1, editable:true, can_edit:true, any_port:true,
    ingress_classes:classes, available:[], exposures,
  }));
  await page.exposeFunction("savePort", ({configuration, native_revision}) => {
    const {action, port, ingressClass} = configuration;
    if (action === "remove") {
      assert.equal(native_revision, "r1");
      assert.equal(ingressClass, undefined);
      exposures.pop();
      return;
    }
    assert.equal(action, "add");
    assert.equal(native_revision, "none");
    exposures.push({port, ready:true, status:"Ingress configured", revision:"r1",
                    sharing:configuration.sharing});
    const row = exposures[0];
    row.ingress_class = ingressClass;
    row.url = classes.find(choice => choice.name === ingressClass).url_template.replace("{port}", port);
  });
  await page.setContent(dialogs);
  await page.addStyleTag({content:styles});
  await page.addScriptTag({content:bundle.outputFiles[0].text});
  await page.evaluate(() => window.panel.openPanel(document.querySelector("dialog"), {
    read:window.readPanel, apply:window.savePort, launch:() => {},
  }, {state:"Running"}));

  const add = page.getByRole("button", {name:"Expose new port"});
  const select = page.getByLabel("Ingress class", {exact:true});
  await add.click();
  assert.ok(await select.isHidden());
  const port = page.getByRole("spinbutton", {name:"Application port"});
  const save = page.getByRole("button", {name:"Save", exact:true});
  const required = page.getByRole("alert").filter({hasText:"Enter the port your app listens on"});
  await required.waitFor();
  assert.equal(await port.getAttribute("aria-describedby"), await required.getAttribute("id"));
  assert.equal(await port.getAttribute("aria-invalid"), "true");
  assert.ok(await save.isDisabled());
  await port.fill("3000");
  assert.ok(await required.isHidden());
  assert.equal(await port.getAttribute("aria-invalid"), null);
  assert.ok(await save.isEnabled());
  await port.fill("");
  await required.waitFor();
  assert.ok(await save.isDisabled());
  await page.getByRole("button", {name:"Cancel"}).click();
  classes.push({name:"external", label:"Internet-facing", url_template:"https://s-demo-p{port}.external.example.net/"});
  await page.getByRole("button", {name:"Refresh port status"}).click();
  await add.click();
  await select.waitFor();
  await checkRoutingColumns(page);
  assert.equal(await select.inputValue(), "internal");
  assert.equal(await select.locator("option:checked").textContent(), "Internal network");
  const audience = page.getByLabel("Sharing with");
  const url = page.getByLabel("Link preview");
  const warning = page.locator("#sharing-description.sharing-warning");
  await page.evaluate(() => Object.defineProperty(navigator, "clipboard", {value:{
    writeText: async value => { window.copiedUrl = value; },
  }}));
  await audience.selectOption("link");
  assert.match(await warning.innerText(), /without signing in to CAIPE.*Save to apply/);
  assert.ok(await url.isVisible());
  assert.ok(await page.getByRole("button", {name:"Copy link", exact:true}).isDisabled());
  await page.getByRole("spinbutton").fill("65536");
  await page.getByRole("alert").filter({hasText:"Enter a port from 1 to 65535."}).waitFor();
  await page.getByRole("spinbutton").fill("3000");
  assert.equal(await url.inputValue(), "https://s-demo-p3000.internal.example.net/");
  await select.selectOption("external");
  await page.getByRole("spinbutton").fill("8080");
  await page.getByRole("button", {name:"Copy link", exact:true}).click();
  assert.equal(await page.evaluate(() => window.copiedUrl), "https://s-demo-p8080.external.example.net/");
  await page.getByRole("button", {name:"Cancel"}).click();
  assert.equal(exposures.length, 0);
  await add.click();
  assert.equal(await audience.inputValue(), "private");
  assert.ok(await url.isVisible());
  assert.ok(await page.getByRole("button", {name:"Copy link", exact:true}).isDisabled());
  await page.getByRole("spinbutton").fill("8080");
  await select.selectOption("external");
  await audience.selectOption("link");
  await page.getByRole("button", {name:"Save", exact:true}).click();
  const row = page.getByRole("listitem");
  await row.getByText("Internet-facing").waitFor();
  assert.equal(exposures[0].sharing.mode, "link");
  await row.getByRole("button", {name:"Edit port 8080"}).click();
  await page.setViewportSize({width:375, height:760});
  await checkRoutingColumns(page);
  assert.equal(await url.inputValue(), exposures[0].url);
  assert.equal(await warning.innerText(), "Anyone who can reach this link can open the app without signing in to CAIPE.");
  for (const mode of ["people", "private"]) {
    await audience.selectOption("link");
    await audience.selectOption(mode);
    assert.ok(await warning.isHidden());
  }
  for (const label of ["Application port", "Ingress class"]) {
    const field = page.getByLabel(label, {exact:true});
    assert.equal(await field.getAttribute("readonly"), "");
    assert.equal(await field.getAttribute("title"), "Please delete and recreate to change.");
  }
  await page.getByRole("button", {name:"Cancel"}).click();
  assert.equal(await row.getByRole("combobox").count(), 0);
  assert.equal(await row.getByRole("button", {name:/change class/i}).count(), 0);
  await row.getByRole("button", {name:"Remove port 8080"}).click();
  await row.getByRole("button", {name:"Remove", exact:true}).click();
  await row.waitFor({state:"detached"});
  await add.click();
  assert.equal(await select.inputValue(), "internal");
  await page.getByRole("spinbutton").fill("8080");
  await page.getByRole("button", {name:"Save", exact:true}).click();
  await row.getByText("Internal network", {exact:true}).waitFor();
  assert.equal(exposures[0].sharing.mode, "private");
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
    port, revision: String(port), ready:true, status:"App route configured", ingress_class:"@shared",
    url:`https://p${port}.apps.example.net/`, sharing: {mode:"private", people:[]},
  }));
  await page.exposeFunction("readPanel", () => ({
    uid:"vm", revision:1, editable:true, can_edit:true, available:[], exposures,
    ingress_classes:[{name:"@shared",label:"Public apps",shared:true,domain:"apps.example.net"}],
  }));
  await page.exposeFunction("saveAccess", edit => {
    assert.equal(edit.configuration.action, "share");
    const row = exposures.find(item => item.port === edit.configuration.port);
    assert.equal(row.revision, edit.native_revision);
    row.sharing = edit.configuration.sharing;
    if (row.sharing.mode === "link") {
      assert.equal(edit.configuration.draft, "draft-link");
      row.url = "https://fresh.apps.example.net/";
    }
  });
  await page.setContent(dialogs);
  await page.addStyleTag({content:styles});
  await page.addScriptTag({content:bundle.outputFiles[0].text});
  await page.evaluate(() => window.panel.openPanel(document.querySelector("dialog"), {
    read:window.readPanel, apply:window.saveAccess,
    draftAppUrl:async () => ({url:"https://fresh.apps.example.net/", token:"draft-link"}),
  }, {state:"Running"}));
  await checkButtonSizes(page.locator("#integration-dialog"));
  const sharing = page.getByRole("button", {name:"Edit port 8080"});
  const accessLine = page.getByRole("listitem").filter({has:sharing}).locator(".port-destination small");
  const notice = page.locator("#sharing-dialog").getByText("New link generated", {exact:true});
  assert.equal(await accessLine.innerText(), "Sharing with: Only me");
  await sharing.click();
  const audience = page.getByLabel("Sharing with");
  assert.equal(await audience.inputValue(), "private");
  await checkDropdownLayout(audience);
  await checkButtonSizes(page.locator("#sharing-dialog"));
  // Dismissing a draft leaves the active port and the panel intact.
  await audience.selectOption("link");
  await notice.waitFor();
  assert.equal(await page.getByLabel("Link preview").inputValue(), "https://fresh.apps.example.net/");
  assert.ok(await page.getByText(/Saving permanently retires the current link/).isVisible());
  await audience.selectOption("private");
  assert.equal(await notice.count(), 0);
  assert.equal(await page.getByLabel("Link preview").inputValue(), exposures[1].url);
  await audience.selectOption("link");
  await notice.waitFor();
  await page.getByRole("button", {name:"Close port editor"}).click();
  await page.locator("#sharing-dialog").waitFor({state:"detached"});
  assert.equal(exposures[1].sharing.mode, "private");
  assert.equal(await sharing.evaluate(button => button === document.activeElement), true);
  await sharing.click();
  await audience.selectOption("people");
  assert.equal(await notice.count(), 0);
  await page.getByLabel("Recipient email").fill("reviewer@example.net");
  await page.getByRole("button",{name:"Save"}).click();
  await page.getByRole("status").filter({hasText:"Access updated"}).waitFor();
  assert.deepEqual(exposures[1].sharing, {mode:"people",people:["reviewer@example.net"]});
  assert.equal(await accessLine.innerText(), "Sharing with: Specific people");
  const badges = await page.evaluate(ports => {
    const group = document.createElement("div");
    group.innerHTML = window.panel.portBadges(ports, 'data-id="sandbox-a"');
    const buttons = group.querySelectorAll('button[data-action="integration-panel"][data-panel="exposedPorts"][data-id="sandbox-a"][aria-haspopup="dialog"]');
    return [...buttons].map(element => [element.textContent, !!element.querySelector("svg"), element.getAttribute("aria-label")]);
  }, exposures.map(e => ({port:e.port, mode:e.sharing.mode})));
  assert.deepEqual(badges, [[":3000",false,"Port 3000 · Owner only"],[":8080",true,"Port 8080 · Specific people"]]);
  await sharing.click();
  await audience.selectOption("link");
  assert.equal(await page.getByText(/without signing in/).isVisible(), true);
  await notice.waitFor();
  await page.getByRole("button",{name:"Save"}).click();
  await page.getByText("Anyone with the link",{exact:true}).filter({visible:true}).first().waitFor();
  assert.deepEqual(exposures[1].sharing,{mode:"link",people:[]});
  assert.equal(await page.locator("#integration-dialog").getByText("New link generated").count(), 0);
});

test("namespace sharing uses the common dialog and preserves per-person roles and scope", async t => {
  const bundle = await build({entryPoints:["web/sharing-dialog.js"], bundle:true,
    write:false, format:"iife", globalName:"sharing"});
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.setContent(dialogs);
  await page.addStyleTag({content:styles});
  await page.addScriptTag({content:bundle.outputFiles[0].text});
  const writes = [];
  let members = {"sam@example.test":"shell"};
  let rejectNext = true;
  await page.exposeFunction("saveMembers", grants => {
    if (rejectNext) {
      rejectNext = false;
      throw new Error("Unable to save access");
    }
    writes.push(grants);
    members = grants;
  });
  const open = () => page.evaluate(sharing => {
    window.sharing.openNamespaceSharing({namespace:"demo", sharing}, [{title:"App"}, {title:"Worker"}],
      "https://portal.example.test/?owner=owner", async () => [{email:"lee@example.test", name:"Lee"}], window.saveMembers);
  }, members);
  await open();
  const dialog = page.getByRole("dialog", {name:"Share sandbox", exact:true});
  const audience = dialog.getByLabel("Who can access this namespace?");
  assert.deepEqual(await audience.locator("option").allTextContents(), ["No collaborators","Specific people"]);
  assert.equal(await audience.inputValue(), "people");
  assert.match(await page.getByRole("note").innerText(), /App · Worker/);
  await page.setViewportSize({width:375, height:760});
  await checkDropdownLayout(audience);
  await checkButtonSizes(page.locator("#sharing-dialog"));
  const input = page.getByLabel("Recipient email");
  await input.fill("Lee");
  await page.getByRole("option", {name:/Lee · lee/}).click();
  await page.getByRole("button", {name:"Add person"}).click();
  await page.getByRole("combobox", {name:"Access for sam@example.test"}).selectOption("view");
  await page.getByRole("button", {name:"Save access"}).click();
  await page.getByRole("alert").filter({hasText:"Unable to save access"}).waitFor();
  assert.equal(writes.length, 0);
  assert.equal(await page.getByRole("combobox", {name:"Access for sam@example.test"}).inputValue(), "view");
  await page.getByRole("button", {name:"Save access"}).click();
  await page.locator("#sharing-dialog").waitFor({state:"detached"});
  assert.deepEqual(writes, [{"sam@example.test":"view","lee@example.test":"view"}]);

  await open();
  await page.getByRole("button", {name:"Remove lee@example.test"}).click();
  await page.keyboard.press("Escape");
  await page.locator("#sharing-dialog").waitFor({state:"detached"});
  assert.equal(writes.length, 1);
  await open();
  assert.equal(await page.getByRole("button", {name:"Remove lee@example.test"}).isVisible(), true);
  await audience.selectOption("private");
  await page.getByRole("button", {name:"Save access"}).click();
  await page.locator("#sharing-dialog").waitFor({state:"detached"});
  assert.deepEqual(writes[1], {});
  await open();
  assert.equal(await audience.inputValue(), "private");
  await page.getByRole("button", {name:"Cancel"}).click();
  assert.equal(writes.length, 2);
});


test("shared app URL previews are inactive until the exact draft is saved", async t => {
  const bundle = await build({
    entryPoints:["web/integrations/exposed-ports/index.js"], bundle:true, write:false,
    format:"iife", globalName:"panel", loader:{".css":"empty"},
  });
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  const writes = [];
  const denied = "This subdomain is reserved by your platform. Choose another name or use a generated URL.";
  let drafts = 0;
  await page.exposeFunction("savePort", ({configuration}) => {
    if (configuration.customName === "sso") throw new Error(denied);
    writes.push(configuration);
  });
  await page.exposeFunction("prepare", (port, name) => {
    if (name === "sso") throw new Error(denied);
    if (!name) drafts++;
    return {url:"https://" + (name || "app-" + String(drafts).padStart(26, "g")) + ".apps.example.net/", token:"draft-" + drafts};
  });
  await page.setContent(dialogs);
  await page.addStyleTag({content:styles});
  await page.addScriptTag({content:bundle.outputFiles[0].text});
  await page.evaluate(() => {
    Object.defineProperty(navigator, "clipboard", {value:{writeText: value => { window.copied = value; }}});
    return window.panel.openPanel(document.querySelector("dialog"), {
      read:() => ({uid:"demo", revision:1, custom_names:true, can_edit:true, editable:true, available:[{port:8080,revision:"none"}],
        exposures:[], ingress_classes:[{name:"internal",label:"Internal"}, {name:"@shared",label:"Public apps",shared:true,domain:"apps.example.net"}]}),
      apply:window.savePort, draftAppUrl:window.prepare,
    }, {state:"Running"});
  });
  async function showDraft() {
    await page.getByRole("button", {name:"Expose new port"}).click();
    await page.getByLabel("Route", {exact:true}).selectOption("@shared");
    await page.getByLabel("Sharing with").selectOption("link");
    await page.getByText("Becomes active when you save.").waitFor();
    await page.getByRole("button", {name:"Copy link",exact:true}).click();
    return page.evaluate(() => window.copied);
  }
  const first = await showDraft();
  await page.getByRole("button", {name:"Cancel"}).click();
  assert.equal(writes.length, 0);
  const second = await showDraft();
  assert.notEqual(first, second);
  assert.equal(await page.getByLabel("Link preview").inputValue(), second);
  await page.getByRole("checkbox", {name:"Request custom domain"}).check();
  const input = page.getByLabel("Custom subdomain");
  await input.fill("bad.name");
  await page.getByRole("alert").filter({hasText:"Use lowercase letters"}).waitFor();
  assert.equal(await page.getByLabel("Link preview").inputValue(), "https://bad.name.apps.example.net/");
  assert.ok(await page.getByRole("button", {name:"Copy link",exact:true}).isDisabled());
  await input.fill("sso");
  await input.press("Tab");
  assert.equal(await page.getByLabel("Link preview").inputValue(), "https://sso.apps.example.net/");
  await page.getByRole("alert").filter({hasText:denied}).waitFor();
  assert.ok(await page.getByRole("button", {name:"Save",exact:true}).isDisabled());
  await page.getByLabel("Request custom domain").uncheck();
  await page.getByRole("button", {name:"Copy link",exact:true}).click();
  assert.equal(await page.evaluate(() => window.copied), second);
  assert.ok(await page.getByRole("alert").isHidden());
  await page.getByLabel("Request custom domain").check();
  assert.equal(writes.length, 0);
  await input.fill("xyz");
  await page.getByLabel("Custom subdomain").press("Tab");
  await page.waitForFunction(() => document.querySelector('[data-link] input').value.includes("xyz."));
  assert.equal(await page.getByLabel("Link preview").inputValue(), "https://xyz.apps.example.net/");
  await page.getByRole("button", {name:"Save",exact:true}).click();
  assert.deepEqual(writes, [{action:"add",port:8080,sharing:{mode:"link",people:[]},ingressClass:"@shared",customName:"xyz"}]);

  await page.getByRole("button", {name:"Expose new port"}).click();
  await page.getByLabel("Route", {exact:true}).selectOption("@shared");
  const copy = page.getByRole("button", {name:"Copy link",exact:true});
  await copy.click();
  const generated = await page.evaluate(() => window.copied);
  const draftCount = drafts;
  await page.getByLabel("Request custom domain").check();
  await input.fill("alternate");
  await page.getByLabel("Request custom domain").uncheck();
  await copy.click();
  assert.equal(await page.evaluate(() => window.copied), generated);
  assert.equal(drafts, draftCount);
  await page.getByRole("button", {name:"Save",exact:true}).click();
  assert.deepEqual(writes.at(-1), {action:"add",port:8080,sharing:{mode:"private",people:[]},
    ingressClass:"@shared",draft:"draft-" + draftCount});

});

test("editing a public hostname previews locally and keeps the original on cancel or conflict", async t => {
  const bundle = await build({entryPoints:["web/integrations/exposed-ports/index.js"], bundle:true,
    write:false, format:"iife", globalName:"panel", loader:{".css":"empty"}});
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  const original = {port:8080, url:"https://first.apps.example.net/", custom_name:"first", ingress_class:"@shared",
    revision:"r1", ready:true, status:"App route configured", sharing:{mode:"link",people:[]}};
  let exposure = original;
  const saves = [];
  await page.exposeFunction("readPort", () => ({uid:"demo", revision:1, editable:true, can_edit:true,
    custom_names:true, available:[], exposures:[exposure],
    ingress_classes:[{name:"@shared",label:"Public apps",domain:"apps.example.net",shared:true}]}));
  await page.exposeFunction("savePort", ({configuration}) => {
    saves.push(configuration);
    if (configuration.customName === "taken") throw new Error("App URL already claimed or retired.");
    if (!configuration.customName) return;
    exposure = {...original, custom_name:configuration.customName, url:`https://${configuration.customName}.apps.example.net/`};
  });
  await page.setContent(dialogs);
  await page.addStyleTag({content:styles});
  await page.addScriptTag({content:bundle.outputFiles[0].text});
  await page.evaluate(() => window.panel.openPanel(document.querySelector("dialog"), {
    read:window.readPort, draftAppUrl:async () => ({}), apply:async edit => {
      try { await window.savePort(edit); }
      catch (error) { error.status = 409; throw error; }
    },
  }, {state:"Running"}));
  const edit = page.getByRole("button", {name:"Edit port 8080"});
  const name = page.getByLabel("Custom subdomain");
  const save = page.getByRole("button", {name:"Save",exact:true});
  await edit.click();
  assert.ok(await page.getByLabel("Request custom domain").isChecked());
  assert.equal(await name.inputValue(), "first");
  const audience = page.getByLabel("Sharing with");
  await audience.selectOption("private");
  assert.ok(!await page.getByLabel("Request custom domain").isChecked());
  await audience.selectOption("link");
  assert.ok(await page.getByLabel("Request custom domain").isChecked());
  assert.equal(await page.getByLabel("Link preview").inputValue(), original.url);
  await name.fill("second");
  assert.equal(await page.getByLabel("Link preview").inputValue(), "https://second.apps.example.net/");
  await page.getByRole("button", {name:"Close port editor"}).click();
  assert.deepEqual(saves, []);
  await edit.click();
  assert.equal(await name.inputValue(), "first");
  await name.fill("taken");
  await save.click();
  await page.getByRole("alert").filter({hasText:"already claimed"}).waitFor();
  assert.equal(exposure, original);
  assert.ok(await save.isDisabled());
  assert.ok(await page.getByRole("button", {name:"Copy link",exact:true}).isDisabled());
  await page.getByLabel("Request custom domain").uncheck();
  assert.equal(await page.getByLabel("Link preview").inputValue(), original.url);
  await save.click();
  await page.locator("#sharing-dialog").waitFor({state:"detached"});
  assert.deepEqual(saves.at(-1), {action:"share",port:8080,sharing:original.sharing});
  await edit.click();
  await name.fill("second");
  await save.click();
  await page.getByRole("listitem").getByText("https://second.apps.example.net/").waitFor();
  assert.deepEqual(saves.at(-1), {action:"edit",port:8080,customName:"second",sharing:original.sharing});
});
