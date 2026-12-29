# How to contribute


Bug reports, feature requests, documentation and code are all welcome. If you value this software or depend on it for your product, consider sponsoring it [on GitHub](https://github.com/sponsors/adbar) or [ko-fi.com](https://ko-fi.com/adbarbaresi).

A special thanks to all the [contributors](https://github.com/adbar/trafilatura/graphs/contributors) who have played a part in Trafilatura.


## Issues and pull requests

### Before you start

- Search the [open issues](https://github.com/adbar/trafilatura/issues) and pull requests, someone may already be working on it
- Contributions are welcome on metadata, output formats, HTML elements, discovery (feeds, sitemaps, crawling), downloads and network, Unicode handling and the API
- Text extraction is maintained more closely (main content selection, fallback extractors and heuristics). Open an issue first and wait for a reply if you want to change it
- New features and integrations also need an issue first, for example a new command-line option or output format
- Issues opened or confirmed by the maintainer are ready to work on

### Code and tests

- Keep the change short. A bug fix is ideally the smallest change that fixes the bug
- Reuse existing helpers, in Trafilatura or in dependencies such as courlan, and avoid new dependencies
- Add tests for the changed behavior, ideally one that fails before the change. Similar cases can be grouped with `pytest.mark.parametrize`
- Test through the public functions as far as possible. For CLI changes, test the whole command with the input a user would give
- If you add a pattern, a token or a special case, or fix a bug without an open issue, show a real page or command where the problem occurs
- If you change formatting or structure, check the TXT, Markdown and XML/TEI output
- If you change downloads, `urllib3` and `pycurl` should behave the same if possible
- Don't edit HISTORY.md, the maintainer updates it

### Pull requests

- Open one pull request per issue. The first complete one with tests is usually merged
- Write the title as a [Conventional Commit](https://www.conventionalcommits.org/), for example `fix(sitemaps): ...` or `feat(cli): ...`. Pull requests are squash-merged: the title and description become the commit message. Keep the description to a few sentences, plus [scores](#scores-to-report) if needed
- Rebase on master if your pull request conflicts with it
- Each author can have up to 3 pull requests open at a time, drafts included. They are reviewed oldest first
- You must have the right to submit your whole contribution under the [Apache 2.0 license](LICENSE)
- A contribution should be worth more to the project than the time it takes to review it
- Pull requests that ignore the rules on this page may be closed with a short reason


## Using AI tools

AI tools are welcome. The same rules apply as for any other contribution, plus the following:

- You are the author. Review, understand and test every line before opening a pull request
- Write your replies to reviews yourself. Translation and grammar tools are fine
- No autonomous agents. A human approves every issue, pull request and comment before it is posted
- Disclosure is appreciated: name the tool and what it was used for in the pull request description
- Commits need a human author, AI trailers such as `Co-Authored-By` are fine

Instructions for coding agents are in [AGENTS.md](AGENTS.md).


## Testing and evaluating the code

### Checks

Pull requests are only accepted if CI passes and if they don't add gaps in test coverage. Install Trafilatura from your working tree:

```
uv venv && source .venv/bin/activate
uv pip install -e ".[dev,all]"
```

Then run the main CI checks:

```
pytest
mypy
ruff check .
ruff format --check .
python tests/eval_gate.py
```

Good to know:

- On Windows, activate the environment with `.venv\Scripts\activate`
- The `-e` matters: with a plain install, scripts such as `tests/eval_gate.py` don't see your later changes
- Code has to run on Python 3.10 and without the optional dependencies of the `all` extra
- CI also runs the documentation tests. They need Python 3.12 or later: `uv pip install -e ".[docs]"` then `pytest docs/docs_tests.py`
- To check the coverage locally: `pytest --cov=trafilatura --cov-report=term-missing`

### Quality gate

`python tests/eval_gate.py` fails if the scores on the annotated pages in `tests/evaldata.json` drop below the pinned ones: F1-score for the text, share of values found for title, author, date, tags and categories.

If your change raises a score or edits the annotated pages, re-pin with `python tests/eval_gate.py --update` and commit the updated baseline files. A re-pin never lowers a pinned score on its own.

### Scores to report

If your change affects one of these, add the results before and after to the pull request:

- Metadata (title, author, date, tags or categories): the scores printed by the quality gate
- Text extraction: the scores on the benchmarks below, if possible
- Changes that run on every extraction: the "time difference" of `python tests/evaluate.py --small` is welcome too (`eval` extra, Python 3.11 or later)

Benchmarks for text extraction, each with its own evaluation tool:

- [AEB](https://github.com/scrapinghub/article-extraction-benchmark), article extraction benchmark (articles only, archived)
- [WCXB](https://github.com/Murrough-Foley/web-content-extraction-benchmark), web content extraction benchmark (7 page types), on the `test` split
- [WMB](https://github.com/opendatalab/WebMainBench), WebMainBench

See the [tests Readme](tests/README.rst) and the [testing page](https://trafilatura.readthedocs.io/en/latest/tests.html) in the documentation for more information.


For further questions you can use [GitHub issues](https://github.com/adbar/trafilatura/issues) and discussion pages, or [E-Mail](https://adrien.barbaresi.eu/).

Thanks,

Adrien
