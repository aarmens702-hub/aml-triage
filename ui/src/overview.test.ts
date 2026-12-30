import { describe, expect, test } from "vitest";
import { parseBundle, type Bundle } from "./bundle";
import { buildNames } from "./names";
import { buildOverview, lineText, type Overview } from "./overview";
import rawAch from "../public/cases/case-20261229T103506Z-e8cd16d9f983.json";
import rawCash from "../public/cases/case-20261229T103951Z-5261cb4d24a0.json";
import rawFixture from "../public/cases/case-fixture-001.json";

// Expected values are read off the recorded ledgers by hand (see the comments), never recomputed
// the way overview.ts computes them.

const load = (raw: unknown): Bundle => parseBundle(raw).bundle;
const overviewOf = (b: Bundle, pending = false): Overview => buildOverview(b, buildNames(b), { pending });
const acct = (b: Bundle, suffix: string): string => {
  const a = b.graph.accounts.find((x) => x.id.endsWith(suffix));
  if (!a) throw new Error(`no account ending ${suffix}`);
  return a.id;
};
const texts = (lines: { line?: unknown }[] | unknown[]): string[] =>
  (lines as never[]).map((l: never) => lineText((l as { line?: never }).line ?? l));

describe("money picture", () => {
  test("shows the receiver's cash flow on its own, not merged with cheques", () => {
    // ledger: the receiver paid account ...1d1094 seven cash payments of USD 409,567.87
    // (USD 2,866,975.09) and, separately, seven cheques of USD 303,278.74
    const b = load(rawAch);
    const names = buildNames(b);
    const ov = overviewOf(b);
    const row = ov.flows.find((f) => f.to === acct(b, "1d1094") && f.label.includes("cash"));
    expect(row?.label).toBe("USD 2,866,975 · 7 cash payments");
    expect(names(acct(b, "1d1094"))).toBe("Account A");
  });

  test("keeps ACH in capitals", () => {
    const ov = overviewOf(load(rawAch));
    expect(ov.flows.some((f) => /\b1 ACH payment\b/.test(f.label))).toBe(true);
    expect(ov.flows.some((f) => /\bach\b/.test(f.label))).toBe(false);
  });

  test("never rounds a small amount to zero", () => {
    const b = structuredClone(load(rawFixture));
    const a = b.case.alert;
    b.graph.transactions.push(
      { ...b.graph.transactions[0]!, tx_id: 990001, is_alert: false, from: a.to_account, to: a.from_account, amount_paid: 0.0123, payment_currency: "Bitcoin", receiving_currency: "Bitcoin", payment_format: "Bitcoin" },
      { ...b.graph.transactions[0]!, tx_id: 990002, is_alert: false, from: a.to_account, to: a.from_account, amount_paid: 0.0071, payment_currency: "Bitcoin", receiving_currency: "Bitcoin", payment_format: "Bitcoin" },
    );
    const row = overviewOf(b).flows.find((f) => f.label.startsWith("BTC"));
    expect(row?.label).toBe("BTC 0.0194 · 2 bitcoin payments");
  });
});

describe("what stands out", () => {
  test("counts the sender's other payees, leaving out the receiver", () => {
    // ledger: in the 24 hours before the alert the sender paid 9 accounts, one of them the receiver
    const st = texts(overviewOf(load(rawAch)).standouts);
    expect(st).toContain("Sender paid 8 other accounts in the 24 hours before this payment");
  });

  test("names the biggest flow by its own method", () => {
    const st = texts(overviewOf(load(rawAch)).standouts);
    expect(st[0]).toBe("Receiver paid Account A USD 2,866,975 in 7 cash payments over 8 days, before this payment");
  });

  test("leaves out model risk outside the top 10%", () => {
    // the cash case's alert sits at the 33rd percentile
    expect(texts(overviewOf(load(rawCash)).standouts).some((s) => s.startsWith("Model risk"))).toBe(false);
  });
});

describe("needs your judgement", () => {
  test("describes structuring as same-party totals, not single payments", () => {
    const j = texts(overviewOf(load(rawAch)).judgement).join("\n");
    expect(j).toContain("totalling $10,000 or more within 24 hours");
    expect(j).not.toContain("payments of $10,000 or more");
  });

  test("uses the true judgement-item count, and says when it cannot tell whose they are", () => {
    // the cash case: needs_human_count 1,688; the bundle's groups are capped at 50 items
    const j = texts(overviewOf(load(rawCash)).judgement).join("\n");
    expect(j).not.toContain("50 possible");
    expect(j).toContain("1,688");
    expect(j).toContain("does not say which involve the sender or receiver");
  });

  test("says who raised each problem, and keeps the verifier's words folded", () => {
    // the cash case: two citation-check issues and one verifier typology issue
    const items = overviewOf(load(rawCash)).judgement;
    const checker = items.find((i) => lineText(i.line).startsWith("The citation checker found 2 problems"));
    expect(checker?.fold?.items).toHaveLength(2);
    expect(items.some((i) => lineText(i.line).includes("verifier: an independent re-check"))).toBe(false);
  });

  test("counts a vendor hit once", () => {
    const b = structuredClone(load(rawFixture));
    b.case.open_issues = [{ id: "v1", severity: "high", raised_by: null, text: "vendor_screening_hit: the outside screening vendor (untrusted, synthetic demo list) reported a list match for a case party; a human must check it" }];
    b.case.vendor_screening = { status: "screened", trust: "untrusted", origin: "demo", n_parties: 2, n_screened: 2, n_hits: 1, n_errors: 0, results: [{ account: b.case.alert.to_account, hit: true, matches: [] }], data_warnings: [] };
    const j = texts(overviewOf(b).judgement);
    expect(j.filter((t) => /screening/i.test(t))).toHaveLength(1);
  });
});

describe("reports owed", () => {
  test("counts only the sender's and receiver's duties as theirs", () => {
    // the ACH case: 55 open duties, 6 of them for the alert's parties (n_alert_party_duties)
    const owed = overviewOf(load(rawAch)).owed;
    expect(texts(owed?.lines ?? [])).toEqual(["Receiver: 6 large cash reports (LCTR), CAD 542,747 each, due 16 to 23 Sept 2022"]);
    expect(owed?.more).toBe(0);
    expect(owed?.other).toBe(49);
  });

  test("says none when the parties owe nothing, even with many case duties", () => {
    // the cash case: 534 open duties, 0 for the alert's parties
    const owed = overviewOf(load(rawCash)).owed;
    expect(owed?.lines).toEqual([]);
    expect(owed?.more).toBe(0);
    expect(owed?.other).toBe(534);
  });

  test("reports an unchecked case file as not checked", () => {
    expect(overviewOf(load(rawFixture)).owed?.status).toBe("not_run");
  });
});

describe("a run still in progress", () => {
  test("shows the money so far and no findings", () => {
    const ov = overviewOf(load(rawAch), true);
    expect(ov.pending).toBe(true);
    expect(ov.standouts).toEqual([]);
    expect(ov.judgement).toEqual([]);
    expect(ov.owed).toBeNull();
    expect(ov.flows.some((f) => f.isAlert)).toBe(true);
  });
});
