import type { Recommendation, Tx } from "./bundle";

const CURRENCY_CODES: Record<string, string> = {
  "US Dollar": "USD", Euro: "EUR", "UK Pound": "GBP", Yen: "JPY", Yuan: "CNY", Rupee: "INR",
  "Canadian Dollar": "CAD", "Australian Dollar": "AUD", "Swiss Franc": "CHF", Shekel: "ILS",
  Ruble: "RUB", "Mexican Peso": "MXN", "Brazil Real": "BRL", "Saudi Riyal": "SAR", Bitcoin: "BTC",
};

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

export const pretty = (s: string | null | undefined): string => (s ?? "").replaceAll("_", " ");
