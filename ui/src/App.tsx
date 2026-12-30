import { type ChangeEvent, useCallback, useEffect, useState } from "react";
import { getHealth, type Health } from "./api";
import { parseBundle, type Bundle, type IndexEntry } from "./bundle";
import { AboutView } from "./AboutView";
import { CaseView } from "./CaseView";
import { Inset, Problem } from "./components/gov";
import { useDecisions } from "./useDecisions";
import { CaseFileView, CasesView, LiveRunView, QueueView } from "./workspace";

// GOV.UK Frontend has one (light) theme; the graph reads its colours once.
const THEME = "light";

/** Real recorded runs first (the default case on top), the synthetic fixture last. */
function sortIndex(list: IndexEntry[]): IndexEntry[] {
  const rank = (e: IndexEntry) => (e.default ? 0 : e.fixture ? 2 : 1);
  return [...list].sort((a, b) => rank(a) - rank(b));
}

function caseLabel(e: IndexEntry): string {
  const typ = e.typology ? `, ${e.typology}` : "";
  if (e.fixture) return `Fixture (synthetic)${typ}`;
  const alert = e.alert_tx != null ? `Alert ${e.alert_tx}` : e.case_id;
  return `${alert}${typ}`;
}

type Route =
  | { view: "about" }
  | { view: "replay" }
  | { view: "queue" }
  | { view: "cases" }
  | { view: "run"; id: string }
  | { view: "case"; id: string };

function readRoute(): Route | null {
  const h = window.location.hash.replace(/^#\/?/, "");
  const [head, id] = h.split("/");
  if (head === "about") return { view: "about" };
  if (head === "replay") return { view: "replay" };
  if (head === "queue") return { view: "queue" };
  if (head === "cases") return { view: "cases" };
  if (head === "runs" && id) return { view: "run", id: decodeURIComponent(id) };
  if (head === "case" && id) return { view: "case", id: decodeURIComponent(id) };
  return null;
}

function useRoute(): Route | null {
  const [route, setRoute] = useState(readRoute);
  useEffect(() => {
    const on = () => { setRoute(readRoute()); window.scrollTo(0, 0); };
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}

/** The static replay page (docs/dashboard.md): recorded bundles from cases/index.json. */
function ReplayView({ workspace }: { workspace: boolean }) {
  const [index, setIndex] = useState<IndexEntry[]>([]);
  const [current, setCurrent] = useState<string>("");
  const [bundle, setBundle] = useState<Bundle | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loadKey, setLoadKey] = useState(0);

  const load = useCallback((raw: unknown, label: string) => {
    try {
      const { bundle: b, warnings: w } = parseBundle(raw);
      setBundle(b);
      setWarnings(w);
      setError(null);
      setLoadKey((k) => k + 1);
      document.title = `Alert ${b.case.alert.tx_id ?? b.case.case_id} – Mailo`;
    } catch (e) {
      setError(`${label}: ${e instanceof Error ? e.message : String(e)}`);
    }
  }, []);

  const loadFile = useCallback(async (file: string) => {
    setCurrent(file);
    try {
      const res = await fetch(`cases/${file}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      load(await res.json(), file);
    } catch (e) {
      setError(`Could not load cases/${file}: ${e instanceof Error ? e.message : String(e)}`);
    }
  }, [load]);

  useEffect(() => {
    (async () => {
      try {
        const res = await fetch("cases/index.json");
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = (await res.json()) as { cases?: IndexEntry[] } | IndexEntry[];
        const list = sortIndex(Array.isArray(data) ? data : (data.cases ?? []));
        setIndex(list);
        const wanted = new URLSearchParams(window.location.search).get("case");
        const pick = list.find((c) => c.case_id === wanted) ?? list[0]; // sorted: default first
        if (pick) await loadFile(pick.file);
        else setError("No cases in cases/index.json. Open a case file instead.");
      } catch {
        setError("No case index found (cases/index.json). Open a case file instead.");
      }
    })();
  }, [loadFile]);

  const onFile = async (e: ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    if (!f) return;
    try {
      load(JSON.parse(await f.text()), f.name);
      setCurrent("");
    } catch (err) {
      setError(`${f.name}: not valid JSON (${err instanceof Error ? err.message : String(err)})`);
    }
  };

  const step = Number(new URLSearchParams(window.location.search).get("step"));
  const decisions = useDecisions(bundle?.case.case_id ?? null, workspace ? null : "Decisions need the workspace (scripts/serve.py).");
  return (
    <>
      {error ? <Problem>{error}</Problem> : null}
      {warnings.map((w) => <Inset key={w}>{w}</Inset>)}
      <div className="app-picker">
        {index.length > 0 ? (
          <div className="govuk-form-group">
            <label className="govuk-label govuk-label--s" htmlFor="recorded-run">Recorded run</label>
            <select id="recorded-run" className="govuk-select" value={current}
              onChange={(e) => e.target.value && loadFile(e.target.value)}>
              {current === "" ? <option value="">Opened file</option> : null}
              {index.map((c) => <option key={c.file} value={c.file} title={c.case_id}>{caseLabel(c)}</option>)}
            </select>
          </div>
        ) : null}
        <label className="govuk-link govuk-body" style={{ cursor: "pointer", marginBottom: 8 }}>
          Open a case file from your computer
          <input type="file" accept="application/json,.json" onChange={onFile} hidden />
        </label>
      </div>
      {bundle ? (
        <CaseView key={loadKey} bundle={bundle} themeKey={THEME}
          source={bundle.fixture ? "Synthetic fixture" : "Recorded run"}
          decisions={decisions}
          startAt={Number.isFinite(step) && step > 0 ? step : undefined} />
      ) : !error ? (
        <p className="app-loading">Loading case…</p>
      ) : null}
    </>
  );
}

export default function App() {
  const route = useRoute();
  const [health, setHealth] = useState<Health | null | undefined>(undefined);

  useEffect(() => {
    let stop = false;
    const poll = async () => {
      const h = await getHealth();
      if (!stop) setHealth(h);
    };
    void poll();
    const id = window.setInterval(() => void poll(), 5000);
    return () => { stop = true; window.clearInterval(id); };
  }, []);

  // No backend (the static GitHub Pages build): it opens on the About page, with recorded runs.
  const workspace = health != null;
  const view: Route = route ?? (workspace ? { view: "queue" } : { view: "about" });
  useEffect(() => {
    if (view.view === "about") document.title = "How Mailo works – Mailo";
    else if (view.view === "queue") document.title = "Alerts – Mailo";
    else if (view.view === "cases") document.title = "Case files – Mailo";
    else if (view.view === "run") document.title = `Investigation ${view.id} – Mailo`;
  }, [view]);

  const navItem = (label: string, hash: string, on: boolean) => (
    <li key={hash} className={`govuk-service-navigation__item${on ? " govuk-service-navigation__item--active" : ""}`}>
      <a className="govuk-service-navigation__link" href={hash} aria-current={on ? "page" : undefined}>
        {on ? <strong className="govuk-service-navigation__active-fallback">{label}</strong> : label}
      </a>
    </li>
  );

  return (
    <>
      <a href="#main-content" className="govuk-skip-link"
        onClick={(e) => { e.preventDefault(); document.getElementById("main-content")?.focus(); }}>
        Skip to main content
      </a>
      <header className="govuk-generic-header">
        <div className="govuk-generic-header__container govuk-width-container">
          <div className="govuk-generic-header__logo">
            <a href={workspace ? "#/queue" : "#/about"} className="govuk-generic-header__homepage-link">Mailo</a>
          </div>
        </div>
      </header>
      <section aria-label="Service information" className="govuk-service-navigation">
        <div className="govuk-width-container">
          <div className="govuk-service-navigation__container">
            <span className="govuk-service-navigation__service-name">
              <a href={workspace ? "#/queue" : "#/about"} className="govuk-service-navigation__link">AML investigations</a>
            </span>
            <nav aria-label="Menu" className="govuk-service-navigation__wrapper">
              <ul className="govuk-service-navigation__list">
                {workspace ? navItem("Alerts", "#/queue", view.view === "queue" || view.view === "run") : null}
                {workspace ? navItem("Case files", "#/cases", view.view === "cases" || view.view === "case") : null}
                {navItem("Recorded runs", "#/replay", view.view === "replay")}
                {navItem("About", "#/about", view.view === "about")}
              </ul>
            </nav>
          </div>
        </div>
      </section>

      <div className="govuk-width-container">
        {health?.runner === "replay" || !workspace ? (
          <div className="govuk-phase-banner">
            <p className="govuk-phase-banner__content">
              <strong className="govuk-tag govuk-phase-banner__content__tag">Demo</strong>
              <span className="govuk-phase-banner__text">
                {workspace ? "Investigations replay recorded runs. No model is called." : "Recorded investigations only. No model is called."}
              </span>
            </p>
          </div>
        ) : null}
        <main className="govuk-main-wrapper app-main" id="main-content" tabIndex={-1}>
          {health === undefined && route && route.view !== "replay" && route.view !== "about" ? (
            <p className="app-loading">Connecting…</p>
          ) : view.view === "about" ? (
            <AboutView workspace={workspace} />
          ) : !workspace && view.view !== "replay" ? (
            <Problem>
              The workspace backend is not running (scripts/serve.py).{" "}
              <a className="govuk-link" href="#/replay">Open recorded runs</a>
            </Problem>
          ) : view.view === "replay" ? (
            <ReplayView workspace={workspace} />
          ) : view.view === "queue" && health ? (
            <QueueView health={health} />
          ) : view.view === "cases" ? (
            <CasesView />
          ) : view.view === "run" ? (
            <LiveRunView runId={view.id} themeKey={THEME} />
          ) : view.view === "case" ? (
            <CaseFileView caseId={view.id} themeKey={THEME} />
          ) : null}
        </main>
      </div>
      <footer className="govuk-footer">
        <div className="govuk-width-container">
          <div className="govuk-footer__meta">
            <div className="govuk-footer__meta-item govuk-footer__meta-item--grow">
              <p className="govuk-body-s govuk-!-margin-bottom-0">
                Mailo drafts case files for analysts. It does not file reports with FINTRAC.
              </p>
            </div>
          </div>
        </div>
      </footer>
    </>
  );
}
