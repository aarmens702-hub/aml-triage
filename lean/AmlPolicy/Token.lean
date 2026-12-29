/-
  An abstract model of capability-token attenuation (core/identity.py), and how it combines
  with the Cedar table (Generated.lean) into the gateway's effective permission.

  The model: a capability is a set of tools, a set of accounts and a read-only flag. A hop
  intersects the tools and accounts with a narrowing set and can only turn read-only on.
  This is what `identity.attenuate` and Biscuit's append-only blocks are meant to implement;
  the proofs are about the model, not about the Python or Biscuit code.
-/
import AmlPolicy.Theorems

namespace AmlPolicy.Token

open AmlPolicy

variable {T A : Type}

/-- A capability: which tools and accounts it grants, and whether it is read-only. Sets are
    predicates (`T → Bool`), so the tool and account types are arbitrary. -/
structure Cap (T A : Type) where
  tools : T → Bool
  accounts : A → Bool
  readOnly : Bool

/-- One hand-off: the narrower scope the delegator asks for. -/
structure Hop (T A : Type) where
  tools : T → Bool
  accounts : A → Bool
  readOnly : Bool

/-- A hop: intersect tools and accounts with the hop's sets; read-only can only switch on. -/
def attenuate (c : Cap T A) (h : Hop T A) : Cap T A where
  tools t := c.tools t && h.tools t
  accounts a := c.accounts a && h.accounts a
  readOnly := c.readOnly || h.readOnly

/-- The capability after a chain of hops, root first. -/
def delegate (root : Cap T A) (hops : List (Hop T A)) : Cap T A :=
  hops.foldl attenuate root

theorem delegate_nil (root : Cap T A) : delegate root [] = root := rfl

theorem delegate_cons (root : Cap T A) (h : Hop T A) (hs : List (Hop T A)) :
    delegate root (h :: hs) = delegate (attenuate root h) hs := rfl

/-- Chains compose: delegating along `hs₁ ++ hs₂` is delegating along `hs₂` from the token
    `hs₁` produced. So every theorem below also holds between any two points of a chain. -/
theorem delegate_append (root : Cap T A) (hs₁ hs₂ : List (Hop T A)) :
    delegate root (hs₁ ++ hs₂) = delegate (delegate root hs₁) hs₂ := by
  simp [delegate, List.foldl_append]

/-! ### One hop never widens -/

theorem attenuate_tools (c : Cap T A) (h : Hop T A) (t : T) :
    (attenuate c h).tools t = true → c.tools t = true := by
  simp [attenuate]; intro h1 _; exact h1

theorem attenuate_accounts (c : Cap T A) (h : Hop T A) (a : A) :
    (attenuate c h).accounts a = true → c.accounts a = true := by
  simp [attenuate]; intro h1 _; exact h1

theorem attenuate_readOnly (c : Cap T A) (h : Hop T A) :
    c.readOnly = true → (attenuate c h).readOnly = true := by
  simp [attenuate]; intro h1; simp [h1]

/-! ### Any chain of hops never grants a tool or account the root did not have -/

theorem delegate_tools_subset (root : Cap T A) (hops : List (Hop T A)) (t : T) :
    (delegate root hops).tools t = true → root.tools t = true := by
  induction hops generalizing root with
  | nil => exact id
  | cons h hs ih => exact fun hd => attenuate_tools root h t (ih (attenuate root h) hd)

theorem delegate_accounts_subset (root : Cap T A) (hops : List (Hop T A)) (a : A) :
    (delegate root hops).accounts a = true → root.accounts a = true := by
  induction hops generalizing root with
  | nil => exact id
  | cons h hs ih => exact fun hd => attenuate_accounts root h a (ih (attenuate root h) hd)

/-- Read-only is sticky: once the root is read-only, every token below it is. -/
theorem delegate_readOnly_sticky (root : Cap T A) (hops : List (Hop T A)) :
    root.readOnly = true → (delegate root hops).readOnly = true := by
  induction hops generalizing root with
  | nil => exact id
  | cons h hs ih => exact fun hr => ih (attenuate root h) (attenuate_readOnly root h hr)

/-- If any hop in the chain asks for read-only, the final token is read-only. -/
theorem delegate_readOnly_of_mem (root : Cap T A) (hops : List (Hop T A)) (h : Hop T A) :
    h ∈ hops → h.readOnly = true → (delegate root hops).readOnly = true := by
  intro hm hr
  obtain ⟨pre, post, rfl⟩ := List.append_of_mem hm
  rw [delegate_append, delegate_cons]
  apply delegate_readOnly_sticky
  simp [attenuate, hr]

/-! ### Effective permission = token ∩ Cedar

The gateway allows a call only if the token grants the tool (identity.verify) and Cedar
permits it. Cedar's context comes from the token: `readOnlyToken` is the token's flag, and the
case's account set is the token's accounts intersected with the case accounts (`--case-accounts`),
so `accountsInCase` holds iff every account the call names is in both. A tool with no account
arguments names no accounts. -/

/-- The context the gateway builds for a call. `env` is what it reads besides the token and
    the arguments: its session's taint and the case facts from the signed case_facts.json
    (core/gateway.py). Neither comes from the model; the Python glue that computes them is
    tested, not proved, so `env` is arbitrary here. -/
def ctxOf (cap : Cap Tool A) (caseAccts : A → Bool) (t : Tool) (named : List A) (pii : Bool)
    (env : EnvCtx) : Ctx where
  call :=
    { argsContainPii := pii
      accountsInCase := (if t.touchesAccount then named else []).all
        fun a => cap.accounts a && caseAccts a
      readOnlyToken := cap.readOnly }
  env := env

/-- The gateway's decision in the model. `r` is the role signed into the token. -/
def effective (cap : Cap Tool A) (r : Role) (caseAccts : A → Bool) (t : Tool) (named : List A)
    (pii : Bool) (env : EnvCtx) : Bool :=
  cap.tools t && permitted r t (ctxOf cap caseAccts t named pii env)

/-- Effective permission is exactly the token's tools intersected with Cedar's decision. -/
theorem effective_eq (cap : Cap Tool A) r caseAccts t (named : List A) pii env :
    effective cap r caseAccts t named pii env = true ↔
      cap.tools t = true ∧ permitted r t (ctxOf cap caseAccts t named pii env) = true := by
  simp [effective]

/-- The generated role permits never exceed the token's tools. -/
theorem effective_le_token (cap : Cap Tool A) r caseAccts t (named : List A) pii env :
    effective cap r caseAccts t named pii env = true → cap.tools t = true :=
  fun h => ((effective_eq cap r caseAccts t named pii env).mp h).1

/-- ... nor the role's table: a token that grants more tools than the role needs gives the
    agent only the role's tools. -/
theorem effective_le_role (cap : Cap Tool A) r caseAccts t (named : List A) pii env :
    effective cap r caseAccts t named pii env = true → t ∈ intended r := by
  intro h
  exact (least_privilege r t).mp ⟨_, ((effective_eq cap r caseAccts t named pii env).mp h).2⟩

/-- An allowed account-touching call names only accounts that are in the token and the case. -/
theorem effective_accounts (cap : Cap Tool A) r caseAccts t (named : List A) pii env :
    effective cap r caseAccts t named pii env = true → t.touchesAccount = true →
      ∀ a ∈ named, cap.accounts a = true ∧ caseAccts a = true := by
  intro h ht a ha
  have hp := ((effective_eq cap r caseAccts t named pii env).mp h).2
  have hin : (ctxOf cap caseAccts t named pii env).accountsInCase = true := by
    cases hc : (ctxOf cap caseAccts t named pii env).accountsInCase with
    | true => rfl
    | false => rw [case_scope r t _ ht hc] at hp; exact absurd hp (by decide)
  simp only [Ctx.accountsInCase, ctxOf, ht, ite_true, List.all_eq_true, Bool.and_eq_true] at hin
  exact hin a ha

/-- A read-only token allows read actions only. -/
theorem effective_read_only (cap : Cap Tool A) r caseAccts t (named : List A) pii env :
    cap.readOnly = true → effective cap r caseAccts t named pii env = true → t.action = .read := by
  intro hro h
  exact read_only_token r t _ hro ((effective_eq cap r caseAccts t named pii env).mp h).2

/-! ### Delegation chains end to end -/

/-- Whatever role a delegator names, and however long the chain, the agent at the end can use
    only tools that are in the root token and in that role's table. -/
theorem chain_tools (root : Cap Tool A) (hops : List (Hop Tool A)) r caseAccts t
    (named : List A) pii env :
    effective (delegate root hops) r caseAccts t named pii env = true →
      root.tools t = true ∧ t ∈ intended r := fun h =>
  ⟨delegate_tools_subset root hops t (effective_le_token _ r caseAccts t named pii env h),
   effective_le_role _ r caseAccts t named pii env h⟩

/-- ... and every account it can name is in the root token and in the case. -/
theorem chain_accounts (root : Cap Tool A) (hops : List (Hop Tool A)) r caseAccts t
    (named : List A) pii env :
    effective (delegate root hops) r caseAccts t named pii env = true → t.touchesAccount = true →
      ∀ a ∈ named, root.accounts a = true ∧ caseAccts a = true := by
  intro h ht a ha
  obtain ⟨h1, h2⟩ := effective_accounts _ r caseAccts t named pii env h ht a ha
  exact ⟨delegate_accounts_subset root hops a h1, h2⟩

/-- Once any hop makes the chain read-only, the agents below it can only read. -/
theorem chain_read_only (root : Cap Tool A) (hops : List (Hop Tool A)) (hop : Hop Tool A) r
    caseAccts t (named : List A) pii env :
    hop ∈ hops → hop.readOnly = true →
      effective (delegate root hops) r caseAccts t named pii env = true → t.action = .read :=
  fun hm hr => effective_read_only _ r caseAccts t named pii env
    (delegate_readOnly_of_mem root hops hop hm hr)

/-- No chain, role or context ever reaches a decision tool (close, file, send). The only
    other action is the low-priority recommendation, which still sends the case to a person. -/
theorem chain_draft_only (root : Cap Tool A) (hops : List (Hop Tool A)) r caseAccts t
    (named : List A) pii env :
    effective (delegate root hops) r caseAccts t named pii env = true →
      t.action = .read ∨ t.action = .write_draft ∨ t.action = .recommend_low_priority :=
  fun h => draft_only_actions r t _ ((effective_eq _ r caseAccts t named pii env).mp h).2

/-- Whatever the chain, a tainted session reaches no external tool and writes no memory that
    outlives the case. -/
theorem chain_tainted (root : Cap Tool A) (hops : List (Hop Tool A)) r caseAccts t
    (named : List A) pii env :
    env.sessionTainted = true → effective (delegate root hops) r caseAccts t named pii env = true →
      t.isExternal = false ∧ t ∉ trustedMemoryWrites := by
  intro ht h
  have hp := ((effective_eq _ r caseAccts t named pii env).mp h).2
  exact tainted_permits r t _ ht hp

/-- Whatever the chain, a low-priority recommendation gets through only on a clear case, from
    an untainted session. -/
theorem chain_low_priority (root : Cap Tool A) (hops : List (Hop Tool A)) r caseAccts
    (named : List A) pii env :
    effective (delegate root hops) r caseAccts .recommend_low_priority named pii env = true →
      r = .case_lead ∧ env.dutiesChecked = true ∧ env.hasOpenDuties = false ∧
        env.hasNeedsHuman = false ∧ env.triageTop = false ∧ env.sessionTainted = false := by
  intro h
  have hp := ((effective_eq _ r caseAccts .recommend_low_priority named pii env).mp h).2
  exact low_priority_requires_clear_case r _ hp

end AmlPolicy.Token
