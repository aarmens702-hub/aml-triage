import type { Recommendation, Tx } from "./bundle";

const CURRENCY_CODES: Record<string, string> = {
  "US Dollar": "USD", Euro: "EUR", "UK Pound": "GBP", Yen: "JPY", Yuan: "CNY", Rupee: "INR",
  "Canadian Dollar": "CAD", "Australian Dollar": "AUD", "Swiss Franc": "CHF", Shekel: "ILS",
  Ruble: "RUB", "Mexican Peso": "MXN", "Brazil Real": "BRL", "Saudi Riyal": "SAR", Bitcoin: "BTC",
};

/** Rough USD value of one unit, for ORDERING amounts in mixed currencies only. Never shown:
 *  every amount on screen stays in its own currency. */
const RANK_USD: Record<string, number> = {
  USD: 1, EUR: 1.1, GBP: 1.27, JPY: 0.0068, CNY: 0.14, INR: 0.012, CAD: 0.74, AUD: 0.66, CHF: 1.1,
  ILS: 0.27, RUB: 0.011, MXN: 0.058, BRL: 0.19, SAR: 0.27, BTC: 30000,
};
export const rankUsd = (amount: number | null | undefined, currency: string | null | undefined): number =>
  (amount ?? 0) * (RANK_USD[ccy(currency)] ?? 1);

export const ccy = (name: string | null | undefined): string =>
  name ? (CURRENCY_CODES[name] ?? name) : "";

export function money(amount: number | null | undefined, currency?: string | null): string {
  if (amount == null) return "?";
  const n = amount.toLocaleString("en-US", { maximumFractionDigits: 2 });
  return `${ccy(currency)} ${n}`.trim();
}

export function compactMoney(amount: number | null | undefined, currency?: string | null): string {
  if (amount == null) return "";
  const n = amount >= 1000 ? `${(amount / 1000).toFixed(amount >= 100000 ? 0 : 1)}k` : `${amount}`;
  return `${ccy(currency)} ${n}`.trim();
}

/** "0070:81F4B0D30" -> "0070:81F4…D30" for tight spaces; full id stays in titles. */
export function shortAcct(id: string | null | undefined): string {
  if (!id) return "?";
  const [bank, acct = ""] = id.split(":");
  return acct.length > 8 ? `${bank}:${acct.slice(0, 4)}…${acct.slice(-3)}` : id;
}

export function secs(ms: number | null | undefined): string {
  if (ms == null) return "–";
  return `+${(ms / 1000).toFixed(1)}s`;
}

/** "case lead" -> "Case lead". */
export const capitalise = (t: string): string => t.charAt(0).toUpperCase() + t.slice(1);

export const score = (v: number | null | undefined, digits = 3): string =>
  v == null ? "–" : v.toFixed(digits);

export const REC_LABEL: Record<Recommendation, string> = {
  escalate_for_review: "Escalate for review",
  low_priority_for_review: "Low priority for review",
};

export const txAmount = (t: Tx): string => money(t.amount_paid, t.payment_currency);

export function txReceived(t: Tx): string | null {
  if (t.amount_received == null) return null;
  if (t.amount_received === t.amount_paid && t.receiving_currency === t.payment_currency) {
    return null;
  }
  return money(t.amount_received, t.receiving_currency);
}

/** "case_lead" -> "case lead"; a one-call hop "case_lead:duty-check" -> "case lead (duty check)". */
export const pretty = (s: string | null | undefined): string => {
  const hop = /^([a-z_]+):([a-z-]+)$/.exec(s ?? "");
  if (hop) return `${(hop[1] ?? "").replaceAll("_", " ")} (${(hop[2] ?? "").replaceAll("-", " ")})`;
  return (s ?? "").replaceAll("_", " ");
};

/** A re-ranker percentile as the share of alerts it beats: 99.6 -> "Top 1%". */
export function topShare(pctl: number | null | undefined): string {
  if (pctl == null) return "–";
  const share = 100 - pctl;
  return share < 1 ? "Top 1%" : `Top ${Math.ceil(share)}%`;
}

/** "2022-09-10 00:52" -> "10 Sep 2022, 00:52" (GOV.UK style: day first, short month in tables) */
export function shortDate(ts: string | null | undefined): string {
  if (!ts) return "";
  const d = new Date(ts.replace(" ", "T"));
  if (Number.isNaN(d.getTime())) return ts;
  return `${d.toLocaleString("en-GB", { day: "numeric", month: "short", year: "numeric" })}, ${ts.slice(11, 16)}`;
}

/** "2022-09-10 00:52" -> "10 September 2022, 00:52" */
export function longDate(ts: string | null | undefined): string {
  if (!ts) return "";
  const d = new Date(ts.replace(" ", "T"));
  if (Number.isNaN(d.getTime())) return ts;
  return `${d.toLocaleString("en-GB", { day: "numeric", month: "long", year: "numeric" })}, ${ts.slice(11, 16)}`;
}

/** An amount with its currency code first: "USD 17,108.43". */
export function amountText(v: number | null | undefined, currency?: string | null): string {
  if (v == null) return "–";
  const n = v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return `${ccy(currency)} ${n}`.trim();
}

export const DECISION_LABEL: Record<string, string> = {
  escalate: "Escalated",
  no_further_action: "No further action",
};
