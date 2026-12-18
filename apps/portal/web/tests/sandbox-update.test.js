import test from "node:test";
import assert from "node:assert/strict";
import { updateBlocker, updateSummary } from "../sandbox-update.js";

test("the summary separates defaults and admin changes even without an effective diff", () => {
  const changes = {current:{},latest:{},defaults_changed:true,policy_changed:true};
  assert.deepEqual(updateSummary(changes), [
    "Default resources updated · Your current allocation stays the same",
    "Admin limits or editable fields changed",
  ]);
  assert.deepEqual(updateSummary({...changes, image_update:{}, latest:{a:1,b:2,c:3}}).slice(-1), ["3 other fields changed"]);
});

test("only eligible image updates may interrupt a running VM", () => {
  const data = {can_edit_profile:true, requested_mode:"running", uid:"old",
    profile_changes:{latest:{}, image_update:{}, workspace_home:"/sandbox/home", blocked:"Sync cannot replace"}};
  const row = {state:"Running",uid:"old",portal_id:"logical"};
  assert.equal(updateBlocker(data, row), "");
  assert.match(updateBlocker({...data,can_edit_profile:false}, row), /owner/);
  assert.match(updateBlocker(data, {...row,uid:"other"}), /Refresh/);
  assert.match(updateBlocker({...data,profile_changes:{latest:{}}},row), /turn off/);
  assert.equal(updateBlocker({...data,profile_changes:{latest:{},blocked:"Unsupported"}},row), "Unsupported");
});
