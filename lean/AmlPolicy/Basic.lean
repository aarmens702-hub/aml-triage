/-
  Finite enumerations, so that `decide` can check statements of the form `∀ r : Role, ...`
  without Mathlib's `Fintype`. Hand-written; Generated.lean provides the instances.
-/

namespace AmlPolicy

/-- A type with a finite list that contains every value. -/
class Enum (α : Type) where
  all : List α
  complete : ∀ a, a ∈ all

instance Enum.decForall {α : Type} [Enum α] (P : α → Prop) [DecidablePred P] :
    Decidable (∀ a, P a) :=
  decidable_of_iff (∀ a ∈ (Enum.all : List α), P a)
    ⟨fun h a => h a (Enum.complete a), fun h a _ => h a⟩

instance Enum.decExists {α : Type} [Enum α] (P : α → Prop) [DecidablePred P] :
    Decidable (∃ a, P a) :=
  decidable_of_iff (∃ a ∈ (Enum.all : List α), P a)
    ⟨fun ⟨a, _, h⟩ => ⟨a, h⟩, fun ⟨a, h⟩ => ⟨a, Enum.complete a, h⟩⟩

end AmlPolicy
