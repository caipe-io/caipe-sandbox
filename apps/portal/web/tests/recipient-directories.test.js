import assert from "node:assert/strict";
import test from "node:test";
import {recipientDirectory} from "../integrations/recipient-directories.js";
import {searchCaipePeople} from "../integrations/caipe/people.js";

test("operator-selected directory adapters share the same search contract", async () => {
  assert.equal(recipientDirectory("caipe"), searchCaipePeople);
  assert.equal(recipientDirectory("none"), null);
  assert.equal(recipientDirectory("not-installed"), null);
  const signal = new AbortController().signal;
  const directory = new Map([["staff", async (query, abort) => {
    assert.equal(query, "Rivera");
    assert.equal(abort, signal);
    return [{email:"jordan@example.test", name:"Jordan Rivera"}];
  }]]);
  const search = recipientDirectory("staff", directory);
  assert.equal((await search("Rivera", signal))[0].email, "jordan@example.test");
});
