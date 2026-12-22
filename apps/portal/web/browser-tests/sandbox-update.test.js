import test from "node:test";
import assert from "node:assert/strict";
import { portalPage, allocation, policy } from "./portal-page.js";

test("the card and configuration review the same update before a single owner request", async t => {
  const sandbox = {id:"native",portal_id:"canary",uid:"vm-uid",title:"Research workspace",owner:"alice",
    namespace:"demo",state:"Running",allocation,can_manage:true,profile_update:true,helpers:[],integrations:[]};
  const image = digit => "registry.example.org/engineering@sha256:" + digit.repeat(64);
  const profile = digit => ({title:"Engineering",integrations:{openShell:{spec:{template:{image:image(digit)}}}},description:"Environment " + digit});
  const changes = {updated:true,latest_revision:"reviewed",current:profile("1"),latest:profile("2"),
    defaults_changed:true,requires_replacement:true,workload_changes:["Container image update"],image_update:{source:image("1"),target:image("2")},workspace_home:"/sandbox/home"};
  const data = {desired:{},revision:7,uid:"vm-uid",requested_mode:"running",profile:{title:"Previous name"},
    can_edit_profile:true,profile_changes:changes};
  const requests = [];
  const page = await portalPage(t, [sandbox], (route, path) => {
    if (path.endsWith("/configuration")) return route.fulfill({json:data});
    if (route.request().method() === "POST") {
      requests.push([path,route.request().postDataJSON()]);
      Object.assign(sandbox,{profile_update:false,state:"Updating",message:"Applying the new base image",
        operation:{kind:"configure",state:"pending",update_id:"abc"}});
      return route.fulfill({status:202,json:sandbox});
    }
    return route.fulfill({status:204});
  });
  const card = page.getByRole("article").filter({hasText:sandbox.title});
  const dialog = page.locator("#update-dialog");
  await page.goto("https://portal.test/");
  await card.getByRole("button",{name:"Update available",exact:true}).click();
  await dialog.getByText("Container image update").waitFor();
  assert.equal(await dialog.locator("details").getAttribute("open"),null);
  assert.match(await dialog.innerText(),/1 other field changed/);
  const summary = await dialog.innerText();
  assert.match(summary, /Your sandbox will restart to apply these changes/);
  assert.match(summary, /Save your work in .*sandbox\/home/);
  await dialog.getByRole("button",{name:"Cancel"}).click();
  assert.equal(requests.length,0);
  assert.equal(await page.locator("dialog[open]").count(),0);
  await card.locator("button[aria-label='Sandbox actions']").click();
  await page.locator("#admin-row-actions").getByRole("button",{name:"View/Edit configuration"}).click();
  await page.getByRole("button",{name:"Sandbox update available"}).click();
  assert.equal(await dialog.innerText(),summary);
  await dialog.getByText("View compact diff").click();
  await dialog.locator(".json-diff-added").first().waitFor();
  assert.match(await dialog.innerText(), /Latest Engineering profile/);
  if (process.env.UPDATE_SCREENSHOTS) {
    await dialog.screenshot({path:process.env.UPDATE_SCREENSHOTS + "/update-review-light.png"});
    await page.emulateMedia({colorScheme:"dark"});
    await dialog.getByText("View compact diff").click();
    await dialog.screenshot({path:process.env.UPDATE_SCREENSHOTS + "/update-review-dark.png"});
  }
  await page.setViewportSize({width:375,height:720});
  assert.ok(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth));
  await dialog.getByRole("button",{name:"Update now"}).click();
  await card.getByText("Applying the new base image").waitFor();
  assert.equal(await page.locator("dialog[open]").count(),0);
  assert.deepEqual(requests,[["/api/sandboxes/canary/update",{uid:"vm-uid",revision:7,
    requires_replacement:true,profile_revision:"reviewed",confirm:true}]]);
  assert.ok(await card.getByRole("button",{name:"Updating — Please wait"}).isDisabled());
  assert.equal(await card.getByText("Retry operation").count(),0);
});

test("a running sandbox can schedule or apply compatible settings without restart warnings", async t => {
  const sandbox = {id:"native",portal_id:"canary",uid:"vm-uid",title:"Research workspace",owner:"alice",
    namespace:"demo",state:"Running",allocation,can_manage:true,profile_update:true,helpers:[],integrations:[]};
  const data = {revision:7,uid:"vm-uid",requested_mode:"running",can_edit_profile:true,
    schedule_limits:{max_hours_in_advance:48,max_delay_hours:48},
    profile_changes:{updated:true,latest_revision:"reviewed",current:{title:"Old"},latest:{title:"New"}}};
  const writes = [];
  const page = await portalPage(t,[sandbox],(route,path) => {
    if (path.endsWith("/configuration")) return route.fulfill({json:data});
    if (route.request().method() !== "GET") writes.push([path,route.request().postDataJSON()]);
    return route.fulfill({json:{}});
  });
  const dialog = page.locator("#update-dialog");
  const button = name => dialog.getByRole("button",{name,exact:true});
  await page.goto("https://portal.test/");
  for (const action of ["Schedule","Update now"]) {
    await page.getByRole("button",{name:"Update available",exact:true}).click();
    await dialog.getByText(/Your sandbox will keep running/).waitFor();
    assert.doesNotMatch(await dialog.innerText(),/turn off|save your work|will restart/i);
    assert.ok(await button("Update now").isEnabled() && await button("Schedule").isEnabled());
    if (process.env.UPDATE_SCREENSHOTS && action === "Schedule")
      await dialog.screenshot({path:process.env.UPDATE_SCREENSHOTS + "/profile-running.png"});
    await button(action).click();
    if (action === "Schedule") {
      await dialog.getByLabel("I approve this scheduled update.").check();
      await button("Confirm schedule").click();
    }
    await dialog.waitFor({state:"hidden"});
  }
  assert.deepEqual(writes.map(([path])=>path),["/api/sandboxes/canary/scheduled-update","/api/sandboxes/canary/update"]);
  assert.ok(!("target_image" in writes[0][1]));
  assert.deepEqual(writes[1][1],{uid:"vm-uid",revision:7,profile_revision:"reviewed",requires_replacement:false,confirm:true});
});

test("card controls reflect update permissions and keep signed-out helpers neutral", async t => {
  const operation = {kind:"configure",state:"needs_attention",update_id:"abc"};
  const sandboxes = [
    {title:"Research",state:"Running",message:"micro VM ready",profile_update:true,
      namespace_shared:true,can_share:true,exposed_ports:[{port:8080,mode:"people"},{port:9000,mode:"private"}],
      helpers:[{id:"cli",title:"Sign in to CLI",icon:"terminal",status_available:true},{id:"git",title:"Git",icon:"git",status_available:true}]},
    {title:"Analytics",state:"Suspended",message:"Sandbox suspended"},
    {title:"Notebook",state:"Updating",message:"Applying the new base image",operation:{...operation,state:"pending"}},
    {title:"Experiment",state:"Update interrupted",operation:{...operation,retryable:true,error:"Startup timed out. Retry the update."}},
    {title:"Workspace",state:"Update interrupted",operation:{...operation,retryable:false,error:"Workspace verification failed. Contact your administrator."}},
    {title:"Shared project",state:"Running",message:"micro VM ready",can_manage:false},
    {title:"Lab",state:"Restarting",message:"Starting with the saved configuration",operation:{kind:"restart",state:"pending"}},
  ].map((row, i) => ({id:"demo-"+i,portal_id:"vm-"+i,uid:"uid-"+i,namespace:"research",owner:"alice",
    can_manage:true,can_shell:true,allocation,helpers:[],created_at:"2026-03-02T14:00:00Z",
    integrations:[{id:"openshell",title:"OpenShell",icon:"shield",state:"configured"}],
    mcp:{enabled:true},exposed_ports:[{port:8080,mode:"private"}],...row}));
  const page = await portalPage(t, sandboxes, (route, path) => path.endsWith("/tools")
    ? route.fulfill({json:{tools:{cli:"sign-in",git:"signed-in"}}}) : route.fulfill({status:204}));
  await page.setViewportSize({width:1150,height:1100});
  await page.goto("https://portal.test/");
  const cards = page.locator(".sandbox-card");
  const signedOut = cards.first().locator('[data-status="sign-in"]');
  await signedOut.waitFor();
  const capacities = cards.first().locator(".capacity");
  assert.deepEqual(await capacities.locator("strong").allTextContents(),["1 core","2 GiB","5 GiB"]);
  assert.equal(await capacities.first().getAttribute("title"),"0.5 cores reserved; 1 core limit");
  assert.equal(await cards.first().locator(".preview-port-badge .icon").count(),1);
  const control = i => cards.nth(i).locator(".power-button");
  const labels = [
    ["Suspend", "Running", "suspend"],
    ["Resume", "Suspended", "resume"],
    ["Updating", "Please wait"],
    ["Retry update", "Needs attention", "retry"],
    ["Paused", "Contact admin"],
    ["Running", "Owner only"],
    ["Restarting", "Please wait"],
  ];
  for (const [index, [primary, secondary, action]] of labels.entries()) {
    const button = control(index);
    assert.equal(await button.isEnabled(),!!action);
    if (action) assert.equal(await button.getAttribute("data-action"),action);
    assert.equal(await button.locator("strong").innerText(),primary);
    assert.equal(await button.locator("small").innerText(),secondary);
    assert.equal(await button.getAttribute("aria-label"),primary + " — " + secondary);
  }
  await page.waitForFunction(() => [...document.querySelectorAll(".machine-symbol use")].every(el => el.getBBox().width > 0));
  const animation = () => cards.nth(2).locator(".cube-core").evaluate(el => getComputedStyle(el).animationName);
  assert.notEqual(await animation(),"none");
  for (const colorScheme of ["dark","light"]) {
    await page.emulateMedia({colorScheme,reducedMotion:"reduce"});
    assert.ok(await signedOut.evaluate(el => getComputedStyle(el).backgroundColor === getComputedStyle(el.closest("article")).backgroundColor));
    assert.equal(await animation(),"none");
    assert.ok(await cards.locator(".power-button").evaluateAll(buttons => buttons.every(button => button.offsetHeight === 44)));
    assert.ok(await cards.first().locator('[data-status="signed-in"]').evaluate(el => getComputedStyle(el).backgroundColor !== getComputedStyle(el.closest("article")).backgroundColor));
    const tones = await cards.evaluateAll(rows => rows.map(row => {
      const power = row.querySelector(".power-button");
      return [
        getComputedStyle(row.querySelector(".machine-symbol")).color,
        getComputedStyle(row.querySelector(".sandbox-status")).color,
        getComputedStyle(power)[power.disabled ? "color" : "backgroundColor"],
      ];
    }));
    assert.ok(tones.every(colors => new Set(colors).size === 1));
    assert.equal(new Set(tones.map(([color]) => color)).size,5);
    if (process.env.CARD_SCREENSHOTS) {
      await page.locator("#sandboxes").screenshot({path:process.env.CARD_SCREENSHOTS + "/sandbox-cards-" + colorScheme + ".png"});
      await cards.first().screenshot({path:process.env.CARD_SCREENSHOTS + "/sandbox-card-" + colorScheme + ".png"});
    }
  }
  const color = () => control(0).evaluate(el => getComputedStyle(el).backgroundColor);
  const idle = await color();
  await control(0).hover();
  const hover = await color();
  await page.mouse.down();
  assert.equal(new Set([idle,hover,await color()]).size,3);
  await page.mouse.move(0,0);
  await page.mouse.up();
  await page.setViewportSize({width:320,height:800});
  assert.ok(await capacities.evaluateAll(cols => cols.every(el => el.offsetTop === cols[0].offsetTop && Math.abs(el.offsetWidth - cols[0].offsetWidth) <= 1)));
  await cards.nth(3).locator(".runtime-error summary").click();
  await cards.nth(3).getByRole("button",{name:"Copy error"}).waitFor();
  assert.ok(await cards.evaluateAll(rows => rows.every(el => el.scrollWidth <= el.clientWidth)));
});

test("cube layers are visible immediately after an inventory refresh without an image fetch", async t => {
  const sandbox = {id:"demo",title:"Research",state:"Suspended",helpers:[],integrations:[],can_manage:true};
  const page = await portalPage(t, [sandbox], route => route.fulfill({status:204}));
  const requests = [];
  page.on("request", request => {
    if (request.url().includes("sandbox-glass.svg")) requests.push(request.url());
  });
  const cube = page.locator(".machine-symbol use");
  const checkCube = async () => {
    assert.deepEqual(await cube.evaluateAll(layers => layers.map(layer => layer.getBBox().width > 0)),[true,true]);
    assert.deepEqual(requests,[]);
  };
  await page.goto("https://portal.test/");
  await page.getByRole("button",{name:"Resume — Suspended"}).waitFor();
  await checkCube();
  sandbox.state = "Running";
  await page.getByRole("button",{name:"Refresh",exact:true}).click();
  await page.getByRole("button",{name:"Suspend — Running"}).waitFor();
  await checkCube();
});

test("schedule, reschedule and cancel use the same review and the latest version", async t => {
  const sandbox = {id:"native",portal_id:"canary",uid:"vm-uid",title:"Research workspace",owner:"alice",
    admin_control:{notice:{title:"Maintenance",body:"Plan ahead."}},can_shell:true,mcp:{enabled:true},namespace:"demo",state:"Running",
    allocation,can_manage:true,profile_update:true,helpers:[],integrations:[]};
  const data = {desired:{},revision:7,uid:"vm-uid",requested_mode:"running",profile:{title:"Research"},
    schedule_limits:{max_hours_in_advance:48,max_delay_hours:48},can_edit_profile:true,
    profile_changes:{updated:true,latest_revision:"target",current:{},latest:{},
      requires_replacement:true,workload_changes:["Startup command changed"],workspace_home:"/sandbox/home"}};
  const requests = [];
  const page = await portalPage(t,[sandbox],(route, path) => {
    if (path.endsWith("/configuration")) return route.fulfill({json:data});
    if (path === "/api/sandboxes/canary/scheduled-update") {
      const body = route.request().postDataJSON();
      requests.push(body);
      const schedule = route.request().method() === "DELETE" ? null : {
        status:"scheduled", restart:true, schedule_version:"v"+requests.length, scheduled_for:body.scheduled_for,
        latest_start:new Date(Date.parse(body.scheduled_for)+48*3600000).toISOString(),
      };
      data.revision++;
      data.scheduled_update = sandbox.scheduled_update = schedule;
      return route.fulfill({json:schedule || {status:"cancelled"}});
    }
    return route.fulfill({status:204});
  });
  const dialog = page.locator("#update-dialog");
  const button = name => dialog.getByRole("button",{name,exact:true});
  async function checkConsentLayout() {
    const checkbox = await dialog.getByRole("checkbox").boundingBox();
    const text = await dialog.locator("[data-update-confirmation]").boundingBox();
    assert.ok(checkbox.x + checkbox.width < text.x && Math.abs(checkbox.y - text.y) < 5);
  }
  await page.clock.setFixedTime(new Date("2026-12-18T16:00:00Z"));
  await page.goto("https://portal.test/");
  await page.getByRole("button",{name:"Update available",exact:true}).click();
  await button("Schedule").click();
  await button("Back").click();
  assert.equal(requests.length,0);
  await button("Schedule").click();
  assert.ok(await button("Confirm schedule").isDisabled());
  await dialog.getByRole("checkbox").check();
  await dialog.getByLabel("Local time").selectOption({index:1});
  assert.ok(await button("Confirm schedule").isDisabled());
  await checkConsentLayout();
  if (process.env.UPDATE_SCREENSHOTS) await dialog.screenshot({path:process.env.UPDATE_SCREENSHOTS + "/schedule.png"});
  await dialog.getByRole("checkbox").check();
  await button("Confirm schedule").click();
  const badge = page.getByRole("button",{name:"Update Scheduled",exact:true});
  const timeRow = page.getByRole("button",{name:/^Scheduled restart for/});
  await timeRow.waitFor();
  await badge.waitFor();
  assert.equal(requests[0].requires_replacement,true);
  assert.equal(requests[0].revision,7);
  assert.match(requests[0].scheduled_for,/Z$/);
  await page.getByText(/Your VM will restart in/).waitFor();
  await page.getByText("Maintenance",{exact:true}).waitFor();
  const card = page.locator(".sandbox-card");
  for (const colorScheme of ["light", "dark"]) {
    await page.emulateMedia({colorScheme});
    const banners = await card.locator(".card-banner").evaluateAll(nodes => nodes.map(node => ({
      action:node.dataset.action, rgb:getComputedStyle(node).color.match(/\d+/g).map(Number),
      stripe:getComputedStyle(node).borderLeftWidth,
      left:node.querySelector(".card-banner-icon").getBoundingClientRect().left,
    })));
    assert.deepEqual(banners.map(b => b.action), ["profile-update","notice"]);
    const [restart, admin] = banners;
    assert.ok(banners.every(b => b.stripe === "0px"));
    assert.equal(restart.left, admin.left);
    assert.ok(restart.rgb[0] > restart.rgb[2] && admin.rgb[2] > admin.rgb[0]);
    assert.equal(await card.getByText("Plan ahead.").count(),0);
    if (process.env.UPDATE_SCREENSHOTS) await card.screenshot({animations:"disabled",path:process.env.UPDATE_SCREENSHOTS + "/notices-" + colorScheme + ".png"});
  }
  await card.getByRole("button",{name:/^Message from admin/}).click();
  await page.getByRole("dialog",{name:"Maintenance"}).getByText("Plan ahead.").waitFor();
  await page.getByRole("button",{name:"Close message"}).click();
  await badge.click();
  await button("Reschedule").click();
  await page.setViewportSize({width:375,height:720});
  await page.emulateMedia({colorScheme:"dark"});
  assert.ok(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth));
  await dialog.getByRole("checkbox").scrollIntoViewIfNeeded();
  await checkConsentLayout();
  if (process.env.UPDATE_SCREENSHOTS) await dialog.screenshot({path:process.env.UPDATE_SCREENSHOTS + "/schedule-mobile.png"});
  await dialog.getByRole("checkbox").check();
  await button("Confirm schedule").click();
  await dialog.waitFor({state:"hidden"});
  await timeRow.click();
  assert.equal(requests[1].schedule_version,"v1");
  await button("Cancel schedule").click();
  await page.getByRole("button",{name:"Update available",exact:true}).waitFor();
  assert.equal(await badge.count(),0);
  assert.equal(await timeRow.count(),0);
  assert.deepEqual(requests[2],{schedule_version:"v2"});
  assert.equal(await page.getByText(/Your VM will restart in/).count(),0);
});

test("status stays compact and reveals long or multiple messages across refreshes", async t => {
  const long = "Waiting for the sandbox runtime to finish verifying the persistent workspace and loading the new image.";
  const sandboxes = ["Ready", long, "Workspace connected\nChecking services\nWaiting for readiness"].map((message,i) => ({
    id:"vm-"+i,title:"Workspace "+i,state:"Running",message,helpers:[],integrations:[],allocation,can_manage:true,
  }));
  const page = await portalPage(t,sandboxes,route => route.fulfill({status:204}));
  await page.setViewportSize({width:375,height:820});
  await page.goto("https://portal.test/");
  const boxes = page.locator(".machine-status-row .sandbox-status");
  const more = boxes.nth(1).getByRole("button",{name:"more",exact:true});
  const multiple = boxes.nth(2).getByRole("button",{name:"+2 more"});
  await more.waitFor();
  await multiple.waitFor();
  assert.equal(await boxes.first().getByRole("button").count(),0);
  assert.ok(await boxes.evaluateAll(rows => rows.every(el => el.clientHeight <= 36)));
  assert.ok(await boxes.nth(2).getByText("Checking services").isHidden());
  if (process.env.UPDATE_SCREENSHOTS) await page.locator(".sandbox-card").nth(1).screenshot({
    animations:"disabled",path:process.env.UPDATE_SCREENSHOTS + "/status-long.png",
  });
  const capture = async state => {
    if (process.env.UPDATE_SCREENSHOTS) await page.locator(".sandbox-card").nth(2).screenshot({
      animations:"disabled",path:process.env.UPDATE_SCREENSHOTS + "/status-" + state + ".png",
    });
  };
  await capture("closed");
  await more.click();
  const text = boxes.nth(1).getByText(long);
  assert.ok(await text.evaluate(el => el.clientHeight > 30 && el.scrollWidth <= el.clientWidth));
  await multiple.click();
  await capture("open");
  await page.setViewportSize({width:1150,height:850});
  sandboxes[2].message += "\nReady for connections";
  await page.getByRole("button",{name:"Refresh",exact:true}).click();
  await boxes.nth(2).getByText("Ready for connections").waitFor();
  await boxes.nth(2).getByRole("button",{name:"Less"}).click();
  await boxes.nth(2).getByRole("button",{name:"+3 more"}).waitFor();
  assert.ok(await boxes.nth(1).getByRole("button",{name:"Less"}).isVisible());
  await boxes.nth(1).getByRole("button",{name:"Less"}).click();
  await more.waitFor();
});

test("network changes apply live and combined settings use one reviewed restart", async t => {
  const sandbox = {id:"native",portal_id:"canary",uid:"vm-uid",title:"Research workspace",owner:"alice",
    namespace:"demo",state:"Running",allocation,can_manage:true,profile_update:true,helpers:[],integrations:[]};
  const profile = endpoints => ({integrations:{openShell:{spec:{policy:{network_policies:{example:{endpoints}}}}}}});
  const changes = {updated:true,requires_replacement:false,workload_changes:["Network access rules changed"],current:profile([]),
    latest:profile([{host:"example.org",ports:[80,443]}])};
  const data = {revision:7,uid:"vm-uid",requested_mode:"running",can_edit_profile:true,
    schedule_limits:{max_hours_in_advance:48,max_delay_hours:48},profile_changes:changes};
  const page = await portalPage(t,[sandbox],(route,path) => path.endsWith("/configuration")
    ? route.fulfill({json:data}) : route.fulfill({json:{}}));
  await page.goto("https://portal.test/");
  const dialog = page.locator("#update-dialog");
  const open = () => page.getByRole("button",{name:"Update available",exact:true}).click();
  await open();
  await dialog.getByText("Network access rules changed").waitFor();
  assert.match(await dialog.innerText(), /No restart is required/);
  assert.doesNotMatch(await dialog.innerText(), /other field|native workload/);
  assert.ok(await dialog.getByRole("button",{name:"Update now"}).isEnabled());
  if (process.env.UPDATE_SCREENSHOTS)
    await dialog.screenshot({path:process.env.UPDATE_SCREENSHOTS + "/network-update.png"});
  await dialog.getByRole("button",{name:"Cancel"}).click();
  changes.requires_replacement = true;
  changes.workspace_home = "/sandbox/home";
  changes.workload_changes.unshift("Startup command changed");
  changes.latest.integrations.openShell.spec.command = ["new-command"];
  await open();
  await dialog.getByText("Startup command changed").waitFor();
  assert.match(await dialog.innerText(), /will restart to apply these changes/);
  assert.doesNotMatch(await dialog.innerText(), /image update/i);
  assert.ok(await dialog.getByRole("button",{name:"Update now"}).isEnabled());
  if (process.env.UPDATE_SCREENSHOTS)
    await dialog.screenshot({path:process.env.UPDATE_SCREENSHOTS + "/startup-change.png"});
  await dialog.getByRole("button",{name:"Cancel"}).click();
  changes.workload_changes.unshift("Container image update");
  changes.latest.integrations.openShell.spec.template = {image:"example.org/agent@sha256:" + "2".repeat(64)};
  await open();
  await dialog.getByText("Container image update").waitFor();
  assert.equal(await dialog.locator("li").count(),3);
  assert.equal(await dialog.getByRole("button",{name:"Update now"}).count(),1);
  if (process.env.UPDATE_SCREENSHOTS)
    await dialog.screenshot({path:process.env.UPDATE_SCREENSHOTS + "/combined-update.png"});
});
