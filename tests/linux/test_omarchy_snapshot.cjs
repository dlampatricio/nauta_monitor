const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { resolve } = require("node:path");
const { runInNewContext } = require("node:vm");
const test = require("node:test");

const model = {};
runInNewContext(readFileSync(resolve(__dirname, "../../nauta_monitor/platform/linux/omarchy/Snapshot.js"), "utf8"), model);

const markup = '<img src="https://example.invalid/tracker">';
const zero = {
  version: 1,
  credit_cup: 0,
  hours: 0,
  account_status: markup,
  last_success_at: 1000,
  last_attempt_at: 1000,
  result: "ok",
  stale_after_seconds: 180,
};
const parse = (value) => model.parse(JSON.stringify(value));

test("zero, missing, stale and failed results stay distinct", () => {
  const latest = parse(zero);
  assert.equal(latest.credit_cup, 0);
  assert.equal(model.remainingSeconds(latest, 1000), 0);
  assert.equal(model.remainingSeconds(null, 1000), null);
  assert.equal(model.freshness(null, 1000), "noData");
  assert.equal(model.freshness(latest, 1180), "fresh");
  assert.equal(model.freshness(latest, 1181), "stale");
  assert.equal(model.freshness(parse({ ...zero, result: "error", last_attempt_at: 1120 }), 1120), "error");
  assert.equal(model.freshness(parse({
    ...zero, result: "error", last_success_at: null, hours: null, credit_cup: null, account_status: null,
  }), 1000), "errorNoData");
});

test("the remaining-time display counts down locally with minute resolution", () => {
  const oneHour = parse({ ...zero, credit_cup: 12.5, hours: 1 });
  assert.equal(model.remainingSeconds(oneHour, 1000), 3600);
  assert.equal(model.remainingSeconds(oneHour, 1061), 3539);
  assert.equal(model.remainingSeconds(oneHour, 5000), 0);
  assert.equal(model.countdownLabel(3661, String), "1 h 01 m");
  assert.equal(model.countdownLabel(3599, String), "0 h 59 m");
  assert.equal(model.countdownLabel(0, String), "0 h 00 m");
});

test("invalid and oversized snapshots are not displayed", () => {
  assert.equal(model.parse("{"), null);
  for (const fields of [
    { version: 2 }, { hours: "0" }, { credit_cup: -1 }, { account_status: "x".repeat(257) },
    { last_success_at: null }, { last_attempt_at: 999 }, { ignored: "x".repeat(4096) },
  ]) assert.equal(parse({ ...zero, ...fields }), null);
});

test("widget shows a local countdown without account metadata", () => {
  const qml = readFileSync(resolve(__dirname, "../../nauta_monitor/platform/linux/omarchy/BarWidget.qml"), "utf8");
  assert.equal(parse(zero).account_status, markup);
  assert.match(qml, /Snapshot\.remainingSeconds\(snapshot, now\)/);
  assert.match(qml, /interval: 60000[\s\S]*?root\.now = Date\.now\(\) \/ 1000/);
  assert.doesNotMatch(qml, /strings\.t\("(updated|balance|account)"\)/);
});

test("the access and service terminal has its own enlarged scrolling viewport", () => {
  const qml = readFileSync(resolve(__dirname, "../../nauta_monitor/platform/linux/omarchy/BarWidget.qml"), "utf8");
  assert.match(qml, /contentHeight: fittedContentHeight\(loadedContentHeight, Commons\.Style\.space\(600\)\)/);
  assert.match(qml, /id: activityLogView[\s\S]*?height: Commons\.Style\.space\(190\)/);
  assert.match(qml, /id: activityLogView[\s\S]*?ScrollBar\.vertical: ScrollBar \{ policy: ScrollBar\.AsNeeded \}/);
  assert.match(qml, /id: accessProc[\s\S]*?stdout: SplitParser/);
  assert.match(qml, /text: strings\.t\("internetAccess"\)/);
  assert.match(qml, /text: strings\.t\("accountMonitor"\)/);
  assert.doesNotMatch(qml, /Flickable\s*\{\s*anchors\.fill: parent/);
});
