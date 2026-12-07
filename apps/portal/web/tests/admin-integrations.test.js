import test from "node:test";
import assert from "node:assert/strict";
import {adminIntegrations, integrationSummary} from "../admin-integrations.js";

const data = {
  providers:[{key:"openShell", title:"OpenShell", badge_id:"openshell"}, {key:"direct", title:"Direct"}],
  profiles:[{provider:"direct", title:"Current default"}],
  mcp:{enabled:false},
  sandboxes:[{
    id:"vm-id", title:'<Build>', provider:"openShell", state:"Running", profile:{id:"retired"},
    integrations:[{id:"openshell", title:"OpenShell", state:"error"}, {id:"kata", title:"Kata", layer:"Isolation", state:"configured"}],
    control_panels:[{id:"openshell", title:"Policy"}, {id:"kubernetes", title:"Kubernetes"}],
    mcp:{enabled:true},
  }],
};

test("uses the retained provider and counts badge, panel and opt-in evidence once per sandbox", () => {
  const rows = integrationSummary(data);
  assert.deepEqual(rows.map(row => [row.title,row.configuration,row.count,[...row.states]]), [
    ["OpenShell","No offered profiles",1,[["Needs attention",1]]],
    ["Direct","Current default",0,[]],
    ["MCP","Disabled on this deployment",1,[["Sandbox opted in",1]]],
    ["Kata","Isolation",1,[["Configured",1]]],
    ["Kubernetes","Sandbox control",1,[["Panel available",1]]],
  ]);
  assert.deepEqual(rows[0].issues, [{id:"vm-id", title:"<Build>", state:"Needs attention"}]);
  const html = adminIntegrations(data, "now");
  assert.match(html, /data-find-sandbox="vm-id">&lt;Build&gt;/);
  assert.match(html, /No observations/);
});

test("distinguishes a VM lifecycle state from missing provider admission evidence", () => {
  const vm = {id:"vm", title:"Build", state:"Running"};
  const [gateway, direct] = integrationSummary({...data, sandboxes:[
    {...vm, provider:"openShell"}, {...vm, provider:"direct"},
  ]});
  assert.deepEqual([...gateway.states], [["Status unavailable",1]]);
  assert.deepEqual([...direct.states], [["VM running",1]]);
});

test("an offered create panel appears even when the fleet is empty", () => {
  const profiles = [{provider:"openShell", title:"Development", integrations:[
    {id:"openshell", title:"OpenShell policy"}, {id:"sample", title:"Sample"},
  ]}];
  const rows = integrationSummary({...data, profiles, sandboxes:[]});
  assert.equal(rows.filter(row => row.title.startsWith("OpenShell")).length, 1);
  const offered = rows.find(row => row.title === "Sample");
  assert.equal(offered.configuration, "Development");
  assert.equal(offered.count, 0);
});
