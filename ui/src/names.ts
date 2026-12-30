import { createContext, useContext } from "react";
import type { Bundle } from "./bundle";
import { rankUsd, shortAcct } from "./format";

/** Account aliases are long codes. On a case page each account gets a role name instead:
 *  the alert's sender and receiver, then Account A, B, C... for the rest. A finished case orders
 *  them by money moved through them (ranked on a rough USD scale); a live run orders them by when
 *  they first appeared, so a name never changes while payments keep arriving. The alias stays
 *  available as a tooltip. */
export type NameOf = (id: string | null | undefined) => string;
export type NameOrder = "money" | "appearance";

export function buildNames(bundle: Bundle, order: NameOrder = "money"): NameOf {
  const a = bundle.case.alert;
  const names = new Map<string, string>();
  if (a.from_account) names.set(a.from_account, "Sender");
  if (a.to_account && a.to_account !== a.from_account) names.set(a.to_account, "Receiver");
  const moved = new Map<string, number>();
  const firstSeen = new Map<string, number>();
  for (const t of bundle.graph.transactions) {
    for (const id of [t.from, t.to]) {
      if (!id) continue;
      const at = t.first_seen_event ?? Number.MAX_SAFE_INTEGER;
      firstSeen.set(id, Math.min(firstSeen.get(id) ?? at, at));
      if (t.from !== t.to) moved.set(id, (moved.get(id) ?? 0) + rankUsd(t.amount_paid, t.payment_currency));
    }
  }
  for (const acc of bundle.graph.accounts) {
    if (!moved.has(acc.id)) moved.set(acc.id, 0);
    if (!firstSeen.has(acc.id)) firstSeen.set(acc.id, Number.MAX_SAFE_INTEGER);
  }
  const byMoney = (x: string, y: string) => (moved.get(y) ?? 0) - (moved.get(x) ?? 0) || x.localeCompare(y);
  const byAppearance = (x: string, y: string) => (firstSeen.get(x) ?? 0) - (firstSeen.get(y) ?? 0) || x.localeCompare(y);
  const rest = [...moved.keys()].filter((id) => !names.has(id)).sort(order === "money" ? byMoney : byAppearance);
  rest.forEach((id, i) => names.set(id, `Account ${letters(i)}`));
  return (id) => (id ? (names.get(id) ?? shortAcct(id)) : "?");
}

/** 0 -> A, 25 -> Z, 26 -> AA, 27 -> AB ... */
function letters(i: number): string {
  let s = "";
  let n = i;
  do {
    s = String.fromCharCode(65 + (n % 26)) + s;
    n = Math.floor(n / 26) - 1;
  } while (n >= 0);
  return s;
}

/** Bank part of an alias ("06140467" of "06140467:acct…") -> the account id with that bank,
 *  when exactly one account in the case has it. Agents often write the bank part alone. */
export function bankIds(bundle: Bundle): Map<string, string> {
  const byBank = new Map<string, string[]>();
  for (const acc of bundle.graph.accounts) {
    const bank = acc.id.split(":")[0] ?? "";
    byBank.set(bank, [...(byBank.get(bank) ?? []), acc.id]);
  }
  const out = new Map<string, string>();
  for (const [bank, ids] of byBank) if (ids.length === 1 && ids[0]) out.set(bank, ids[0]);
  return out;
}

export const NamesContext = createContext<NameOf>(shortAcct);
export const useNameOf = (): NameOf => useContext(NamesContext);
