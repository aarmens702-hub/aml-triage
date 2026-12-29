// Small wrappers for GOV.UK Frontend markup used across the pages.
import type { ReactNode } from "react";

export function SummaryList({ children, compact = false, noBorder = false }: {
  children: ReactNode; compact?: boolean; noBorder?: boolean;
}) {
  const cls = ["govuk-summary-list", compact ? "govuk-summary-list--compact" : "", noBorder ? "govuk-summary-list--no-border" : ""];
  return <dl className={cls.join(" ").trim()}>{children}</dl>;
}

export function Row({ k, children }: { k: ReactNode; children: ReactNode }) {
  return (
    <div className="govuk-summary-list__row">
      <dt className="govuk-summary-list__key">{k}</dt>
      <dd className="govuk-summary-list__value">{children}</dd>
    </div>
  );
}

export type TagColour = "blue" | "grey" | "green" | "orange" | "red" | "turquoise" | "yellow" | "purple";

export function Tag({ colour, children }: { colour?: TagColour; children: ReactNode }) {
  return <strong className={`govuk-tag${colour ? ` govuk-tag--${colour}` : ""}`}>{children}</strong>;
}

/** The error summary, for a page that failed to load or a form that failed to send. */
export function Problem({ children }: { children: ReactNode }) {
  return (
    <div className="govuk-error-summary" role="alert" tabIndex={-1}>
      <h2 className="govuk-error-summary__title">There is a problem</h2>
      <div className="govuk-error-summary__body"><p className="govuk-body govuk-!-margin-bottom-0">{children}</p></div>
    </div>
  );
}

export function Inset({ children }: { children: ReactNode }) {
  return <div className="govuk-inset-text">{children}</div>;
}

/** Breadcrumbs: links, then the current page as plain text. */
export function Crumbs({ items }: { items: { label: string; href?: string }[] }) {
  return (
    <nav className="govuk-breadcrumbs" aria-label="Breadcrumb">
      <ol className="govuk-breadcrumbs__list">
        {items.map((it) => (
          <li key={it.label} className="govuk-breadcrumbs__list-item">
            {it.href ? <a className="govuk-breadcrumbs__link" href={it.href}>{it.label}</a> : it.label}
          </li>
        ))}
      </ol>
    </nav>
  );
}
