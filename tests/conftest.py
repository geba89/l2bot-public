"""pytest configuration: the scenario suites are scripts with a patched clock (run them with
tests/scenarios/run_all.py), not pytest modules."""
collect_ignore = ["scenarios"]
