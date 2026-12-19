// Run with Node 22+ and no browser or network. Exercise the actual dashboard renderers.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { runInNewContext, Script } from "node:vm";

const html = readFileSync(new URL("../web/index.html", import.meta.url), "utf8");
const source = html.split("<script>")[1].split("</script>")[0];
new Script(source);
const renderers = source.slice(0, source.indexOf("/* ---------- candle chart"));

function render(data) {
  const fields = {};
  const document = {
    getElementById(id) {
      assert.ok(html.includes(`id="${id}"`), `missing element ${id}`);
      return fields[id] ??= { querySelectorAll: () => [] };
    },
  };
  const state = {
    now: "2026-12-19T12:00:00-05:00", curve: [], missing_history: [], trades: [], positions: [],
    account: { equity: 5100, start_equity: 5000 }, totals: { gross: 102 }, ...data,
  };
  runInNewContext(renderers + "\nrenderPerf(state); renderCalendar(state); renderLearning(state);",
                  { document, state });
  return fields;
}

test("missing marks cannot turn into zero returns or an understated drawdown", () => {
  const view = render({
    curve: [{ d: "2026-12-16", equity: 4900, net: null, pct: null }],
    missing_history: ["2026-12-15"],
  });
  assert.equal(view["k-dd"].textContent, "—");
  assert.match(view.cal.innerHTML, /Missing/);
  assert.match(view["r-m"].innerHTML, /—/);
  assert.doesNotMatch(view["cal-sum"].innerHTML, /\$0\.00/);
});

test("net equity, gross fills and drawdown use separate measures", () => {
  const view = render({
    curve: [{ d: "2026-12-15", equity: 5500, net: 500, pct: 10 },
            { d: "2026-12-16", equity: 5100, net: -400, pct: -400 / 55 }],
  });
  assert.equal(view["k-dd"].textContent, "7.27%");
  assert.match(view["p-net"].innerHTML, /\+\$100\.00/);
  assert.equal(view["p-gross"].textContent, "+$102.00");
  assert.match(view["cal-sum"].innerHTML, /\+\$100\.00/);
});

test("the trial flags review at 60 paper closes and shows both cost cases", () => {
  const trial = {
    days: 30, start: "2026-10-28", paper_trades: 59, review_trades: 60, excluded: 1,
    slippage_bps: 5, stress_bps: 10, max_gap: 5,
    books: [{ name: "gap_early", trades: 65, net: 10, stress_net: 8, drawdown_pct: 1 },
            { name: "gap_small", trades: 40, net: 20, stress_net: 15, drawdown_pct: 0 }],
  };
  assert.doesNotMatch(render({ trial })["trial-note"].textContent, /review due/i);
  const view = render({ trial: { ...trial, paper_trades: 60 } });
  assert.match(view["trial-note"].textContent, /review due/i);
  assert.match(view["trial-table"].innerHTML, /\$20\.00/);
  assert.match(view["trial-table"].innerHTML, /\$15\.00/);
  assert.match(view["trial-dates"].textContent, /1 incomplete/);
});
