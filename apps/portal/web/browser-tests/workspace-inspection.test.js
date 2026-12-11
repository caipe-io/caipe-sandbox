import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { build } from "esbuild";
import { chromium } from "playwright-core";

test("admin opens a service and a startup file and can retry a non-JSON failure", async t => {
  const bundle = await build({entryPoints:["web/main.js"], outdir:"out", bundle:true, write:false,
    format:"esm", external:["./terminal-runtime.js"], loader:{".css":"empty"}});
  const html = readFileSync("portal/static/index.html", "utf8").replaceAll("__PORTAL_BASE_PATH__", "");
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const scope = {uid:"workspace-uid", namespace:"demo"};
  const row = {...scope, id:"example", title:"Example sandbox", state:"Running", owner:"owner@example.test", integrations:[]};
  const source = {service:{name:"my-app.conf",content:"[program:my-app]\ncommand=python3 -m http.server 8080\n"},
                  startup:{name:"init.sh",content:"#!/bin/sh\necho ready\n"}};
  const resourcePolicy = {defaults:{cpu_request_millicores:500,cpu_limit_millicores:1000,
    memory_request_mib:1024,memory_limit_mib:2048,workspace_gib:5},
    cpu_millicores:{min:100,max:4000},memory_mib:{min:256,max:8192},workspace_gib:{min:5,max:100}};
  let failRead = false;
  const reads = [];
  await page.route("https://portal.test/**", route => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.pathname === "/") return route.fulfill({contentType:"text/html", body:html});
    if (url.pathname === "/assets/portal.js") return route.fulfill({contentType:"application/javascript",body:bundle.outputFiles[0].text});
    if (url.pathname === "/auth/config") return route.fulfill({json:{mode:"hosted"}});
    if (url.pathname === "/api/admin/sandboxes") return route.fulfill({json:{sandboxes:[row], user_id:"admin", role:"admin", controls:{},resource_policy:resourcePolicy}});
    const workspace = "/api/admin/sandboxes/example/workspace";
    if (url.pathname === workspace || url.pathname === workspace + "/read") {
      assert.deepEqual(Object.fromEntries(url.searchParams), scope);
      if (url.pathname === workspace) {
        assert.equal(req.method(), "GET");
        return route.fulfill({json:{files:Object.fromEntries(Object.entries(source).map(([kind,file]) =>
          [kind,[{name:file.name,exists:true,status:"applied"}]])), services:[],startup:[]}});
      }
      assert.equal(req.method(), "POST");
      const {kind, name} = req.postDataJSON();
      assert.equal(source[kind].name, name);
      reads.push(name);
      if (failRead) return route.fulfill({status:403,contentType:"text/html",body:"<html>Private gateway details</html>"});
      return route.fulfill({json:{content:source[kind].content,revision:"abc"}});
    }
    return route.fulfill({status:204});
  });
  await page.goto("https://portal.test/?view=admin");
  await page.getByRole("button",{name:"More actions for Example sandbox"}).click();
  await page.getByRole("button",{name:"Startup & services"}).click();
  const dialog = page.getByRole("dialog",{name:"Startup & services"});
  const service = dialog.getByLabel("Service configuration");
  await service.waitFor();
  assert.equal(await service.inputValue(), source.service.content);
  assert.equal(await service.getAttribute("readonly"), "");
  await dialog.getByRole("button",{name:/Startup scripts/}).click();
  const script = dialog.getByLabel("Startup script", {exact:true});
  await script.waitFor();
  assert.equal(await script.inputValue(), source.startup.content);
  failRead = true;
  await dialog.getByRole("button",{name:"Reload file"}).click();
  await dialog.getByRole("alert").getByText(/HTTP 403/).waitFor();
  assert.equal(await dialog.getByText(/Private gateway details|JSON.parse/).count(), 0);
  assert.equal(await script.count(), 0);
  failRead = false;
  await dialog.getByRole("button",{name:"Reload file"}).click();
  await script.waitFor();
  assert.equal(await script.inputValue(), source.startup.content);
  assert.deepEqual(reads, ["my-app.conf","init.sh","init.sh","init.sh"]);
});
