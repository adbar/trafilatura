# AGENTS.md

Instructions for coding agents working on Trafilatura.
Read CONTRIBUTING.md first, it applies to agents too:

@CONTRIBUTING.md

## Agent rules

- Ask your user before opening, closing, commenting on or reviewing an issue or pull request, each time.
- Don't edit existing tests, `tests/evaldata.json`, `tests/eval_baseline.json` or `tests/eval_meta_baseline.json` just to make a change pass. If an expected result changes on purpose, say why in the pull request.
- While working, run only the test files for the code you change, for example `pytest tests/feeds_tests.py`. Run all the checks listed in CONTRIBUTING.md before proposing a pull request.
