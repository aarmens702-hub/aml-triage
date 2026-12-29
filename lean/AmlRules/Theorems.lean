/-
  Theorems about the FINTRAC reporting rules (docs/fintrac-rules.md, "Theorem status").
  Numbering follows docs/research/memory-and-lean-policies.md, B3.

  No `sorry`, no `native_decide`. Concrete examples are closed by `decide`; the general
  statements (completeness, soundness, monotonicity, order independence) by induction and
  list lemmas from core.
-/
import AmlRules.Rules
import AmlRules.Deadlines

namespace AmlRules

/-! ## Basic lemmas -/

theorem offset_lt (cfg : Config) : cfg.offset < 1440 := Nat.mod_lt _ (by decide)

theorem mem_keysOf {cfg : Config} {x : Txn} {k : Key} :
    k ∈ keysOf cfg x ↔
      dutyOf x = some k.duty ∧ counts x = true ∧ windowOf cfg x.ts = k.window ∧
        keyOf x k.basis = some k.party := by
  obtain ⟨kd, kw, kb, kp⟩ := k
  unfold keysOf
  cases hd : dutyOf x with
  | none => simp
  | some d =>
    cases hc : counts x with
    | false => simp
    | true =>
      simp only [ite_true, Option.some.injEq]
      cases kb <;> cases ho : x.onBehalfOf <;>
        simp [Basis.all, List.filterMap, keyOf, ho]
      all_goals (constructor <;> (rintro ⟨h1, h2, h3⟩; exact ⟨h1.symm, h2.symm, h3.symm⟩))

theorem mem_group {cfg : Config} {txs : List Txn} {k : Key} {x : Txn} :
    x ∈ group cfg txs k ↔ x ∈ txs ∧ k ∈ keysOf cfg x := by
  simp [group, inGroup, List.mem_filter]

theorem mem_obligations {cfg : Config} {txs : List Txn} {o : Obligation} :
    o ∈ obligations cfg txs ↔
      ∃ k ∈ txs.flatMap (keysOf cfg),
        o = ⟨k, group cfg txs k, total (group cfg txs k)⟩ ∧ threshold ≤ total (group cfg txs k) := by
  unfold obligations
  simp only [List.mem_filterMap]
  constructor
  · rintro ⟨k, hk, h⟩
    by_cases ht : threshold ≤ total (group cfg txs k)
    · simp only [ht, ite_true, Option.some.injEq] at h
      exact ⟨k, hk, h.symm, ht⟩
    · simp [ht] at h
  · rintro ⟨k, hk, rfl, ht⟩
    exact ⟨k, hk, by simp [ht]⟩

/-- The characterization every general theorem uses: a transaction is covered exactly when it
    is in the input and one of its groups totals $10,000 or more. -/
theorem covered_iff {cfg : Config} {txs : List Txn} {x : Txn} :
    Covered cfg txs x ↔
      x ∈ txs ∧ ∃ k ∈ keysOf cfg x, threshold ≤ total (group cfg txs k) := by
  constructor
  · rintro ⟨o, ho, hx⟩
    obtain ⟨k, _, rfl, ht⟩ := mem_obligations.mp ho
    obtain ⟨hxt, hk⟩ := mem_group.mp hx
    exact ⟨hxt, k, hk, ht⟩
  · rintro ⟨hx, k, hk, ht⟩
    refine ⟨⟨k, group cfg txs k, total (group cfg txs k)⟩, ?_, ?_⟩
    · exact mem_obligations.mpr ⟨k, List.mem_flatMap.mpr ⟨x, hx, hk⟩, rfl, ht⟩
    · exact mem_group.mpr ⟨hx, hk⟩

theorem coveredBy_iff {cfg : Config} {txs : List Txn} {d : Duty} {x : Txn} :
    CoveredBy cfg txs d x ↔
      x ∈ txs ∧ ∃ k ∈ keysOf cfg x, k.duty = d ∧ threshold ≤ total (group cfg txs k) := by
  constructor
  · rintro ⟨o, ho, hd, hx⟩
    obtain ⟨k, _, rfl, ht⟩ := mem_obligations.mp ho
    obtain ⟨hxt, hk⟩ := mem_group.mp hx
    exact ⟨hxt, k, hk, hd, ht⟩
  · rintro ⟨hx, k, hk, hd, ht⟩
    refine ⟨⟨k, group cfg txs k, total (group cfg txs k)⟩, ?_, hd, ?_⟩
    · exact mem_obligations.mpr ⟨k, List.mem_flatMap.mpr ⟨x, hx, hk⟩, rfl, ht⟩
    · exact mem_group.mpr ⟨hx, hk⟩

theorem total_cons (t : Txn) (l : List Txn) : total (t :: l) = t.cents + total l := by
  simp [total]

theorem total_append (l₁ l₂ : List Txn) : total (l₁ ++ l₂) = total l₁ + total l₂ := by
  simp [total, List.sum_append]

theorem total_sublist {l₁ l₂ : List Txn} (h : l₁.Sublist l₂) : total l₁ ≤ total l₂ := by
  induction h with
  | slnil => exact Nat.le_refl _
  | cons a _ ih => rw [total_cons]; omega
  | cons_cons a _ ih => rw [total_cons, total_cons]; omega

theorem total_perm {l₁ l₂ : List Txn} (h : l₁.Perm l₂) : total l₁ = total l₂ :=
  List.Perm.sum_nat (h.map _)

theorem filter_sublist_filter_of_imp {p q : Txn → Bool} :
    ∀ (l : List Txn), (∀ x ∈ l, p x = true → q x = true) → (l.filter p).Sublist (l.filter q)
  | [], _ => List.Sublist.slnil
  | a :: l, h => by
    have ih := filter_sublist_filter_of_imp l (fun x hx => h x (List.mem_cons_of_mem a hx))
    by_cases hp : p a = true
    · have hq : q a = true := h a List.mem_cons_self hp
      simp only [List.filter_cons, hp, hq, ite_true]
      exact ih.cons_cons a
    · simp only [List.filter_cons, hp]
      by_cases hq : q a = true
      · simp only [hq, ite_true]; exact ih.cons a
      · simp only [hq]; exact ih

/-! ## Theorem 1. Window partition -/

/-- Minute `t` is in window `w` (in the shifted coordinate `t + 1440 - offset`). -/
def InWindow (cfg : Config) (w t : Nat) : Prop :=
  w * 1440 ≤ t + 1440 - cfg.offset ∧ t + 1440 - cfg.offset < (w + 1) * 1440

/-- Every minute is in exactly one window: the one `windowOf` names. -/
theorem window_unique (cfg : Config) (w t : Nat) : InWindow cfg w t ↔ windowOf cfg t = w := by
  have := offset_lt cfg
  unfold InWindow windowOf windowLen
  constructor
  · rintro ⟨h1, h2⟩
    rw [Nat.add_mul, Nat.one_mul] at h2
    omega
  · intro h; subst h
    rw [Nat.add_mul, Nat.one_mul]
    omega

/-- For windows after the first, window `w` is the 1440 minutes from `windowLo cfg w`. -/
theorem window_span (cfg : Config) (w t : Nat) (hw : 1 ≤ w) :
    windowOf cfg t = w ↔ windowLo cfg w ≤ t ∧ t < windowLo cfg w + 1440 := by
  have := offset_lt cfg
  unfold windowOf windowLo windowLen
  omega

/-- The window containing `t` starts at `windowLo` (or at minute 0 for window 0) and lasts at
    most 1440 minutes. -/
theorem window_contains (cfg : Config) (t : Nat) :
    windowLo cfg (windowOf cfg t) ≤ t ∧ t < windowLo cfg (windowOf cfg t) + 1440 := by
  have := offset_lt cfg
  unfold windowOf windowLo windowLen
  omega

/-- Two minutes in the same window are less than 24 hours apart. -/
theorem window_lt_day (cfg : Config) {t t' : Nat} (h : windowOf cfg t = windowOf cfg t')
    (hle : t ≤ t') : t' - t < 1440 := by
  have := offset_lt cfg
  unfold windowOf windowLen at h
  omega

/-- 24 hours later is always the next window. -/
theorem window_succ (cfg : Config) (t : Nat) : windowOf cfg (t + 1440) = windowOf cfg t + 1 := by
  have := offset_lt cfg
  unfold windowOf windowLen
  omega

/-- The window boundary is where the entity says: with a 9:00 start, 8:59 and 9:00 on the same
    day are in different windows, and 9:00 to 8:59 the next day is one window. -/
example : windowOf ⟨540, [], true⟩ (20454 * 1440 + 539) + 1 = windowOf ⟨540, [], true⟩ (20454 * 1440 + 540) ∧
    windowOf ⟨540, [], true⟩ (20454 * 1440 + 540) = windowOf ⟨540, [], true⟩ (20455 * 1440 + 539) := by
  decide

/-! ## Theorem 3. Soundness: every report is justified -/

theorem obligation_sound {cfg : Config} {txs : List Txn} {o : Obligation}
    (ho : o ∈ obligations cfg txs) :
    threshold ≤ o.total ∧ o.total = total o.txns ∧
      ∀ x ∈ o.txns, x ∈ txs ∧ dutyOf x = some o.key.duty ∧ counts x = true ∧
        windowOf cfg x.ts = o.key.window ∧ keyOf x o.key.basis = some o.key.party := by
  obtain ⟨k, _, rfl, ht⟩ := mem_obligations.mp ho
  refine ⟨ht, rfl, fun x hx => ?_⟩
  obtain ⟨hxt, hk⟩ := mem_group.mp hx
  exact ⟨hxt, mem_keysOf.mp hk⟩

/-- Every obligation is nonempty. -/
theorem obligation_nonempty {cfg : Config} {txs : List Txn} {o : Obligation}
    (ho : o ∈ obligations cfg txs) : o.txns ≠ [] := by
  obtain ⟨h1, h2, _⟩ := obligation_sound ho
  intro h; rw [h2, h] at h1; simp [total, threshold] at h1

/-! ## Theorem 2. Completeness: never misses a reportable set -/

/-- Any sub-collection `S` of the input whose members all share one group (same duty, window,
    aggregation type and party, none excepted) and that totals $10,000 or more is entirely
    inside one obligation of that group. -/
theorem complete {cfg : Config} {txs S : List Txn} {k : Key} (hS : S.Sublist txs)
    (hk : ∀ x ∈ S, k ∈ keysOf cfg x) (ht : threshold ≤ total S) :
    ∃ o ∈ obligations cfg txs, o.key = k ∧ ∀ x ∈ S, x ∈ o.txns := by
  have hsub : S.Sublist (group cfg txs k) := by
    have h1 := hS.filter (inGroup cfg k)
    have h2 : S.filter (inGroup cfg k) = S :=
      List.filter_eq_self.mpr (fun x hx => by simp [inGroup, hk x hx])
    rw [h2] at h1; exact h1
  have hgt := Nat.le_trans ht (total_sublist hsub)
  have hne : S ≠ [] := by intro h; rw [h] at ht; simp [total, threshold] at ht
  obtain ⟨y, hy⟩ := List.exists_mem_of_ne_nil S hne
  refine ⟨⟨k, group cfg txs k, total (group cfg txs k)⟩, ?_, rfl, fun x hx => hsub.subset hx⟩
  exact mem_obligations.mpr
    ⟨k, List.mem_flatMap.mpr ⟨y, hS.subset hy, hk y hy⟩, rfl, hgt⟩

/-- Theorem 2 with the conditions spelled out field by field. -/
theorem complete' {cfg : Config} {txs S : List Txn} {d : Duty} {w : Nat} {b : Basis} {p : Nat}
    (hS : S.Sublist txs)
    (hx : ∀ x ∈ S, dutyOf x = some d ∧ counts x = true ∧ windowOf cfg x.ts = w ∧
      keyOf x b = some p)
    (ht : threshold ≤ total S) :
    ∃ o ∈ obligations cfg txs, o.key.duty = d ∧ o.key.window = w ∧ ∀ x ∈ S, x ∈ o.txns := by
  obtain ⟨o, ho, hk, hS'⟩ := complete (k := ⟨d, w, b, p⟩) hS (fun x h => mem_keysOf.mpr (hx x h)) ht
  exact ⟨o, ho, by rw [hk], by rw [hk], hS'⟩

/-! ## Theorem 4. The $10,000.00 boundary -/

/-- A single counted transaction of $10,000 or more is always reported. -/
theorem single_reportable {cfg : Config} {txs : List Txn} {t : Txn} {d : Duty}
    (ht : t ∈ txs) (hd : dutyOf t = some d) (hc : counts t = true) (hge : threshold ≤ t.cents) :
    CoveredBy cfg txs d t := by
  obtain ⟨o, ho, hk, hS⟩ := complete (txs := txs) (S := [t])
    (k := ⟨d, windowOf cfg t.ts, .conductor, t.conductor⟩)
    (List.singleton_sublist.mpr ht)
    (fun x hx => by
      rw [List.mem_singleton] at hx; subst hx
      exact mem_keysOf.mpr ⟨hd, hc, rfl, rfl⟩)
    (by simpa [total] using hge)
  exact ⟨o, ho, by rw [hk], hS t List.mem_cons_self⟩

/-- Exactly $10,000.00 is reportable ("or more"). -/
theorem boundary_exact {cfg : Config} {txs : List Txn} {t : Txn} {d : Duty}
    (ht : t ∈ txs) (hd : dutyOf t = some d) (hc : counts t = true) (h : t.cents = 1000000) :
    CoveredBy cfg txs d t :=
  single_reportable ht hd hc (by simp [threshold, h])

/-- $9,999.99 alone is not reportable: one transaction under $10,000 gives no obligation. -/
theorem boundary_below {cfg : Config} {t : Txn} (h : t.cents < threshold) :
    obligations cfg [t] = [] := by
  apply List.eq_nil_iff_forall_not_mem.mpr
  intro o ho
  obtain ⟨hge, htot, hall⟩ := obligation_sound ho
  have hsub : o.txns.Sublist [t] := by
    obtain ⟨k, _, rfl, _⟩ := mem_obligations.mp ho
    exact List.filter_sublist
  have := total_sublist hsub
  rw [show total [t] = t.cents by simp [total]] at this
  omega

theorem boundary_9999_99 {cfg : Config} {t : Txn} (h : t.cents = 999999) :
    obligations cfg [t] = [] := boundary_below (by simp [threshold, h])

/-- A concrete cash deposit of exactly $10,000.00 and one of $9,999.99. -/
def cashAt (id ts cents party : Nat) : Txn :=
  { id, ts, cents, kind := .cash, conductor := party, beneficiary := 100 + party }

example : (obligations {} [cashAt 0 29454300 1000000 1]).length = 2 ∧
    obligations {} [cashAt 0 29454300 999999 1] = [] := by decide

/-! ## Theorem 5. Monotonicity: more transactions never remove coverage -/

theorem group_sublist {cfg : Config} {txs txs' : List Txn} (k : Key) (h : txs.Sublist txs') :
    (group cfg txs k).Sublist (group cfg txs' k) := h.filter _

/-- Coverage only grows when the input grows (any super-list: appended, prepended, interleaved). -/
theorem covered_mono {cfg : Config} {txs txs' : List Txn} {x : Txn} (h : txs.Sublist txs')
    (hc : Covered cfg txs x) : Covered cfg txs' x := by
  obtain ⟨hx, k, hk, ht⟩ := covered_iff.mp hc
  exact covered_iff.mpr ⟨h.subset hx, k, hk, Nat.le_trans ht (total_sublist (group_sublist k h))⟩

theorem coveredBy_mono {cfg : Config} {txs txs' : List Txn} {d : Duty} {x : Txn}
    (h : txs.Sublist txs') (hc : CoveredBy cfg txs d x) : CoveredBy cfg txs' d x := by
  obtain ⟨hx, k, hk, hd, ht⟩ := coveredBy_iff.mp hc
  exact coveredBy_iff.mpr
    ⟨h.subset hx, k, hk, hd, Nat.le_trans ht (total_sublist (group_sublist k h))⟩

theorem covered_append {cfg : Config} {txs more : List Txn} {x : Txn}
    (hc : Covered cfg txs x) : Covered cfg (txs ++ more) x :=
  covered_mono (List.sublist_append_left txs more) hc

/-! ## Theorem 6. Order independence -/

theorem group_total_perm {cfg : Config} {txs txs' : List Txn} (k : Key) (h : txs.Perm txs') :
    total (group cfg txs k) = total (group cfg txs' k) :=
  total_perm (h.filter _)

/-- Permuting the input never changes which transactions are covered, per duty. -/
theorem coveredBy_perm {cfg : Config} {txs txs' : List Txn} {d : Duty} {x : Txn}
    (h : txs.Perm txs') : CoveredBy cfg txs d x ↔ CoveredBy cfg txs' d x := by
  rw [coveredBy_iff, coveredBy_iff, h.mem_iff]
  constructor
  · rintro ⟨hx, k, hk, hd, ht⟩; exact ⟨hx, k, hk, hd, by rwa [← group_total_perm k h]⟩
  · rintro ⟨hx, k, hk, hd, ht⟩; exact ⟨hx, k, hk, hd, by rwa [group_total_perm k h]⟩

theorem covered_perm {cfg : Config} {txs txs' : List Txn} {x : Txn}
    (h : txs.Perm txs') : Covered cfg txs x ↔ Covered cfg txs' x := by
  rw [covered_iff, covered_iff, h.mem_iff]
  constructor
  · rintro ⟨hx, k, hk, ht⟩; exact ⟨hx, k, hk, by rwa [← group_total_perm k h]⟩
  · rintro ⟨hx, k, hk, ht⟩; exact ⟨hx, k, hk, by rwa [group_total_perm k h]⟩

/-- Stronger: every obligation's group, as a multiset with its total, is the same after a
    permutation (only the order of transactions inside it can change). -/
theorem obligations_perm {cfg : Config} {txs txs' : List Txn} (h : txs.Perm txs')
    {o : Obligation} (ho : o ∈ obligations cfg txs) :
    ∃ o' ∈ obligations cfg txs', o'.key = o.key ∧ o'.total = o.total ∧ o'.txns.Perm o.txns := by
  obtain ⟨k, hk, rfl, ht⟩ := mem_obligations.mp ho
  obtain ⟨y, hy, hky⟩ := List.mem_flatMap.mp hk
  refine ⟨⟨k, group cfg txs' k, total (group cfg txs' k)⟩, ?_, rfl,
    (group_total_perm k h).symm, (h.filter _).symm⟩
  exact mem_obligations.mpr
    ⟨k, List.mem_flatMap.mpr ⟨y, h.subset hy, hky⟩, rfl, by rwa [← group_total_perm k h]⟩

/-! ## Theorem 7. Static vs sliding windows -/

/-- Every transaction the fixed-window rule reports is also reported under the sliding
    reading of "consecutive 24-hour window". -/
theorem static_le_sliding {cfg : Config} {txs : List Txn} {x : Txn}
    (hc : Covered cfg txs x) : SlidingCovered txs x := by
  obtain ⟨hx, k, hk, ht⟩ := covered_iff.mp hc
  have hin : ∀ t, k ∈ keysOf cfg t → inSliding k.duty k.basis k.party (windowLo cfg k.window) t = true := by
    intro t htk
    obtain ⟨hd, hcnt, hw, hp⟩ := mem_keysOf.mp htk
    have := window_contains cfg t.ts
    rw [hw] at this
    simp [inSliding, hd, hcnt, hp, windowLen, this.1, this.2]
  refine ⟨k.duty, k.basis, k.party, windowLo cfg k.window, hin x hk, hx, ?_⟩
  refine Nat.le_trans ht (total_sublist ?_)
  exact filter_sublist_filter_of_imp txs (fun t _ h => hin t (by simpa [inGroup] using h))

/-! ## Theorem 8. The structuring gap (window-straddle counterexample) -/

/-- Entity window starts at 9:00. -/
def cfg9 : Config := { windowStart := 540 }

/-- Two $9,000 cash deposits by the same conductor to the same beneficiary, at 8:59 and 9:01 on
    2026-01-01 (day 20454): $18,000 two minutes apart. -/
def straddleTxs : List Txn :=
  [cashAt 0 (20454 * 1440 + 539) 900000 1, cashAt 1 (20454 * 1440 + 541) 900000 1]

/-- They straddle the 9:00 boundary, so the fixed-window rule gives no LCTR at all. -/
theorem straddle_no_obligation : obligations cfg9 straddleTxs = [] := by decide

theorem straddle_two_minutes : (straddleTxs[1]!).ts - (straddleTxs[0]!).ts = 2 ∧
    total straddleTxs = 1800000 := by decide

/-- The sliding reading would report them. So the containment in theorem 7 is strict: the two
    readings of "consecutive" really differ. -/
theorem straddle_sliding_covered : ∀ x ∈ straddleTxs, SlidingCovered straddleTxs x := by
  intro x hx
  refine ⟨.lctr, .conductor, 1, 20454 * 1440 + 539, ?_, hx, by decide⟩
  simp [straddleTxs] at hx
  rcases hx with rfl | rfl <;> decide

theorem static_ne_sliding :
    ∃ txs x, SlidingCovered txs x ∧ ¬ Covered cfg9 txs x :=
  ⟨straddleTxs, cashAt 0 (20454 * 1440 + 539) 900000 1,
    straddle_sliding_covered _ (by simp [straddleTxs]),
    by rintro ⟨o, ho, _⟩; rw [straddle_no_obligation] at ho; simp at ho⟩

/-- The checker does not stay silent about it: the pair comes back as a `window_straddle`
    judgement item for a human (a possible STR indicator). -/
theorem straddle_flagged :
    (needsHuman cfg9 straddleTxs).any (fun i => i.kind == .windowStraddle && i.txns.length == 2) = true := by
  decide

/-! ## Theorem 9. Exemptions -/

theorem not_covered_of_keys_nil {cfg : Config} {txs : List Txn} {t : Txn}
    (h : keysOf cfg t = []) : ¬ Covered cfg txs t := by
  intro hc
  obtain ⟨_, k, hk, _⟩ := covered_iff.mp hc
  rw [h] at hk; simp at hk

theorem keysOf_of_not_counts {cfg : Config} {t : Txn} (h : counts t = false) : keysOf cfg t = [] := by
  unfold keysOf; cases dutyOf t <;> simp [h]

/-- An exempt-beneficiary amount under $10,000 is never aggregated into any report. -/
theorem exempt_small_never_reported {cfg : Config} {txs : List Txn} {t : Txn}
    (he : t.exemptBeneficiary = true) (hlt : t.cents < threshold) : ¬ Covered cfg txs t := by
  apply not_covered_of_keys_nil; apply keysOf_of_not_counts
  have : ¬ threshold ≤ t.cents := by omega
  simp [counts, he, this]

/-- So an input made only of exempt-beneficiary amounts under $10,000 gives no obligation,
    however much they add up to. -/
theorem all_exempt_small_none {cfg : Config} {txs : List Txn}
    (h : ∀ t ∈ txs, t.exemptBeneficiary = true ∧ t.cents < threshold) :
    obligations cfg txs = [] := by
  apply List.eq_nil_iff_forall_not_mem.mpr
  intro o ho
  have hne := obligation_nonempty ho
  obtain ⟨x, hx⟩ := List.exists_mem_of_ne_nil _ hne
  have hxt := ((obligation_sound ho).2.2 x hx).1
  exact exempt_small_never_reported (h x hxt).1 (h x hxt).2 ⟨o, ho, hx⟩

/-- But an individual exempt-beneficiary amount of $10,000 or more is still reported. -/
theorem exempt_large_still_reported {cfg : Config} {txs : List Txn} {t : Txn} {d : Duty}
    (ht : t ∈ txs) (hd : dutyOf t = some d) (hfe : t.fromFinancialOrPublic = false)
    (hge : threshold ≤ t.cents) : CoveredBy cfg txs d t := by
  apply single_reportable ht hd _ hge
  simp only [counts, hge, decide_true, Bool.or_true, Bool.and_true, Bool.not_eq_eq_eq_not,
    Bool.not_true]
  cases t.kind <;> simp [hfe]

/-- Cash or virtual currency received from a financial entity or public body is never reported. -/
theorem fe_exception {cfg : Config} {txs : List Txn} {t : Txn}
    (hk : t.kind = .cash ∨ t.kind = .vc) (hfe : t.fromFinancialOrPublic = true) :
    ¬ Covered cfg txs t := by
  apply not_covered_of_keys_nil; apply keysOf_of_not_counts
  rcases hk with hk | hk <;> simp [counts, hk, hfe]

example : obligations {} [{ cashAt 0 29454300 600000 1 with exemptBeneficiary := true },
    { cashAt 1 29454301 600000 1 with exemptBeneficiary := true }] = [] := by decide

/-! ## Theorem 10. Disjoint duties -/

theorem duty_kind {cfg : Config} {txs : List Txn} {o : Obligation} {x : Txn}
    (ho : o ∈ obligations cfg txs) (hx : x ∈ o.txns) :
    (o.key.duty = .lctr → x.kind = .cash) ∧ (o.key.duty = .lvctr → x.kind = .vc) ∧
      (o.key.duty = .eftr → x.kind = .eft ∧ x.international = true ∧ x.eftIntermediary = false) := by
  have hd := ((obligation_sound ho).2.2 x hx).2.1
  unfold dutyOf at hd
  cases hk : x.kind <;> rw [hk] at hd <;> simp at hd
  · simp [← hd]
  · simp [← hd]
  · cases hi : x.international <;> cases hm : x.eftIntermediary <;> simp [hi, hm] at hd
    simp [← hd]

/-- A transaction is covered by reports of at most one duty: never both an LCTR and an LVCTR
    (or an EFTR). -/
theorem duty_unique {cfg : Config} {txs : List Txn} {x : Txn} {d d' : Duty}
    (h : CoveredBy cfg txs d x) (h' : CoveredBy cfg txs d' x) : d = d' := by
  obtain ⟨o, ho, hd, hx⟩ := h
  obtain ⟨o', ho', hd', hx'⟩ := h'
  have e := ((obligation_sound ho).2.2 x hx).2.1
  have e' := ((obligation_sound ho').2.2 x hx').2.1
  rw [e] at e'; rw [← hd, ← hd']; exact Option.some.inj e'

theorem lctr_lvctr_disjoint {cfg : Config} {txs : List Txn} {x : Txn}
    (h : CoveredBy cfg txs .lctr x) : ¬ CoveredBy cfg txs .lvctr x :=
  fun h' => by cases duty_unique h h'

/-- An EFTR needs an international transfer that the entity initiates or finally receives. -/
theorem eftr_needs_international {cfg : Config} {txs : List Txn} {x : Txn}
    (h : CoveredBy cfg txs .eftr x) : x.international = true ∧ x.eftIntermediary = false := by
  obtain ⟨o, ho, hd, hx⟩ := h
  exact ((duty_kind ho hx).2.2 hd).2

/-- Kind `other` never gives a threshold report. -/
theorem other_never_reported {cfg : Config} {txs : List Txn} {x : Txn} (hk : x.kind = .other) :
    ¬ Covered cfg txs x := by
  apply not_covered_of_keys_nil
  simp [keysOf, dutyOf, hk]

/-! ## Theorem 11. Deadlines -/

theorem nextWorkingAux_gt (w : Nat → Bool) : ∀ f d, d < nextWorkingAux w f d
  | 0, d => by simp [nextWorkingAux]
  | f + 1, d => by
    unfold nextWorkingAux
    split
    · omega
    · have := nextWorkingAux_gt w f (d + 1); omega

/-- The search lands on a working day, unless it ran past the limit. -/
theorem nextWorkingAux_working_or_limit (w : Nat → Bool) :
    ∀ f d, w (nextWorkingAux w f d) = true ∨ nextWorkingAux w f d = d + f + 1
  | 0, d => by simp [nextWorkingAux]
  | f + 1, d => by
    unfold nextWorkingAux
    split
    · left; assumption
    · rcases nextWorkingAux_working_or_limit w f (d + 1) with h | h
      · left; exact h
      · right; omega

/-- Every day it passes over is a non-working day. -/
theorem nextWorkingAux_skips (w : Nat → Bool) :
    ∀ f d x, d < x → x < nextWorkingAux w f d → w x = false
  | 0, d, x, h1, h2 => by simp [nextWorkingAux] at h2; omega
  | f + 1, d, x, h1, h2 => by
    unfold nextWorkingAux at h2
    split at h2
    · omega
    · rename_i hw
      by_cases hx : x = d + 1
      · subst hx; simpa using hw
      · exact nextWorkingAux_skips w f (d + 1) x (by omega) h2

theorem nextWorkingAux_fuel (w : Nat → Bool) :
    ∀ f d, nextWorkingAux w f d ≤ nextWorkingAux w (f + 1) d
  | 0, d => by
    simp only [nextWorkingAux]; split <;> omega
  | f + 1, d => by
    unfold nextWorkingAux
    split
    · exact Nat.le_refl _
    · exact nextWorkingAux_fuel w f (d + 1)

theorem nextWorkingAux_mono (w : Nat → Bool) :
    ∀ f d d', d ≤ d' → nextWorkingAux w f d ≤ nextWorkingAux w f d'
  | 0, d, d', h => by simp [nextWorkingAux]; omega
  | f + 1, d, d', h => by
    have hgt := nextWorkingAux_gt w (f + 1) d'
    conv => lhs; unfold nextWorkingAux
    split
    · omega
    · rename_i hw
      by_cases he : d = d'
      · subst he
        have : nextWorkingAux w (f + 1) d = nextWorkingAux w f (d + 1) := by
          simp [nextWorkingAux, hw]
        omega
      · exact Nat.le_trans (nextWorkingAux_mono w f (d + 1) d' (by omega))
          (nextWorkingAux_fuel w f d')

theorem addWorking_mono (w : Nat → Bool) : ∀ n d d', d ≤ d' → addWorking w n d ≤ addWorking w n d'
  | 0, _, _, h => h
  | n + 1, d, d', h => nextWorkingAux_mono w _ _ _ (addWorking_mono w n d d' h)

theorem addWorking_ge (w : Nat → Bool) : ∀ n d, d + n ≤ addWorking w n d
  | 0, d => Nat.le_refl _
  | n + 1, d => by
    have := addWorking_ge w n d
    have := nextWorkingAux_gt w searchLimit (addWorking w n d)
    simp only [addWorking, nextWorking]; omega

/-- The deadline is after the day of receipt. -/
theorem deadline_after (cfg : Config) (duty : Duty) (d : Nat) : d < deadlineDay cfg duty d := by
  cases duty <;> simp only [deadlineDay]
  · omega
  all_goals (have := addWorking_ge cfg.isWorking 5 d; omega)

/-- A later receipt day never gives an earlier deadline. -/
theorem deadline_mono (cfg : Config) (duty : Duty) {d d' : Nat} (h : d ≤ d') :
    deadlineDay cfg duty d ≤ deadlineDay cfg duty d' := by
  cases duty <;> simp only [deadlineDay]
  · omega
  all_goals exact addWorking_mono _ 5 d d' h

/-- LCTR: exactly 15 calendar days. -/
theorem deadline_lctr (cfg : Config) (d : Nat) : deadlineDay cfg .lctr d = d + 15 := rfl

/-- LVCTR and EFTR: the deadline is a working day (unless the calendar has no working day for
    400 days in a row), and it is at least 5 days after receipt. -/
theorem deadline_working (cfg : Config) (d : Nat) (duty : Duty) (h : duty ≠ .lctr) :
    (cfg.isWorking (deadlineDay cfg duty d) = true ∨
      deadlineDay cfg duty d = addWorking cfg.isWorking 4 d + searchLimit + 1) ∧
    d + 5 ≤ deadlineDay cfg duty d := by
  cases duty
  · exact absurd rfl h
  all_goals exact ⟨nextWorkingAux_working_or_limit _ _ _, addWorking_ge _ 5 d⟩

/-- Each working-day step passes only over non-working days. -/
theorem deadline_skips (cfg : Config) (n d x : Nat)
    (h1 : addWorking cfg.isWorking n d < x) (h2 : x < addWorking cfg.isWorking (n + 1) d) :
    cfg.isWorking x = false :=
  nextWorkingAux_skips _ _ _ _ h1 h2

/-- Concrete check. Receipt Thursday 2026-01-01 (day 20454) with Friday 2026-01-02 a holiday:
    LVCTR due Friday 2026-01-09 (day 20462: Mon 5, Tue 6, Wed 7, Thu 8, Fri 9). LCTR due 2026-01-16. -/
example : deadlineDay { holidays := [20455] } .lvctr 20454 = 20462 ∧
    deadlineDay {} .lvctr 20454 = 20461 ∧ deadlineDay {} .lctr 20454 = 20469 := by decide

/-! ## Theorem 12. Iran directive -/

/-- Every transaction from or bound for Iran is reported, at any amount. -/
theorem iran_reported {txs : List Txn} {t : Txn} (ht : t ∈ txs) (hi : t.directive = some .ir) :
    t ∈ directiveObligations txs := by
  simp [directiveObligations, isIran, hi, ht]

/-- The amount plays no part: changing it keeps the duty. -/
theorem iran_any_amount (t : Txn) (c : Nat) (txs : List Txn) :
    { t with cents := c, directive := some .ir } ∈
      directiveObligations ({ t with cents := c, directive := some .ir } :: txs) := by
  simp [directiveObligations, isIran]

/-- One cent to Iran is a directive report and no threshold report. -/
example : directiveObligations [{ cashAt 0 29454300 1 1 with directive := some .ir }] =
      [{ cashAt 0 29454300 1 1 with directive := some .ir }] ∧
    obligations {} [{ cashAt 0 29454300 1 1 with directive := some .ir }] = [] := by decide

theorem iran_mono {txs txs' : List Txn} {t : Txn} (h : txs.Sublist txs')
    (ht : t ∈ directiveObligations txs) : t ∈ directiveObligations txs' :=
  (h.filter _).subset ht

/-- Directive reports are exactly the Iran-linked transactions. -/
theorem iran_sound {txs : List Txn} {t : Txn} (ht : t ∈ directiveObligations txs) :
    t ∈ txs ∧ t.directive = some .ir := by
  simp [directiveObligations, isIran] at ht; exact ht

/-- Every directive-country transaction (Iran, DPRK, Russia) is also flagged for enhanced due
    diligence by a human. -/
theorem directive_flagged {cfg : Config} {txs : List Txn} {t : Txn} (ht : t ∈ txs)
    (hi : t.directive.isSome = true) :
    ∃ i ∈ needsHuman cfg txs, i.kind = .directiveHighRisk ∧ i.txns = [t] := by
  refine ⟨⟨.directiveHighRisk, [t]⟩, ?_, rfl, rfl⟩
  simp only [needsHuman, List.mem_append]
  left; right
  simp [directiveItems, ht, hi]

/-! ## The list the JSON output reports -/

/-- Names of the theorems above, reported by the executable. -/
def theoremNames : List String :=
  [ "AmlRules.window_unique", "AmlRules.window_span", "AmlRules.window_contains",
    "AmlRules.window_lt_day", "AmlRules.window_succ",
    "AmlRules.complete", "AmlRules.complete'",
    "AmlRules.obligation_sound", "AmlRules.obligation_nonempty",
    "AmlRules.single_reportable", "AmlRules.boundary_exact", "AmlRules.boundary_below",
    "AmlRules.boundary_9999_99",
    "AmlRules.covered_mono", "AmlRules.coveredBy_mono", "AmlRules.covered_append",
    "AmlRules.covered_perm", "AmlRules.coveredBy_perm", "AmlRules.obligations_perm",
    "AmlRules.static_le_sliding", "AmlRules.static_ne_sliding",
    "AmlRules.straddle_no_obligation", "AmlRules.straddle_two_minutes", "AmlRules.straddle_sliding_covered",
    "AmlRules.straddle_flagged",
    "AmlRules.exempt_small_never_reported", "AmlRules.all_exempt_small_none",
    "AmlRules.exempt_large_still_reported", "AmlRules.fe_exception",
    "AmlRules.duty_kind", "AmlRules.duty_unique", "AmlRules.lctr_lvctr_disjoint",
    "AmlRules.eftr_needs_international", "AmlRules.other_never_reported",
    "AmlRules.deadline_after", "AmlRules.deadline_mono", "AmlRules.deadline_lctr",
    "AmlRules.deadline_working", "AmlRules.deadline_skips",
    "AmlRules.iran_reported", "AmlRules.iran_any_amount", "AmlRules.iran_mono",
    "AmlRules.iran_sound", "AmlRules.directive_flagged" ]

end AmlRules
