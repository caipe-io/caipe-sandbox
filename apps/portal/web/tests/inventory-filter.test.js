import test from "node:test";
import assert from "node:assert/strict";
import { filterSandboxes, linkPortCount } from "../inventory-filter.js";

const rows = [
  {id:"one",title:"Frontend",owner:"alice@example.com",namespace:"ns-a",profile:{id:"engineering",title:"Engineering",revision:"sha256:first"}},
  {id:"two",title:"Agent work",owner:"bob@example.com",namespace:"ns-b",profile:{id:"claude",title:"Claude",revision:"sha256:second"}},
  {id:"three",title:"Imported workspace",owner:"alice@example.com",namespace:"ns-c",profile:null},
];

test("anyone-with-link counts ports and filters sandboxes alongside search", () => {
  const inventory = [
    {...rows[0], exposed_ports:[{mode:"link"}, {mode:"private"}, {mode:"link"}]},
    {...rows[1], exposed_ports:[{mode:"people"}]},
    rows[2],
  ];
  assert.equal(linkPortCount(inventory), 2);
  assert.deepEqual(filterSandboxes(inventory, "", true), [inventory[0]]);
  assert.deepEqual(filterSandboxes(inventory, "bob", true), []);
  assert.deepEqual(filterSandboxes(inventory), inventory);
  assert.deepEqual(filterSandboxes(inventory, "sha256:SECOND"), [inventory[1]]);
});
