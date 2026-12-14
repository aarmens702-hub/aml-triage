"""Build past-only graph features. Usage: uv run python scripts/build_features.py [--no-cycles]"""

from aml_triage.features import main

if __name__ == "__main__":
    main()
