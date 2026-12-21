import { readFileSync } from "node:fs";
import { build } from "esbuild";
import { chromium } from "playwright-core";

export async function portalPage(t, sandboxes, handleRequest) {
  const bundle = await build({entryPoints:["web/main.js"], outdir:"out", bundle:true, write:false,
    format:"esm", external:["./terminal-runtime.js"], loader:{".css":"css"}});
  const html = readFileSync("portal/static/index.html", "utf8").replaceAll("__PORTAL_BASE_PATH__", "");
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({colorScheme:"light"});
  page.setDefaultTimeout(5000);
  await page.route("https://portal.test/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/") return route.fulfill({contentType:"text/html", body:html});
    for (const [suffix, contentType] of [["js","application/javascript"],["css","text/css"]]) {
      if (path === "/assets/portal." + suffix) return route.fulfill({contentType,
        body:bundle.outputFiles.find(file => file.path.endsWith("." + suffix)).text});
    }
    if (path === "/assets/caipe-sandbox-logo.png") return route.fulfill({path:"portal/static/caipe-sandbox-logo.png"});
    if (path === "/auth/config") return route.fulfill({json:{mode:"hosted"}});
    if (path === "/api/sandboxes") return route.fulfill({json:{sandboxes,mcp:{enabled:true},user_id:"alice",role:"user",can_manage:true,resource_policy:policy}});
    return handleRequest(route, path);
  });
  return page;
}

export const allocation = {cpu_limit_millicores:1000, cpu_request_millicores:500, memory_limit_mib:2048, memory_request_mib:1024, workspace_gib:5};
export const policy = {defaults:allocation, cpu_millicores:{min:100,max:4000}, memory_mib:{min:256,max:8192}, workspace_gib:{min:5,max:100}};
