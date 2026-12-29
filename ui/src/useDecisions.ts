import { useCallback, useEffect, useState } from "react";
import { getDecisions, recordDecision, type DecisionKind, type DecisionState } from "./api";
import type { Decisions } from "./components/DecisionBar";

/** The analyst's decisions on one case file. `disabled` explains why they cannot be recorded. */
export function useDecisions(caseId: string | null, disabled: string | null): Decisions | undefined {
  const [state, setState] = useState<DecisionState | null>(null);
  useEffect(() => {
    setState(null);
    if (!caseId || disabled) return;
    let stop = false;
    getDecisions(caseId).then((s) => { if (!stop) setState(s); }).catch(() => undefined);
    return () => { stop = true; };
  }, [caseId, disabled]);
  const record = useCallback(async (decision: DecisionKind, analyst: string, note: string) => {
    if (!caseId) return;
    setState(await recordDecision(caseId, decision, analyst, note));
  }, [caseId]);
  if (!caseId) return undefined;
  return { caseId, state, disabled, record };
}
