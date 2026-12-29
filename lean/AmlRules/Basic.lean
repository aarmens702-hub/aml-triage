/-
  AmlRules: the data model for FINTRAC transaction-reporting rules (docs/fintrac-rules.md).

  Core Lean only. Party and transaction ids are natural numbers here: the JSON front end
  (AmlRulesMain.lean) interns the input's string ids into numbers and maps them back on output.
  That keeps every concrete example decidable by `decide`.
-/

namespace AmlRules

/-- $10,000.00 in cents. "$10,000 or more" (LCTR, LVCTR, EFTR guidance). -/
def threshold : Nat := 1000000

/-- Minutes in the 24-hour window. "The period cannot exceed 24 hours." -/
def windowLen : Nat := 1440

inductive Kind where
  | cash | vc | eft | other
  deriving DecidableEq, Repr, Inhabited

/-- Countries with a ministerial directive in force (directives page, read 2026-12-28). -/
inductive Country where
  | ir | kp | ru
  deriving DecidableEq, Repr, Inhabited

/-- The three aggregation types of the 24-hour rule: same conductor, same third party
    ("on behalf of"), same beneficiary. -/
inductive Basis where
  | conductor | thirdParty | beneficiary
  deriving DecidableEq, Repr, Inhabited

def Basis.all : List Basis := [.conductor, .thirdParty, .beneficiary]

/-- The report types the checker can return. -/
inductive Duty where
  | lctr | lvctr | eftr
  deriving DecidableEq, Repr, Inhabited

structure Txn where
  /-- Index of the transaction in the input. -/
  id : Nat
  /-- Minutes since 1970-01-01 00:00, entity-local clock. -/
  ts : Nat
  /-- CAD cents, converted before Lean (trusted input). -/
  cents : Nat
  kind : Kind
  international : Bool := false
  eftIntermediary : Bool := false
  conductor : Nat
  onBehalfOf : Option Nat := none
  beneficiary : Nat
  /-- LCTR/LVCTR exception: received from a financial entity or public body. -/
  fromFinancialOrPublic : Bool := false
  /-- 24-hour-rule exception: the beneficiary is a public body, very large corporation or
      pension fund administrator. -/
  exemptBeneficiary : Bool := false
  directive : Option Country := none
  deriving DecidableEq, Repr, Inhabited

structure Config where
  /-- Minute of the day at which the entity's fixed window starts (taken mod 1440). -/
  windowStart : Nat := 0
  /-- Non-working days (days since 1970-01-01). -/
  holidays : List Nat := []
  weekendsNonWorking : Bool := true
  deriving DecidableEq, Repr, Inhabited

/-! ## Fixed 24-hour windows -/

/-- Offset of the window start within the day, always < 1440. -/
def Config.offset (cfg : Config) : Nat := cfg.windowStart % windowLen

/-- The index of the fixed window that contains minute `t`. Window `w` covers the minutes `t`
    with `w * 1440 ≤ t + 1440 - offset < (w + 1) * 1440`, i.e. from `w*1440 + offset - 1440`
    (inclusive) for 1440 minutes. -/
def windowOf (cfg : Config) (t : Nat) : Nat := (t + windowLen - cfg.offset) / windowLen

/-- First minute of window `w` (for `w ≥ 1`; window 0 starts at minute 0). -/
def windowLo (cfg : Config) (w : Nat) : Nat := w * windowLen + cfg.offset - windowLen

/-- Day number of minute `t`. -/
def dayOf (t : Nat) : Nat := t / windowLen

/-! ## Which duty a transaction can give -/

/-- The report type a transaction is subject to, if any. Cash gives LCTR, virtual currency
    gives LVCTR, an international EFT that the entity initiates or finally receives gives EFTR. -/
def dutyOf (t : Txn) : Option Duty :=
  match t.kind with
  | .cash => some .lctr
  | .vc => some .lvctr
  | .eft => if t.international && !t.eftIntermediary then some .eftr else none
  | .other => none

/-- Whether a transaction is counted at all. Cash and VC from a financial entity or public
    body are excepted. An exempt-beneficiary amount under $10,000 is not aggregated, but an
    amount of $10,000 or more on its own still counts ("does not apply to any individual amount
    of $10,000 or more"). -/
def counts (t : Txn) : Bool :=
  let feException := match t.kind with
    | .cash | .vc => t.fromFinancialOrPublic
    | _ => false
  !feException && (!t.exemptBeneficiary || decide (threshold ≤ t.cents))

/-- The party a transaction is keyed on under one aggregation type. -/
def keyOf (t : Txn) : Basis → Option Nat
  | .conductor => some t.conductor
  | .thirdParty => t.onBehalfOf
  | .beneficiary => some t.beneficiary

/-- An aggregation group: one duty, one fixed window, one aggregation type, one party. -/
structure Key where
  duty : Duty
  window : Nat
  basis : Basis
  party : Nat
  deriving DecidableEq, Repr, Inhabited

/-- The groups a transaction belongs to (empty if it gives no duty or is not counted). -/
def keysOf (cfg : Config) (t : Txn) : List Key :=
  match dutyOf t with
  | none => []
  | some d =>
    if counts t then
      Basis.all.filterMap fun b => (keyOf t b).map fun p => ⟨d, windowOf cfg t.ts, b, p⟩
    else []

def total (l : List Txn) : Nat := (l.map (·.cents)).sum

end AmlRules
