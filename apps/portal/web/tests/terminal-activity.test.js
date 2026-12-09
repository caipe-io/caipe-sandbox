import assert from "node:assert/strict";
import test from "node:test";

import {terminalCount, terminalSummary} from "../terminal-activity.js";

test("only complete terminal coverage displays a definitive zero", () => {
  assert.equal(terminalCount(0, "complete"), "0 active terminals");
  assert.equal(terminalCount(0, "partial"), "Terminal count unknown");
  assert.equal(terminalCount(2, "partial"), "At least 2 active terminals");
  assert.equal(terminalCount(null, "unavailable"), "Terminal count unavailable");
  assert.match(terminalSummary({coverage:"partial", total:1, observed_at:1234}), /At least 1 active terminal .*Observed .*Some replicas/);
});
