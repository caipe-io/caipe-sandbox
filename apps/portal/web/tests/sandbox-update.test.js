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

test("only reviewed replacements may interrupt a running VM", () => {
  const data = {can_edit_profile:true, requested_mode:"running", uid:"old",
    profile_changes:{latest:{}, requires_replacement:true, workspace_home:"/sandbox/home", blocked:"Sync cannot replace"}};
  const row = {state:"Running",uid:"old",portal_id:"logical"};
  assert.equal(updateBlocker(data, row), "");
  assert.match(updateBlocker({...data,can_edit_profile:false}, row), /owner/);
  assert.match(updateBlocker(data, {...row,uid:"other"}), /Refresh/);
  const profile = {...data,profile_changes:{latest:{}}};
  assert.equal(updateBlocker(profile,row), "");
  assert.match(updateBlocker(profile,{...row,state:"Provisioning"}), /stable/);
  assert.match(updateBlocker(profile,{...row,state:"Suspended"}), /stable/);
  assert.match(updateBlocker({...profile,configuration_drift:true},row), /configuration/);
  assert.equal(updateBlocker({...profile,requested_mode:"suspended"},{...row,state:"Suspended"}), "");
  assert.equal(updateBlocker({...data,profile_changes:{latest:{},blocked:"Unsupported"}},row), "Unsupported");
});

test("the profile rename and three helper renames count as four changed fields", () => {
  const helpers = ["editor", "shell", "agent"].map(id => ({id, title: "Open " + id}));
  const current = {title: "Original", helpers};
  const latest = {title: "Updated", helpers: helpers.map(({id}) => ({id, title: "Start " + id}))};
  assert.deepEqual(updateSummary({current, latest}), ["4 fields changed"]);
  assert.deepEqual(updateSummary({current, latest: structuredClone(current)}), ["Profile revision changed"]);
});

test("inserting an item does not count every subsequent list item as edited", () => {
  const current = {helpers: [{title: "A"}, {title: "B"}]};
  const latest = {helpers: [{title: "New"}, ...current.helpers]};
  assert.deepEqual(updateSummary({current, latest}), ["1 field changed"]);
});

test("local scheduling preserves both instants in a repeated hour and skips the spring gap", async () => {
  const {timeSlots, restartReminder} = await import("../sandbox-update.js");
  for (const date of ["2026-03-08T06:00:00Z","2026-11-01T04:00:00Z"]) {
    const start = Date.parse(date);
    const slots = [...timeSlots(start, 4).values()].flat();
    assert.equal(new Set(slots).size,16);
    assert.equal(slots.at(-1),start + 4*3600000);
    const current = {scheduled_for:new Date(slots[3]).toISOString(),restart:true,status:"scheduled"};
    assert.match(restartReminder(current,start), /60 minutes/);
    assert.equal(restartReminder({...current,restart:false},start),"");
    assert.equal(restartReminder({...current,status:"review_required"},start),"");
  }
});
