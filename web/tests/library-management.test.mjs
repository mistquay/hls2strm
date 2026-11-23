import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import {
  canonicalRoute, cleanupDefaults, cleanupPreviewBlock, fileScenarios, libraryOperations,
  managementLibraryIds, managementParams, managementTabs, managementToolGroups, managementView, scanMatchesLibraries,
} from "../src/lib/library-management.ts";
import { routeHref, settingsCategory, subscriptionRoute } from "../src/lib/console-navigation.ts";

test("management defaults to guide without losing existing film/job deep links", () => {
  assert.equal(managementView(new URLSearchParams()), "center");
  assert.equal(managementView(new URLSearchParams("library=2")), "center");
  assert.equal(managementView(new URLSearchParams("ids=7,9&library=2")), "assets");
  assert.equal(managementView(new URLSearchParams("filter={}")), "assets");
  assert.equal(managementView(new URLSearchParams("job=3")), "history");
  assert.equal(managementView(new URLSearchParams("tab=metadata&job=3")), "metadata");
});

test("old STRM links open the unified workspace and preserve library scope", () => {
  const route = canonicalRoute("strm", new URLSearchParams("library=2"));
  assert.equal(route.page, "maintenance");
  assert.equal(route.params.get("tab"), "strm");
  assert.deepEqual(managementLibraryIds(route.params), [2]);
});

test("navigation retains scope but does not reuse a previous operation's job or action", () => {
  const original = new URLSearchParams("tab=cleanup&library=2&ids=8,9&job=3&action=remove&operation=rewrite");
  const next = managementParams(original, "differences");
  assert.equal(next.get("tab"), "differences");
  assert.equal(next.get("library"), "2");
  assert.equal(next.get("ids"), "8,9");
  assert.equal(next.has("job"), false);
  assert.equal(next.has("action"), false);
  assert.equal(next.has("operation"), false);
  assert.equal(original.get("job"), "3");
  assert.equal(managementParams(next, "cleanup", "remove").get("action"), "remove");
});

test("each deep-linked maintenance tool belongs to one group", () => {
  const views = managementToolGroups.flatMap(group => group.views);
  assert.deepEqual([...views].sort(), managementTabs.filter(([view]) => view !== "center").map(([view]) => view).sort());
});

test("old subscription links keep their ID and output library filters", () => {
  const params = new URLSearchParams("subscription=12&library=2");
  assert.equal(subscriptionRoute("libraries", params), "subscriptions");
  assert.equal(routeHref(subscriptionRoute("libraries", params), params), "#/subscriptions?subscription=12&library=2");
  assert.equal(subscriptionRoute("libraries", new URLSearchParams("tab=subscriptions")), "subscriptions");
  assert.equal(subscriptionRoute("libraries", new URLSearchParams("library=2")), "libraries");
});

test("deep links select their settings category and retain exact request identifiers", () => {
  assert.equal(settingsCategory("play-history"), "playback");
  assert.equal(settingsCategory("external"), "output");
  assert.equal(settingsCategory("sites"), "fetch");
  assert.equal(settingsCategory("health"), "advanced");
  assert.equal(routeHref("logs", { area: "play", request: "id+%&" }), "#/logs?area=play&request=id%2B%25%26");
});

test("direct manual-deletion links start with record reconciliation, not resource deletion", () => {
  assert.deepEqual(cleanupDefaults("differences", null), {action: "reconcile", disposition: "trash"});
  assert.deepEqual(cleanupDefaults("differences", "remove"), {action: "reconcile", disposition: "trash"});
  assert.deepEqual(cleanupDefaults("cleanup", "remove"), {action: "remove", disposition: "trash"});
  assert.deepEqual(cleanupDefaults("cleanup", null), {action: "resources", disposition: "permanent"});
});

test("single and multiple library scopes survive navigation without becoming all-library", () => {
  assert.deepEqual(managementLibraryIds(new URLSearchParams("library=2")), [2]);
  assert.deepEqual(managementLibraryIds(new URLSearchParams("libraries=2,3,2")), [2,3]);
  const next = managementParams(new URLSearchParams("libraries=2,3"), "cleanup");
  assert.deepEqual(managementLibraryIds(next), [2,3]);
  assert.deepEqual(managementLibraryIds(new URLSearchParams("libraries=NaN,-1,2")), [2]);
});

test("record-sync preview explains scanning, paused scans, fetch errors and missing selections", () => {
  const empty = { reconcile: true, total: 0, selectedCount: 0 };
  assert.match(cleanupPreviewBlock({ ...empty, scanStatus: "running" }), /扫描尚未结束/);
  assert.match(cleanupPreviewBlock({ ...empty, scanStatus: "paused" }), /恢复扫描/);
  assert.match(cleanupPreviewBlock({ ...empty, failed: true }), /读取列表失败/);
  assert.match(cleanupPreviewBlock({ ...empty, loading: true }), /正在读取/);
  assert.match(cleanupPreviewBlock({ ...empty, scanFailed: true }), /检查挂载和读取权限/);
  assert.match(cleanupPreviewBlock({ ...empty, unscanned: true }), /先扫描磁盘/);
  assert.match(cleanupPreviewBlock(empty), /没有匹配的缺失记录/);
  assert.match(cleanupPreviewBlock({ ...empty, total: 2 }), /勾选记录/);
  assert.equal(cleanupPreviewBlock({ ...empty, total: 2, selectedCount: 1 }), undefined);
  assert.match(cleanupPreviewBlock({ ...empty, total: 2, selectedCount: 1, busy: true }), /正在提交/);
  assert.match(cleanupPreviewBlock({ reconcile: false, total: 2, selectedCount: 0 }), /本地副本列表/);
});

test("scan gating follows the actual library scope, including all configured libraries", () => {
  assert.equal(scanMatchesLibraries([2, 3], [3]), true);
  assert.equal(scanMatchesLibraries([2, 3], [7]), false);
  assert.equal(scanMatchesLibraries([2, 3], []), true);
  assert.equal(scanMatchesLibraries(undefined, [7]), true);
});

test("each scenario points to an existing operation with explicit filesystem effects", () => {
  assert.equal(new Set(libraryOperations.map(op => op.id)).size, libraryOperations.length);
  for (const op of libraryOperations) {
    assert.ok(op.effects.length && op.boundary.length && op.impacts.length, op.id);
    if (op.view) assert.ok(managementTabs.some(([view]) => view === op.view));
    if (op.externalOnly) assert.equal(op.oneLibrary, true);
  }
  for (const scenario of fileScenarios) assert.ok(libraryOperations.some(op => op.id === scenario.operation));
  const locate = libraryOperations.find(op => op.id === "locate");
  assert.match(locate.boundary, /新增、改写或删除/);
  assert.match(libraryOperations.find(op => op.id === "reclassify").effects, /全局/);
  assert.match(libraryOperations.find(op => op.id === "resources").effects, /默认.*永久删除/);
});

test("verification defaults to no repair and inventory hides destructive controls", () => {
  const options = readFileSync(new URL("../src/components/verify-options.tsx", import.meta.url), "utf8");
  assert.match(options, /defaultVerifyOptions = \{ repair: false/);
  const workspace = readFileSync(new URL("../src/pages/maintenance.tsx", import.meta.url), "utf8");
  assert.match(workspace, /view === "cleanup" \|\| view === "differences"/);
  assert.match(workspace, /此工具不按影片筛选执行/);
  const libraries = readFileSync(new URL("../src/pages/libraries.tsx", import.meta.url), "utf8");
  assert.ok(!libraries.includes("/reclassify`"));
  assert.ok(!libraries.includes("/tidy?apply=false"));
});
