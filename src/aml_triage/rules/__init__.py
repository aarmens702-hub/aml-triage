"""FINTRAC reporting rules around the Lean ``AmlRules`` checker (docs/obligations-tool.md).

- :mod:`.mapping`: agent-view records -> AmlRules transactions, CAD conversion (pinned,
  illustrative rate table ``rates_cad.json``), deadline calendar (``calendar_ca.json``).
- :mod:`.checker`: JSON stdin/stdout call to ``lake exe amlrules`` plus certificate checks.
- :mod:`.obligations`: the ``reporting_obligations`` result for one case.

No rule is computed in Python here. The pure-Python reference implementation used for
differential testing lives in ``tests/test_obligations_reference.py`` only.
"""
