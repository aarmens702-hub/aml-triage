/-
  The reporting rules: LCTR, LVCTR, EFTR under the fixed-window 24-hour rule, the Iran
  directive, and the judgement items returned as `needs_human`.
-/
import AmlRules.Basic

namespace AmlRules

/-! ## Threshold reports (LCTR, LVCTR, EFTR) -/

/-- Whether a transaction is in the group `k`. -/
def inGroup (cfg : Config) (k : Key) (t : Txn) : Bool := decide (k ∈ keysOf cfg t)

/-- The transactions of `txs` in group `k`, in input order. -/
def group (cfg : Config) (txs : List Txn) (k : Key) : List Txn := txs.filter (inGroup cfg k)

structure Obligation where
  key : Key
  txns : List Txn
  total : Nat
  deriving DecidableEq, Repr, Inhabited

/-- Every group that some transaction belongs to, as an obligation when its total is
    $10,000 or more. A group can appear more than once here (once per member transaction);
    the JSON front end merges identical ones. All theorems are about this function. -/
def obligations (cfg : Config) (txs : List Txn) : List Obligation :=
  (txs.flatMap (keysOf cfg)).filterMap fun k =>
    let g := group cfg txs k
    if threshold ≤ total g then some ⟨k, g, total g⟩ else none

/-- A transaction is covered when some obligation's transaction list contains it. -/
def Covered (cfg : Config) (txs : List Txn) (x : Txn) : Prop :=
  ∃ o ∈ obligations cfg txs, x ∈ o.txns

/-- Covered by an obligation of a given duty. -/
def CoveredBy (cfg : Config) (txs : List Txn) (d : Duty) (x : Txn) : Prop :=
  ∃ o ∈ obligations cfg txs, o.key.duty = d ∧ x ∈ o.txns

/-! ## The sliding reading of "consecutive 24-hour window" (for theorem 7) -/

/-- Under a sliding reading, a group is any 1440-minute interval starting at any minute `s`. -/
def inSliding (d : Duty) (b : Basis) (p : Nat) (s : Nat) (t : Txn) : Bool :=
  dutyOf t == some d && counts t && keyOf t b == some p && decide (s ≤ t.ts) &&
    decide (t.ts < s + windowLen)

def SlidingCovered (txs : List Txn) (x : Txn) : Prop :=
  ∃ d b p s, inSliding d b p s x = true ∧ x ∈ txs ∧
    threshold ≤ total (txs.filter (inSliding d b p s))

/-! ## Iran directive: every transaction from or bound for Iran is reported, at any amount -/

def isIran (t : Txn) : Bool := t.directive == some .ir

def directiveObligations (txs : List Txn) : List Txn := txs.filter isIran

/-! ## Judgement items (`needs_human`), never verdicts -/

inductive HumanKind where
  | windowStraddle | directiveHighRisk | exemptionReliedOn
  deriving DecidableEq, Repr, Inhabited

structure HumanItem where
  kind : HumanKind
  txns : List Txn
  deriving DecidableEq, Repr, Inhabited

/-- Whether the transactions of `g` fall in more than one fixed window. -/
def spansWindows (cfg : Config) : List Txn → Bool
  | [] => false
  | t :: rest => rest.any fun u => windowOf cfg u.ts != windowOf cfg t.ts

/-- Straddle items: for every counted transaction `t` and every aggregation key of it, the
    same-duty, same-party transactions in the 1440 minutes starting at `t` total $10,000 or
    more but fall in more than one fixed window. -/
def straddles (cfg : Config) (txs : List Txn) : List HumanItem :=
  txs.flatMap fun t =>
    match dutyOf t with
    | none => []
    | some d =>
      if counts t then
        Basis.all.filterMap fun b =>
          match keyOf t b with
          | none => none
          | some p =>
            let g := txs.filter (inSliding d b p t.ts)
            if threshold ≤ total g && spansWindows cfg g then
              some ⟨.windowStraddle, g⟩ else none
      else []

def directiveItems (txs : List Txn) : List HumanItem :=
  (txs.filter fun t => t.directive.isSome).map fun t => ⟨.directiveHighRisk, [t]⟩

/-- A transaction of a reportable kind that the exceptions took out of aggregation. -/
def exemptionItems (txs : List Txn) : List HumanItem :=
  (txs.filter fun t => (dutyOf t).isSome && !counts t).map fun t => ⟨.exemptionReliedOn, [t]⟩

def needsHuman (cfg : Config) (txs : List Txn) : List HumanItem :=
  straddles cfg txs ++ directiveItems txs ++ exemptionItems txs

end AmlRules
