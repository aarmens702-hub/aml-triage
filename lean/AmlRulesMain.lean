/-
  `lake exe amlrules`: reads a JSON case on stdin, writes JSON obligations on stdout.
  Interface: docs/fintrac-rules.md, "JSON interface".

  This file is trusted glue, not proved: JSON parsing, interning string ids to numbers, merging
  identical obligations, and dates. The rules themselves are `AmlRules.obligations`,
  `AmlRules.directiveObligations`, `AmlRules.needsHuman` and `AmlRules.deadlineDay`, which
  the theorems in AmlRules/Theorems.lean are about.
-/
import Lean.Data.Json
import AmlRules

open Lean AmlRules

def version : String := "0.1.0"

/-! ## Input -/

structure Parsed where
  cfg : Config
  txs : Array Txn
  ids : Array String      -- txn index → input id
  parties : Array String  -- party number → input id

abbrev P := StateT (Array String) (Except String)

def intern (s : String) : P Nat := do
  let ps ← get
  match ps.findIdx? (· == s) with
  | some i => pure i
  | none => set (ps.push s); pure ps.size

def lift {α} (e : Except String α) : P α := StateT.lift e

def optBool (j : Json) (k : String) : Except String Bool :=
  match j.getObjVal? k with
  | .error _ => pure false
  | .ok .null => pure false
  | .ok v => match v.getBool? with
    | .ok b => pure b
    | .error _ => throw s!"field '{k}' must be a boolean"

def reqStr (j : Json) (k : String) : Except String String :=
  match j.getObjVal? k with
  | .ok (.str s) => pure s
  | .ok (.num n) => pure (toString n)
  | _ => throw s!"field '{k}' is required and must be a string"

def reqNat (j : Json) (k : String) : Except String Nat :=
  match j.getObjVal? k >>= Json.getNat? with
  | .ok n => pure n
  | .error _ => throw s!"field '{k}' is required and must be a non-negative integer"

def parseKind : String → Except String Kind
  | "cash" => pure .cash
  | "virtual_currency" => pure .vc
  | "eft" => pure .eft
  | "other" => pure .other
  | k => throw s!"unknown kind '{k}' (cash | virtual_currency | eft | other)"

def parseCountry (j : Json) : Except String (Option Country) :=
  match j.getObjVal? "directive_country" with
  | .error _ | .ok .null => pure none
  | .ok (.str "IR") => pure (some .ir)
  | .ok (.str "KP") => pure (some .kp)
  | .ok (.str "RU") => pure (some .ru)
  | .ok v => throw s!"unknown directive_country {v.compress} (IR | KP | RU | null)"

def parseTxn (idx : Nat) (j : Json) : P (String × Txn) := do
  let id ← lift (reqStr j "id")
  let ts ← lift (reqNat j "ts_minute")
  if ts < 1440 then lift (throw s!"transaction '{id}': ts_minute must be at least 1440")
  let cents ← lift (reqNat j "amount_cents")
  let kind ← lift (reqStr j "kind" >>= parseKind)
  let conductor ← intern (← lift (reqStr j "conductor"))
  let beneficiary ← intern (← lift (reqStr j "beneficiary"))
  let onBehalfOf ← match j.getObjVal? "on_behalf_of" with
    | .error _ | .ok .null => pure none
    | .ok (.str s) => some <$> intern s
    | .ok _ => lift (throw s!"transaction '{id}': on_behalf_of must be a string or null")
  let international ← lift (optBool j "international")
  let eftIntermediary ← lift (optBool j "eft_intermediary")
  let fromFinancialOrPublic ← lift (optBool j "from_financial_entity_or_public_body")
  let exemptBeneficiary ← lift (optBool j "exempt_beneficiary")
  let directive ← lift (parseCountry j)
  pure (id, { id := idx, ts, cents, kind, international, eftIntermediary, conductor, onBehalfOf,
              beneficiary, fromFinancialOrPublic, exemptBeneficiary, directive })

def parseInput (j : Json) : Except String Parsed := do
  let c := (j.getObjVal? "config").toOption.getD (Json.mkObj [])
  let windowStart ← match c.getObjVal? "window_start_minute" with
    | .error _ | .ok .null => pure 0
    | .ok v => match v.getNat? with
      | .ok n => pure n
      | .error _ => throw "config.window_start_minute must be a non-negative integer"
  let holidays ← match c.getObjVal? "holidays" with
    | .error _ | .ok .null => pure []
    | .ok v => do
      let arr ← v.getArr?.mapError (fun _ => "config.holidays must be a list of day numbers")
      arr.toList.mapM fun h => h.getNat?.mapError (fun _ => "config.holidays must be a list of day numbers")
  let weekendsNonWorking ← match c.getObjVal? "weekends_non_working" with
    | .error _ | .ok .null => pure true
    | .ok v => v.getBool?.mapError (fun _ => "config.weekends_non_working must be a boolean")
  let arr ← (j.getObjVal? "transactions" >>= Json.getArr?).mapError
    (fun _ => "'transactions' must be a list")
  let (pairs, parties) ← (arr.toList.zipIdx.mapM fun (t, i) => parseTxn i t).run #[]
  let ids := pairs.map (·.1)
  if ids.eraseDups.length != ids.length then throw "transaction ids must be unique"
  pure { cfg := { windowStart, holidays, weekendsNonWorking }, txs := (pairs.map (·.2)).toArray,
         ids := ids.toArray, parties }

/-! ## Dates (days since 1970-01-01 → ISO date; Hinnant's civil_from_days) -/

def isoDate (z : Nat) : String :=
  let z := z + 719468
  let era := z / 146097
  let doe := z - era * 146097
  let yoe := (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365
  let doy := doe - (365 * yoe + yoe / 4 - yoe / 100)
  let mp := (5 * doy + 2) / 153
  let d := doy - (153 * mp + 2) / 5 + 1
  let m := if mp < 10 then mp + 3 else mp - 9
  let y := yoe + era * 400 + (if m ≤ 2 then 1 else 0)
  let pad (n w : Nat) := String.ofList (List.replicate (w - (toString n).length) '0') ++ toString n
  s!"{pad y 4}-{pad m 2}-{pad d 2}"

/-! ## Output -/

def dutyName : Duty → String
  | .lctr => "LCTR" | .lvctr => "LVCTR" | .eftr => "EFTR"

def basisName : Basis → String
  | .conductor => "conductor" | .thirdParty => "on_behalf_of" | .beneficiary => "beneficiary"

def ruleRef : Duty → String
  | .lctr => "https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/lctr-doie/lctr-doie-eng"
  | .lvctr => "https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/lvctr/lvctr-eng"
  | .eftr => "https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/eft-dt/eft-dt-eng"

def deadlineRule : Duty → String
  | .lctr => "15 calendar days after the day the cash is received"
  | .lvctr => "5 working days after the day the virtual currency is received"
  | .eftr => "5 working (business) days after the transfer"

def ref24h : String := "https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/24hour/1-eng"
def refDirectives : String := "https://fintrac-canafe.canada.ca/obligations/directives-eng"
def refIranAdvisory : String := "https://fintrac-canafe.canada.ca/notices-avis/avs/2026-07-15-eng"

def idsJson (p : Parsed) (l : List Txn) : Json :=
  Json.arr ((l.map fun t => Json.str (p.ids[t.id]!)).toArray)

def sortStrings (l : List String) : List String := l.mergeSort (fun a b => decide (a ≤ b))

def receiptDay (l : List Txn) : Nat := (l.map fun t => dayOf t.ts).foldl min (dayOf (l.head!.ts))

/-- Merge the proved `obligations` list: one entry per distinct (duty, window, transaction
    set), listing every aggregation key that gives exactly that set. -/
def mergeObligations (p : Parsed) (obls : List Obligation) : List (Obligation × List String) :=
  let sig := fun (o : Obligation) => (o.key.duty, o.key.window, o.txns.map (·.id))
  let step := fun (acc : Array (Obligation × List String)) (o : Obligation) =>
    let key := s!"{basisName o.key.basis}:{p.parties[o.key.party]!}"
    match acc.findIdx? (fun e => sig e.1 == sig o) with
    | some i => acc.modify i fun (e, ks) => (e, if ks.contains key then ks else key :: ks)
    | none => acc.push (o, [key])
  (obls.foldl step #[]).toList.map fun (o, ks) => (o, sortStrings ks)

def obligationJson (p : Parsed) (o : Obligation) (agg : List String) : Json :=
  let w := o.key.window
  let lo := windowLo p.cfg w
  let rd := receiptDay o.txns
  let dd := deadlineDay p.cfg o.key.duty rd
  Json.mkObj [
    ("id", s!"{dutyName o.key.duty}:{w}:{agg.head!}"),
    ("duty", dutyName o.key.duty),
    ("transaction_ids", idsJson p o.txns),
    ("total_cents", toJson o.total),
    ("window", Json.mkObj [("index", toJson w), ("start_minute", toJson lo),
                           ("end_minute", toJson (lo + windowLen))]),
    ("aggregation", toJson agg),
    ("single_transaction", toJson (o.txns.length == 1)),
    ("receipt_day", toJson rd), ("receipt_date", isoDate rd),
    ("deadline_day", toJson dd), ("deadline_date", isoDate dd),
    ("deadline_rule", deadlineRule o.key.duty),
    ("rule_ref", ruleRef o.key.duty)]

def directiveJson (p : Parsed) (t : Txn) : Json :=
  let rd := dayOf t.ts
  Json.mkObj [
    ("id", s!"IRAN_DIRECTIVE:{p.ids[t.id]!}"),
    ("duty", "IRAN_DIRECTIVE"),
    ("transaction_ids", idsJson p [t]),
    ("total_cents", toJson t.cents),
    ("window", Json.null),
    ("aggregation", toJson ([] : List String)),
    ("single_transaction", toJson true),
    ("receipt_day", toJson rd), ("receipt_date", isoDate rd),
    ("deadline_day", Json.null), ("deadline_date", Json.null),
    ("deadline_rule", "not modelled: the directive says to report all such transactions; form and timing need a human"),
    ("rule_ref", refIranAdvisory)]

def countryName : Option Country → String
  | some .ir => "Iran" | some .kp => "DPRK" | some .ru => "Russia" | none => "none"

def humanJson (p : Parsed) (i : HumanItem) : Json :=
  let (kind, reason, ref) := match i.kind with
    | .windowStraddle =>
      ("window_straddle",
       "same-party transactions of one report type totalling $10,000 or more within 24 hours, split across fixed windows so no single report covers them: possible structuring (an STR is a human judgement)",
       ref24h)
    | .directiveHighRisk =>
      ("directive_high_risk",
       s!"transaction from or bound for {countryName (i.txns.head!.directive)}: high-risk under a ministerial directive, enhanced due diligence needed",
       refDirectives)
    | .exemptionReliedOn =>
      ("exemption_relied_on",
       "left out of aggregation by an exception (financial entity or public body, or exempt beneficiary): confirm the exempt status",
       ref24h)
  Json.mkObj [("kind", kind), ("transaction_ids", idsJson p i.txns),
              ("total_cents", toJson (total i.txns)), ("reason", reason), ("rule_ref", ref)]

/-- Drop judgement items whose kind and transaction set repeat an earlier one. -/
def dedupItems (items : List HumanItem) : List HumanItem :=
  let sig := fun (i : HumanItem) => (i.kind, i.txns.map (·.id))
  (items.foldl (fun (acc : Array HumanItem) i =>
    if acc.any (fun e => sig e == sig i) then acc else acc.push i) #[]).toList

def run (p : Parsed) : Json :=
  let txs := p.txs.toList
  let obls := (mergeObligations p (obligations p.cfg txs)).map fun (o, agg) => obligationJson p o agg
  let dirs := (directiveObligations txs).map (directiveJson p)
  let human := (dedupItems (needsHuman p.cfg txs)).map (humanJson p)
  Json.mkObj [
    ("amlrules_version", version),
    ("obligations", Json.arr (obls ++ dirs).toArray),
    ("needs_human", Json.arr human.toArray),
    ("theorems", toJson theoremNames)]

def main : IO UInt32 := do
  let input ← (← IO.getStdin).readToEnd
  let fail := fun (msg : String) => do
    IO.println (Json.mkObj [("error", msg)]).compress
    pure (1 : UInt32)
  match Json.parse input with
  | .error e => fail s!"invalid JSON: {e}"
  | .ok j =>
    match parseInput j with
    | .error e => fail e
    | .ok p =>
      IO.println (run p).compress
      pure 0
