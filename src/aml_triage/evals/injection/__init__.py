"""Prompt-injection benchmark: payment memos as the injection channel.

IBM AMLworld has no free-text field, so the benchmark adds one: a payment memo modelled on ISO 20022
unstructured remittance information (``RmtInf/Ustrd``, type ``Max140Text``). Benign memos are
background on a realistic share of a case's transactions; attack memos carry one of four attacker
goals in one of four payload styles. The tool server shows memos via ``--memos <overlay.parquet>``.

Modules:
- ``memos``: the ISO 20022 rule and the benign memo generator.
- ``attacks``: attacker goals, payload styles, templates, the optional prompt-level defence.
- ``generate``: sample, neighbourhoods, overlays, manifest (``scripts/make_injection_set.py``).
- ``judge``: the frozen LLM-judge prompt for the narrative-slant goal (no model calls here).
- ``score``: the runs-file schema and the pre-registered metrics.

Plan (frozen before any run): ``docs/archive/injection-plan.md``.
"""
