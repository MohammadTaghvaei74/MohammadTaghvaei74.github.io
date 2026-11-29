"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const root = process.env.FRESHNESS_SOURCE_ROOT || path.resolve(__dirname, "..");
const app = fs.readFileSync(path.join(root, "market/app-fast-recovery-20261024-axis.js"), "utf8");
const transport = fs.readFileSync(path.join(root, "market/observation-ui.js"), "utf8");
test("comprehensive table consumes the continuously published canonical feed", () => {
  assert.match(app, /fetchJson\("data\/comprehensive\.json\?cb=/);
  assert.doesNotMatch(app, /data\/comprehensive-live-v2\.json/);
});
const gate = transport.match(/const canonicalAllowed=data=>\{([\s\S]*?)\n     \};/)[1];
const clock = transport.split("\n").find(line => line.includes("const tehranParts="));
function allowed(pathname, stamp) {
  const now = Date.parse("2026-11-29T10:00:00+03:30");
  class FixedDate extends Date {
    constructor(...args) { super(...(args.length ? args : [now])); }
    static now() { return now; }
  }
  const context = {Date: FixedDate, Intl, URL, url: new URL("https://example.test" + pathname), marketJson: pathname.endsWith("/market.json"), stamp};
  vm.createContext(context);
  return vm.runInContext(clock + "\nconst canonicalAllowed=data=>{" + gate + "\n}; canonicalAllowed({generated_at:stamp});", context);
}
for (const feed of ["market", "comprehensive"]) {
  test(feed + " rejects stale-day and over-age snapshots during market hours", () => {
    assert.equal(allowed("/market/data/" + feed + ".json", "2026-11-23T12:30:51+03:30"), false);
    assert.equal(allowed("/market/data/" + feed + ".json", "2026-11-29T09:57:00+03:30"), false);
    assert.equal(allowed("/market/data/" + feed + ".json", null), false);
    assert.equal(allowed("/market/data/" + feed + ".json", "2026-11-29T09:59:30+03:30"), true);
  });
}
