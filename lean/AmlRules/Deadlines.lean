/-
  Reporting deadlines with a working-day calendar.

  LCTR: "within 15 calendar days after the day on which you receive the cash".
  LVCTR: "5 working days after the day on which you receive the amount".
  EFTR: "within 5 business days" (taken as working days under the same calendar).
-/
import AmlRules.Basic

namespace AmlRules

/-- 1970-01-01 was a Thursday. With Sunday = 0, weekday of day `d` is `(d + 4) % 7`. -/
def weekday (d : Nat) : Nat := (d + 4) % 7

def Config.isWorking (cfg : Config) (d : Nat) : Bool :=
  !(cfg.weekendsNonWorking && (weekday d == 0 || weekday d == 6)) && !(cfg.holidays.contains d)

/-- How far the search for the next working day looks. A calendar with no working day in
    400 consecutive days is not a real calendar; the search then returns the day after the
    limit (theorem `nextWorking_working_or_limit` says exactly this). -/
def searchLimit : Nat := 400

/-- The first working day after `d`, searching at most `fuel` days. -/
def nextWorkingAux (w : Nat → Bool) : Nat → Nat → Nat
  | 0, d => d + 1
  | f + 1, d => if w (d + 1) then d + 1 else nextWorkingAux w f (d + 1)

def nextWorking (w : Nat → Bool) (d : Nat) : Nat := nextWorkingAux w searchLimit d

/-- The `n`-th working day after `d`. -/
def addWorking (w : Nat → Bool) : Nat → Nat → Nat
  | 0, d => d
  | n + 1, d => nextWorking w (addWorking w n d)

def deadlineDay (cfg : Config) : Duty → Nat → Nat
  | .lctr, d => d + 15
  | .lvctr, d => addWorking cfg.isWorking 5 d
  | .eftr, d => addWorking cfg.isWorking 5 d

end AmlRules
