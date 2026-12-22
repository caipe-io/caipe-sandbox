import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { build } from "esbuild";
import { chromium } from "playwright-core";

test("OpenShell keeps the editable TLS draft after rejection and submits the correction", async (t) => {
  const bundle = await build({
    stdin: {
      contents:
        'import "./web/style.css"; export {icon} from "./web/icons.js"; export {openSecurityPanel} from "./web/integrations/index.js";',
      resolveDir: process.cwd(),
    },
    bundle: true,
    format: "iife",
    globalName: "portal",
    outdir: "out",
    write: false,
  });
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({
    viewport: { width: 1080, height: 1100 },
  });
  page.setDefaultTimeout(5000);
  const html = readFileSync("portal/static/index.html", "utf8");
  await page.setContent(
    html.match(/<dialog id="integration-dialog"[\s\S]*?<\/dialog>/)[0],
  );
  await page.addStyleTag({
    content: bundle.outputFiles.find((f) => f.path.endsWith(".css")).text,
  });
  await page.addScriptTag({
    content: bundle.outputFiles.find((f) => f.path.endsWith(".js")).text,
  });
  await page.evaluate(async () => {
    document.querySelector("[data-integration-close]").innerHTML =
      portal.icon("close");
    const row = {
      title: "Development",
      control_panels: [
        {
          id: "openshell",
          title: "OpenShell",
          category: "security",
          icon: "openshell",
        },
      ],
    };
    let policy = {
      version: 1,
      network_policies: {
        rpc: {
          name: "API clients",
          binaries: [{ path: "/usr/bin/client" }],
          endpoints: [{ host: "*.example.org", port: 443, protocol: "tcp" }],
        },
      },
    };
    window.submissions = [];
    await portal.openSecurityPanel(
      document.querySelector("dialog"),
      () => ({
        read: async () => ({
          can_edit: true,
          editable: true,
          revision: 1 + submissions.length,
          native_revision: "policy:1",
          base_policy: policy,
          saved_policy: policy,
          effective_policy: policy,
          state: "applied",
          policy_version: 1,
          active_version: 1,
        }),
        apply: async (update) => {
          submissions.push(update);
          if (submissions.length === 1)
            throw new Error(
              "OpenShell found conflicting TLS settings on overlapping destinations. Check wildcards and attached provider rules for the same port.\n\nOpenShell UpdateConfig: FAILED_PRECONDITION",
            );
          policy = update.configuration.policy;
        },
      }),
      row,
    );
  });
  const action = (name) =>
    page.locator(`[data-policy-action="${name}"]`).click();
  await page.locator(".network-rule summary").click();
  const host = page.locator('[data-network-field="host"]');
  const tls = page.getByRole("switch", { name: "TLS passthrough" });
  assert.ok(await tls.isEnabled());
  await host.fill("**.example.org");
  assert.ok(await tls.isEnabled());
  await tls.check();
  assert.match(
    await page.locator(".network-tls-warning").innerText(),
    /inject credentials for any matching host/,
  );
  await action("review");
  assert.match(
    await page.locator(".network-review").innerText(),
    /\*\*\.example\.org:443.*TLS passthrough/,
  );
  await action("apply");
  assert.match(
    await page.getByRole("alert").innerText(),
    /overlapping destinations/,
  );
  assert.equal(await host.inputValue(), "**.example.org");
  assert.ok(await tls.isChecked());
  assert.equal(
    await tls.evaluate(
      (el) => getComputedStyle(el.parentElement).flexDirection,
    ),
    "row",
  );
  assert.equal(await page.locator('[data-policy-action="retry"]').count(), 0);
  const protocol = page.locator('[data-network-field="protocol"]');
  assert.ok(
    Math.abs((await tls.boundingBox()).y - (await protocol.boundingBox()).y) <
      10,
  );
  await page.setViewportSize({ width: 390, height: 900 });
  assert.ok(
    await page
      .locator(".network-connection")
      .evaluate((el) => el.scrollWidth <= el.clientWidth),
  );
  assert.ok(
    Math.abs((await tls.boundingBox()).y - (await protocol.boundingBox()).y) <
      10,
  );
  await host.fill("*.example.net");
  assert.equal(await page.getByRole("alert").count(), 0);
  await action("review");
  await action("apply");
  const submissions = await page.evaluate(() => window.submissions);
  assert.equal(submissions.length, 2);
  assert.equal(submissions[1].revision, 2);
  assert.deepEqual(
    submissions[1].configuration.policy.network_policies.rpc.endpoints[0],
    {
      host: "*.example.net",
      port: 443,
      protocol: "tcp",
      tls: "NETWORK_TLS_MODE_SKIP",
    },
  );
  await tls.uncheck();
  await action("json");
  const editor = page.locator(".policy-editor");
  const raw = await editor.inputValue();
  assert.doesNotMatch(raw, /NETWORK_TLS_MODE_SKIP/);
  const draft = raw.replace("*.example.net", "new.example.org");
  await editor.fill(draft);
  await page.evaluate(() => {
    window.submissions.length = 0;
  });
  await action("review");
  await action("apply");
  assert.match(await page.getByRole("alert").innerText(), /Draft retained/);
  assert.equal(await editor.inputValue(), draft);
});
