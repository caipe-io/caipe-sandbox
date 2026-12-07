import assert from "node:assert/strict";
import test from "node:test";
import {build} from "esbuild";
import {chromium} from "playwright-core";

test("both recipient fields search the signed-in host and preserve manual email entry", async t => {
  const bundle = await build({stdin:{
    contents:'export {attachRecipientPicker} from "./web/recipient-picker.js"; export {searchCaipePeople} from "./web/integrations/caipe/people.js";',
    resolveDir:process.cwd(),
  }, bundle:true, write:false, format:"iife", globalName:"picker"});
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  const searches = [];
  await page.route("https://portal.example.test/**", route => {
    const url = new URL(route.request().url());
    if (url.pathname !== "/api/users/search") {
      return route.fulfill({contentType:"text/html", body:'<label>Collaborator<input type=email></label><label>Port recipients<input type=email multiple></label><label>Standalone<input type=email></label>'});
    }
    const query = url.searchParams.get("q");
    searches.push(query);
    if (query === "unlisted") return route.fulfill({status:503});
    return route.fulfill({json:{success:true, data:[
      {email:"alice@example.test",name:"Alice Example"}, {email:"bob@example.test",name:"Bob Example"},
    ]}});
  });
  await page.goto("https://portal.example.test/apps/sandbox/");
  await page.addScriptTag({content:bundle.outputFiles[0].text});
  await page.evaluate(() => {
    for (const [i,input] of [...document.querySelectorAll("input")].entries()) {
      window.picker.attachRecipientPicker(input, i < 2 ? window.picker.searchCaipePeople : null);
    }
  });
  const first = page.getByLabel("Collaborator");
  await first.fill("a");
  await first.fill("Ali");
  const alice = page.getByRole("option", {name:"Alice Example · alice@example.test"});
  await alice.click();
  assert.equal(await first.inputValue(), "alice@example.test");
  const ports = page.getByLabel("Port recipients");
  await ports.fill("alice@example.test, Bo");
  const bob = page.getByRole("option", {name:"Bob Example · bob@example.test"});
  await bob.waitFor({state:"visible"});
  assert.equal(await alice.count(),0);
  await ports.press("ArrowDown");
  await ports.press("Enter");
  assert.deepEqual((await ports.inputValue()).split(",").map(value=>value.trim()), ["alice@example.test","bob@example.test"]);
  assert.deepEqual(searches, ["Ali","Bo"]);
  const offline = page.waitForResponse(resp => resp.status() === 503);
  await first.fill("unlisted");
  await offline;
  await first.fill("external@example.test");
  assert.equal(await first.evaluate(el=>el.checkValidity()), true);
  assert.equal(await page.getByLabel("Standalone").getAttribute("aria-controls"), null);
});
