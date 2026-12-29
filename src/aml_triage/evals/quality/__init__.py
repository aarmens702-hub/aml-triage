"""Product health check: a code-graded investigation-quality eval (docs/health-check.md).

Used to compare prompts and models (architecture-v3 piece #7), not a paper or a pre-registered
study.

- ``sample``: draws laundering alerts (balanced across the IBM pattern typologies) and
  non-laundering alerts from the ML queue with a fixed seed. Writes two files: ``sample.json``
  (alert ids only, what the runner reads) and ``grading.json`` (labels and pattern transactions
  as opaque tx ids, read only by the offline grader).
- ``runner``: runs each alert K times through the workflow graph, serially and resumably, on the
  subscription only, and records label-free outcomes in ``runs.jsonl``.
- ``metrics``: the code-graded metrics, pass^k and the per-typology breakdown.
- ``report``: the Markdown + JSON report and the two-run comparison.
"""
