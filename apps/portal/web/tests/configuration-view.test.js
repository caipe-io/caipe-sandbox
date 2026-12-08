import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { sandboxConfiguration, profileDetails } from "../configuration-view.js";
import { jsonDiffBlock } from "../json-view.js";

const spec = {podTemplate:{spec:{containers:[{name:"host", image:"tools:v1"}]}}};
const profile = {id:"engineering",title:"Engineering",revision:"sha256:abc",description:"Tools for engineers",definition:{agentSandbox:{spec}}};
const data = {profile:{title:profile.title,agentSandbox:{spec}},profile_spec:spec,creation:{revision:profile.revision},desired:{apiVersion:"agents.x-k8s.io/v1beta1",kind:"Sandbox",metadata:{name:"workspace"},spec}};

test("creation form explains profiles inline", () => {
  const html = readFileSync(new URL("../../portal/static/index.html", import.meta.url), "utf8");
  assert.match(html,/Profiles are recommended and enforced configuration set by your admin/);
  assert.doesNotMatch(html,/profile-info-tooltip/);
});

test("custom creation fields are collapsed after the integration panels", () => {
  const html = readFileSync(new URL("../../portal/static/index.html", import.meta.url), "utf8");
  const form = html.match(/<form id="create-form"[\s\S]*?<\/form>/)[0];
  const options = form.match(/<details[^>]+id="create-options"[^>]*>\s*<summary>Other options<\/summary>/)[0];
  assert.doesNotMatch(options, /\bopen\b/);
  assert.ok(form.indexOf('id="create-integrations"') < form.indexOf(options));
  assert.ok(form.indexOf(options) < form.indexOf('type="submit"'));
});

test("platform messages have a visible label, preview and dialog action", () => {
  const html = readFileSync(new URL("../../portal/static/index.html", import.meta.url), "utf8");
  assert.match(html, /id="global-announcement"[^>]*type="button"[^>]*aria-haspopup="dialog"/);
  assert.match(html, /class="board-label">Message from admin<\/span>/);
  assert.match(html, /id="announcement-preview" class="board-preview"/);
  assert.match(html, /class="board-expand">Read message /);
});

test("configuration shows identity, a collapsible tree and an optional latest-profile comparison", () => {
  const html=sandboxConfiguration({...data,profile_changes:{latest:{},updated:true,overrides:{}}},{title:"Dev <host>",state:"Running"});
  assert.match(html,/Dev &lt;host&gt;/);
  assert.match(html,/More details/);
  assert.match(html,/data-compact checked/);
  assert.match(html,/data-compare-profile/);
  assert.match(html,/data-adopt-profile disabled/);
  assert.match(html,/Please turn off microVM to sync/);
  assert.match(html,/Current sandbox configuration/);
  assert.doesNotMatch(html,/Other options|data-edit-panels|configuration-profile-tooltip/);
});

test("reading configuration keeps editor fields in the section picker", () => {
  const panel = sandboxConfiguration({...data, profile_changes:{
    fields: {"/terminal/command": {schema: {title: "Terminal command"}, inherited: ["bash"]}},
    overrides: {"/terminal/command": ["sh"]},
  }}, {state: "Suspended"});
  assert.match(panel, /1 override/);
  assert.doesNotMatch(panel, /Terminal command|Other options/i);
  const template = readFileSync(new URL("../../portal/static/index.html", import.meta.url), "utf8");
  assert.match(template, /class="select-field" id="configuration-picker"[^>]*><select aria-label="Edit configuration"/);
});

test("sandboxes without profiles retain their native configuration",()=>{
  const html=sandboxConfiguration({...data,profile:null,creation:null});
  assert.match(html,/apiVersion/);
  assert.match(html,/data-compare-profile disabled/);
  assert.doesNotMatch(html,/data-adopt-profile/);
});

test("profile adoption is distinct from native drift repair",()=>{
  const html=sandboxConfiguration({...data,profile_changes:{updated:true,latest:{},overrides:{}},configuration_drift:true,can_sync:true,can_edit_profile:true},{state:"Suspended"});
  assert.match(html,/data-adopt-profile >/);
  assert.match(html,/data-confirm-adopt hidden/);
  assert.match(html,/data-sync-configuration/);
});

test("metadata drift is visible even when the native spec is unchanged", () => {
  const markup = sandboxConfiguration({...data,configuration_drift:true,desired:{...data.desired,metadata:{labels:{profile:"engineering"}}},native_configuration:{spec,metadata:{labels:{profile:"changed"}}}});
  assert.match(markup, /<details class="sandbox-failure" open>/);
  assert.match(markup, /json-diff-removed/);
  assert.match(markup, /json-diff-added/);
  assert.match(markup, /changed/);
  assert.match(markup, /− Actual configuration/);
  assert.match(markup, /\+ Saved configuration/);
});

test("JSON comparison ignores key ordering and identifies changed values", () => {
  assert.match(jsonDiffBlock({a:1,b:2}, {b:2,a:1}), /No differences/);
  const markup = jsonDiffBlock({image:"tools:v1"}, {image:"tools:v2", runtimeClassName:"kata"});
  assert.match(markup, /json-diff-removed/);
  assert.match(markup, /json-diff-added/);
  assert.match(markup, /tools:v1/);
  assert.match(markup, /tools:v2/);
  assert.match(markup, /runtimeClassName/);
});

test("comparison escapes values and preserves array order", () => {
  const markup = jsonDiffBlock({command:["a","b"]}, {command:["b","a"], note:"</code><script>bad</script>"});
  assert.match(markup, /json-diff-added/);
  assert.match(markup, /&lt;script&gt;/);
  assert.doesNotMatch(markup, /<script>/);
});

test("selected profile details include only its description, metadata and JSON", () => {
  const markup = profileDetails(profile);
  assert.match(markup, /Tools for engineers/);
  assert.match(markup, /Profile ID/);
  assert.match(markup, /sha256:abc/);
  assert.match(markup, /agentSandbox/);
  assert.doesNotMatch(markup, /<details>|<summary>|Legacy/);
});

test("profile details explicitly identify resource controls and lifecycle restrictions", () => {
  const markup = profileDetails({...profile, definition:{...profile.definition, ui:{resources:{default:{storage:"1Gi"}}}}});
  assert.match(markup, /Editable resources/);
  assert.match(markup, /admin.resources/);
  assert.match(markup, /Disk: at creation only/);
  assert.match(markup, /API validates profile bounds/);
});

test("resource inputs use per-profile request and limit bounds", async () => {
  const {resourceInputs} = await import("../resource-controls.js");
  const size = {cpu_request_millicores:500,cpu_limit_millicores:2000,memory_request_mib:1024,memory_limit_mib:4096,workspace_gib:1};
  const bounds = Object.fromEntries(Object.keys(size).map(field=>[field,{min:100,max:5000}]));
  bounds.cpu_limit_millicores={min:500,max:2000}; bounds.workspace_gib={min:1,max:50};
  const inputs=resourceInputs(size,bounds,{});
  assert.deepEqual(inputs.find(input=>input.id==="cpu-limit"),{id:"cpu-limit",value:2,min:0.5,max:2});
  assert.deepEqual(inputs.find(input=>input.id==="workspace"),{id:"workspace",value:1,min:1,max:50});
});

test("resource inputs retain platform bounds for profiles without resource controls", async () => {
  const {resourceInputs} = await import("../resource-controls.js");
  const size = {cpu_request_millicores:500,cpu_limit_millicores:2000,memory_request_mib:1024,memory_limit_mib:4096,workspace_gib:20};
  const inputs=resourceInputs(size,undefined,{cpu_millicores:{min:100,max:4000},memory_mib:{min:256,max:8192},workspace_gib:{min:1,max:200}});
  assert.equal(inputs.find(input=>input.id==="workspace").min,1);
  assert.equal(inputs.find(input=>input.id==="cpu-limit").max,4);
});
