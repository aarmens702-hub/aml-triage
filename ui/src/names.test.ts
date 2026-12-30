import { expect, test } from "vitest";
import { parseBundle, type Bundle } from "./bundle";
import { buildNames } from "./names";
import rawAch from "../public/cases/case-20261229T103506Z-e8cd16d9f983.json";

const load = (raw: unknown): Bundle => parseBundle(raw).bundle;

test("the alert's parties are Sender and Receiver", () => {
  const b = load(rawAch);
  const names = buildNames(b);
  expect(names(b.case.alert.from_account)).toBe("Sender");
  expect(names(b.case.alert.to_account)).toBe("Receiver");
});

test("other accounts are lettered by money moved", () => {
  // ledger: account ...1d1094 took USD 4.99M from the receiver, more than any other account
  const b = load(rawAch);
  const id = b.graph.accounts.find((a) => a.id.endsWith("1d1094"))!.id;
  expect(buildNames(b)(id)).toBe("Account A");
});

test("during a live run, an account keeps its name as more payments arrive", () => {
  const full = load(rawAch);
  // halfway through the recorded events
  const seenAt = full.graph.transactions.map((t) => t.first_seen_event).filter((x): x is number => x != null).sort((x, y) => x - y);
  const cut = seenAt[Math.floor(seenAt.length / 2)] ?? 0;
  const partial: Bundle = { ...full, graph: { ...full.graph, transactions: full.graph.transactions.filter((t) => t.is_alert || (t.first_seen_event ?? 0) < cut) } };
  const early = buildNames(partial, "appearance");
  const late = buildNames(full, "appearance");
  const seen = partial.graph.transactions.flatMap((t) => [t.from, t.to]).filter((x): x is string => !!x);
  expect(seen.length).toBeGreaterThan(2);
  for (const id of seen) expect(late(id)).toBe(early(id));
});
