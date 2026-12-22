import test from "node:test";
import assert from "node:assert/strict";
import { portalPage, allocation, policy } from "./portal-page.js";

function sample() {
  const now = Math.floor(Date.now()/1000);
  const terminal = {channel:"terminal",actor:"Alice",at:now-1200};
  const mcp = {channel:"mcp",actor:"Sam",at:now-120};
  const activity = {last:mcp,terminal,mcp,opens:6,calls:42,requests:1284,errors:2,active_terminals:2,
    mcp_enabled:true,observed_at:now,terminal_coverage:"complete",
    ports:[{port:8080,mode:"link",requests:1196,errors:2},{port:9001,mode:"private",requests:88,errors:0}]};
  const rows = ["research-lab","webhooks","analytics"].map((title,i) => ({
    id:"lab-"+i,portal_id:"id-"+i,uid:"uid-"+i,resource_version:"4",namespace:"research",owner:"alice",title,
    state:i===1?"Suspended":"Running",allocation,activity,can_view_activity:true,can_share:true,can_shell:true,
    control_panels:[{id:"exposedPorts",title:"Expose ports and apps",icon:"globe",placements:["overflow"]}],
    mcp:{enabled:true},admin_control:{disabled:false},can_manage:true,integrations:[],helpers:[],
    active_terminals:i===1?0:2,exposed_ports:activity.ports,profile_update:!!i,
    scheduled_update:i===2?{status:"scheduled",scheduled_for:new Date(Date.now()+3600000).toISOString(),restart:true}:null,
  }));
  return {rows,activity};
}

test("admin preserves specific IDs across pages, reviews stale records and submits eligible targets only", async t => {
  const {rows,activity} = sample();
  const writes = [], errors = [];
  let stale = true;
  const page = await portalPage(t,rows,(route,path) => {
    const req = route.request();
    const params = new URL(req.url()).searchParams;
    if (path === "/api/admin/sandboxes") {
      const next = !!params.get("after");
      return route.fulfill({json:{sandboxes:params.get("q") ? [] : next ? rows.slice(2) : rows.slice(0,2),
        page:{matching:params.get("q") ? 0 : 3,next_after:next ? null : "cursor"},
        profiles:[{title:"Engineering",id:"engineering"}],fleet:{total:3,link_ports:3},
        terminal_activity:{total:4,coverage:"complete",observed_at:activity.observed_at},
        role:"admin",controls:{},user_id:"admin",resource_policy:policy,mcp:{enabled:true}}});
    }
    if (path.endsWith("/selection")) {
      const {ids} = req.postDataJSON();
      const sandboxes = ids.map(id=>rows.find(s=>s.portal_id===id));
      if (stale) sandboxes[0] = {...sandboxes[0],uid:"replacement"};
      return route.fulfill({json:{sandboxes,terminal_activity:{coverage:"complete"}}});
    }
    if (path.endsWith("/activity")) return route.fulfill({json:activity});
    if (path === "/api/restarts/review") return route.fulfill({json:{
      proofs:["proof"], active_terminals:2, deadline:Math.floor(Date.now()/1000)+3600,
    }});
    if (path === "/api/restarts") {
      const {action,targets} = req.postDataJSON();
      writes.push([action,targets,params.get("admin")]);
      return route.fulfill({status:202,json:{}});
    }
    if (path.endsWith("/control")) writes.push([path,params.get("uid"),req.postDataJSON()]);
    return route.fulfill({status:204});
  });
  page.on("pageerror", e => errors.push(e.message));
  await page.setViewportSize({width:1300,height:800});
  await page.goto("https://portal.test/?view=admin");
  await page.getByLabel("Select this page only").check();
  await page.getByLabel("Last interaction for research-lab").click();
  const modal = page.locator("#activity-dialog");
  await modal.getByText("Sam · MCP").waitFor();
  const detail = await modal.locator("section").innerText();
  for (const name of ["Activity","Recent interactions","App traffic"]) {
    assert.ok(await modal.getByRole("heading",{level:3,name}).isVisible());
  }
  assert.ok(await modal.locator(".usage-stats").evaluate(el=>el.offsetHeight < 60));
  if (process.env.INVENTORY_SCREENSHOTS) await page.screenshot({path:process.env.INVENTORY_SCREENSHOTS+"/activity.png"});
  await page.keyboard.press("Escape");
  await page.getByRole("button",{name:"Columns"}).click();
  await page.getByLabel("Last MCP call",{exact:true}).check();
  await page.keyboard.press("Escape");
  await page.locator("th").getByText("Last MCP call").waitFor();
  if (process.env.INVENTORY_SCREENSHOTS) await page.screenshot({path:process.env.INVENTORY_SCREENSHOTS+"/inventory.png"});
  await page.getByLabel("More actions for webhooks").click();
  const popover = page.locator("#admin-row-actions");
  await popover.getByText("User restrictions").waitFor();
  if (process.env.INVENTORY_SCREENSHOTS) await page.screenshot({path:process.env.INVENTORY_SCREENSHOTS+"/row-actions.png"});
  await page.keyboard.press("Escape");
  await page.getByRole("button",{name:"Next"}).click();
  await page.getByLabel("Select analytics").check();
  assert.match(await page.locator("#selection-count").innerText(),/3 selected · 2 off this page/);
  await page.getByRole("searchbox",{name:"Search"}).fill("none");
  await page.getByText("No matching sandboxes on this page.").waitFor();
  await page.locator("#bulk-trigger").click();
  await page.locator("#suspend-selected").click();
  const dialog = page.locator("#selection-dialog");
  await dialog.getByText("Changed",{exact:true}).waitFor();
  assert.ok(await dialog.locator("[data-apply]").isDisabled());
  await dialog.getByRole("button",{name:"Deselect research-lab"}).click();
  stale = false;
  await dialog.getByRole("button",{name:"Cancel"}).click();
  await page.locator("#bulk-trigger").click();
  await page.locator("#suspend-selected").click();
  await dialog.getByText("Skip",{exact:true}).waitFor();
  if (process.env.INVENTORY_SCREENSHOTS) await page.screenshot({path:process.env.INVENTORY_SCREENSHOTS+"/selection.png"});
  await dialog.locator("[data-owners]").check();
  await dialog.getByRole("button",{name:"Suspend 1"}).click();
  await dialog.waitFor({state:"hidden"});
  assert.deepEqual(writes,[["suspend",[{id:"id-2",uid:"uid-2",revision:4}],"true"]]);
  await page.goto("https://portal.test/");
  await page.emulateMedia({colorScheme:"dark"});
  const card = page.getByRole("article").first();
  await card.getByLabel("Sandbox actions").click();
  const menu = page.locator("#admin-row-actions");
  assert.equal(await menu.getByText("User restrictions").count(),0);
  if (process.env.INVENTORY_SCREENSHOTS) await page.screenshot({path:process.env.INVENTORY_SCREENSHOTS+"/actions.png"});
  await page.keyboard.press("Escape");
  assert.ok(await card.getByLabel("Sandbox actions").evaluate(el=>el===document.activeElement));
  await card.getByLabel("Sandbox actions").click();
  await menu.getByText("Activity & traffic").click();
  await modal.getByText("Sam · MCP").waitFor();
  const stable = text => text.replace(/\d+m ago/g,"recent");
  assert.equal(stable(await modal.locator("section").innerText()),stable(detail));
  if (process.env.INVENTORY_SCREENSHOTS) await modal.screenshot({path:process.env.INVENTORY_SCREENSHOTS+"/activity-dark.png"});
  await page.setViewportSize({width:390,height:810});
  assert.ok(await modal.evaluate(el=>el.scrollWidth <= el.clientWidth));
  assert.deepEqual(errors,[]);
});

test("filters and ordering follow browser history without persisting selected identities", async t => {
  const {rows} = sample();
  const page = await portalPage(t,rows,(route,path) => {
    if (path !== "/api/admin/sandboxes") return route.fulfill({status:204});
    const p = new URL(route.request().url()).searchParams;
    return route.fulfill({json:{sandboxes:p.has("ports") ? rows.slice(1) : rows,
      page:{matching:3},fleet:{total:3,link_ports:3},controls:{},user_id:"admin",role:"admin",resource_policy:policy}});
  });
  await page.setViewportSize({width:390,height:810});
  await page.goto("https://portal.test/?view=admin");
  await page.getByLabel("Select research-lab").check();
  await page.getByLabel("Apps exposed").selectOption("private");
  await page.getByLabel("Update scheduled",{exact:true}).check();
  await page.getByLabel("Update available",{exact:true}).check();
  await page.getByLabel("Sort by").selectOption("owner");
  await page.locator("#fleet-direction").click();
  const params = new URL(page.url()).searchParams;
  assert.equal(params.get("ports"),"private");
  assert.deepEqual(params.getAll("update"),["scheduled","available"]);
  assert.equal(params.get("sort"),"owner");
  assert.equal(params.get("direction"),"desc");
  assert.ok(!page.url().includes("id-0"));
  await page.getByText("1 selected · 1 off this page",{exact:true}).waitFor();
  assert.ok(await page.locator(".admin-inventory").evaluate(el=>el.scrollWidth <= el.clientWidth));
  await page.goBack();
  assert.equal(new URL(page.url()).searchParams.get("direction"),"asc");
  await page.locator("#fleet-reset").click();
  await page.locator('[data-select-sandbox="id-0"]:checked').waitFor();
  await page.reload();
  await page.getByLabel("Select research-lab").waitFor();
  assert.ok(!await page.getByLabel("Select research-lab").isChecked());
});

test("Actions stays clear of its trigger and toggles closed on rows and cards", async t => {
  const {rows,activity} = sample();
  Object.assign(rows[0],{owner:"alex.morgan@example.org",namespace:"research-development-2026",
    native_id:"sandbox-a3150c61ea304b70bd4983e56e200adc"});
  const page = await portalPage(t,rows,route => route.fulfill({json:{
    sandboxes:rows, page:{matching:3}, fleet:{total:3,link_ports:3},
    terminal_activity:{total:4,coverage:"complete",observed_at:activity.observed_at},
    profiles:[{title:"Engineering",id:"engineering"}], controls:{},user_id:"admin",
    role:"admin",resource_policy:policy,mcp:{enabled:true},
  }}));
  const menu = page.locator("#admin-row-actions");
  async function toggle(trigger) {
    await trigger.click();
    await menu.waitFor();
    const remove = menu.getByRole("button",{name:"Delete sandbox"});
    const style = await remove.evaluate(el => {
      const {backgroundColor,color} = getComputedStyle(el);
      return {backgroundColor,color,icon:getComputedStyle(el.querySelector(".icon")).color};
    });
    assert.equal(style.backgroundColor,"rgba(0, 0, 0, 0)");
    assert.equal(style.color,style.icon);
    assert.ok(["rgb(188, 48, 67)","rgb(250, 146, 146)"].includes(style.color));
    if (process.env.INVENTORY_SCREENSHOTS) await menu.screenshot({path:process.env.INVENTORY_SCREENSHOTS+
      (page.url().includes("admin")?"/admin-menu.png":"/owner-menu.png")});
    await page.evaluate(() => document.getElementById("refresh").onclick());
    assert.equal(await trigger.getAttribute("aria-expanded"),"true");
    assert.ok(await trigger.evaluate(button => {
      const a = button.getBoundingClientRect();
      const b = document.getElementById("admin-row-actions").getBoundingClientRect();
      return b.left >= 0 && b.right <= innerWidth && b.top >= 0 && b.bottom <= innerHeight &&
        (a.bottom <= b.top || a.top >= b.bottom || a.right <= b.left || a.left >= b.right);
    }));
    await trigger.click();
    await menu.waitFor({state:"hidden"});
    assert.equal(await trigger.getAttribute("aria-expanded"),"false");
    assert.equal(await page.locator("dialog[open]").count(),0);
  }
  await page.setViewportSize({width:1024,height:650});
  await page.emulateMedia({colorScheme:"dark"});
  await page.goto("https://portal.test/?view=admin");
  const first = page.getByLabel("More actions for research-lab");
  const second = page.getByLabel("More actions for webhooks");
  await toggle(second);
  assert.ok(await second.evaluate(el => el.scrollWidth <= el.clientWidth && el.offsetHeight <= 32));
  assert.ok(await page.locator(".admin-inventory").evaluate(el => el.scrollWidth <= el.clientWidth));
  await first.click();
  await second.click();
  await menu.getByText("webhooks",{exact:true}).waitFor();
  assert.equal(await first.getAttribute("aria-expanded"),"false");
  await page.keyboard.press("Escape");
  await page.getByLabel("Select research-lab").check();
  if (process.env.INVENTORY_SCREENSHOTS) await page.screenshot({path:process.env.INVENTORY_SCREENSHOTS+"/inventory-dark.png",fullPage:true});
  await page.setViewportSize({width:390,height:650});
  await toggle(first);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.emulateMedia({colorScheme:"light"});
  await page.goto("https://portal.test/");
  await toggle(page.getByRole("button",{name:"Sandbox actions",exact:true}).first());
});

test("owner, admin row and bulk restarts review the exact affected IDs before submitting", async t => {
  const {rows} = sample();
  const writes = [], errors = [];
  let batches = [];
  const page = await portalPage(t,rows,(route,path) => {
    const req = route.request();
    if (path === "/api/admin/sandboxes") return route.fulfill({json:{
      sandboxes:rows, restarts:batches, page:{matching:3}, fleet:{total:3,link_ports:3},
      terminal_activity:{total:4,coverage:"complete"}, role:"admin",controls:{},user_id:"admin",resource_policy:policy,
    }});
    if (path.endsWith("/selection")) return route.fulfill({json:{
      sandboxes:req.postDataJSON().ids.map(id=>rows.find(r=>r.portal_id===id)),
      terminal_activity:{coverage:"complete"},
    }});
    if (path === "/api/restarts/review") return route.fulfill({json:{
      updates:req.postDataJSON().action==="update" ? req.postDataJSON().targets.map(()=>({
        summary:["Container image update"],replacement:true,changes:{workload_changes:["Container image update"],
          current:{integrations:{openShell:{image:"sandbox:1.0"}}},
          latest:{integrations:{openShell:{image:"sandbox:1.1"}}},
        },
      })) : [],
      proofs:req.postDataJSON().targets.map(()=> "proof"), active_terminals:req.postDataJSON().targets[0].id==="id-1"?0:2,
      deadline:Math.floor(Date.now()/1000)+3600,
    }});
    if (path === "/api/restarts") {
      const body = req.postDataJSON();
      writes.push([new URL(req.url()).search,body.targets.map(t=>t.id),body.action]);
      batches = [{id:body.request_id,actor:"admin",created:Date.now()/1000,state:"running",
        targets:body.targets.map(t=>({title:t.id,phase:"queued"}))}];
      return route.fulfill({json:batches[0],status:202});
    }
    if (path.endsWith("/cancel")) {
      batches[0].state="cancelled";
      batches[0].targets.forEach(t=>t.phase="skipped");
      return route.fulfill({json:batches[0]});
    }
    return route.fulfill({status:204});
  });
  page.on("pageerror", e => errors.push(e.message));
  const menu = page.locator("#admin-row-actions"), dialog = page.locator("#selection-dialog");
  const open = async (n,name="Restart") => {
    await page.locator(".sandbox-actions").nth(n).click();
    await menu.getByRole("button",{name,exact:true}).click();
    await dialog.locator("[data-apply]").waitFor();
  };
  await page.goto("https://portal.test/");
  await open(1,"Update & Restart");
  await dialog.getByText("The sandbox will stay suspended.").waitFor();
  await dialog.locator(".restart-diff summary").click();
  if (process.env.INVENTORY_SCREENSHOTS) await dialog.screenshot({path:process.env.INVENTORY_SCREENSHOTS+"/update-restart.png"});
  assert.match(await dialog.locator(".restart-diff").innerText(),/sandbox:1\.1/);
  await dialog.getByText("Cancel").click();
  await open(0);
  await dialog.getByText("Cancel").click();
  assert.equal(writes.length,0);
  await open(0);
  await dialog.locator("[data-apply]").click();
  await dialog.waitFor({state:"hidden"});
  await page.goto("https://portal.test/?view=admin");
  await page.locator("#select-page").check();
  await open(2,"Update & Restart");
  await dialog.getByText(/replaces the matching owner schedule/).waitFor();
  await dialog.locator("[data-owners]").check();
  await dialog.locator("[data-apply]").click();
  await dialog.waitFor({state:"hidden"});
  await open(2);
  assert.ok(await dialog.locator("[data-apply]").isDisabled());
  await dialog.locator("[data-owners]").check();
  await dialog.locator("[data-apply]").click();
  await dialog.waitFor({state:"hidden"});
  await page.locator("#bulk-trigger").click();
  await page.locator("#update-selected").click();
  await dialog.getByText("Update · stay suspended").waitFor();
  await dialog.getByText(/First sandbox · analytics/).waitFor();
  if (process.env.INVENTORY_SCREENSHOTS) await dialog.screenshot({path:process.env.INVENTORY_SCREENSHOTS+"/rollout-review.png"});
  await dialog.locator("[data-owners]").check();
  await dialog.getByRole("button",{name:"Update & Restart 2"}).click();
  await dialog.waitFor({state:"hidden"});
  await page.locator("#select-page").check();
  await page.locator("#bulk-trigger").click();
  await page.locator("#restart-selected").click();
  await dialog.getByText("Skip",{exact:true}).waitFor();
  await dialog.locator("[data-owners]").check();
  await dialog.getByRole("button",{name:"Restart 2"}).click();
  await dialog.waitFor({state:"hidden"});
  await page.reload();
  await page.getByText("Stop remaining").click();
  await page.locator("#restart-progress").getByText(/cancelled/).waitFor();
  assert.deepEqual(writes,[
    ["",["id-0"],"restart"],["?admin=true",["id-2"],"update"],["?admin=true",["id-2"],"restart"],
    ["?admin=true",["id-2","id-1"],"update"],["?admin=true",["id-0","id-2"],"restart"],
  ]);
  assert.deepEqual(errors,[]);
});
