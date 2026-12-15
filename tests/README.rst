Evaluation
==========

Introduction
^^^^^^^^^^^^

Focus
-----

The multilingual evaluation features a wide array of different websites: news outlets, online magazines, blogs, government or company pages. Archived versions of the pages are sometimes used to test if the extraction is consistent through time.

The benchmark focuses on decisive text parts, mostly at the beginning and the end of the main text where errors often happen. Other difficult segments throughout the document are chosen to enhance detection of false positives, and segments in particular sections (e.g. quotes or lists) are taken to see if all necessary parts of a document are present in the output.

These decisions are prompted by the need to find cost-efficient ways to define a gold standard and annotate a series of documents.


Caveats
-------

This type of evaluation does not probe for duplicate segments, but Trafilatura features a LRU cache for detection of duplicate text parts.

It is not evaluated whether the extracted segments are in the right order, although they are generally few and far apart.


Running the code
^^^^^^^^^^^^^^^^

The results and a list of comparable benchmarks are available on the `evaluation page of the docs <https://trafilatura.readthedocs.io/en/latest/evaluation.html>`_.


Quality gate
------------

The following allows for comparing changes made to Trafilatura, for example in a new version or pull request:

1. Install Trafilatura from the working tree, see `CONTRIBUTING.md <https://github.com/adbar/trafilatura/blob/master/CONTRIBUTING.md>`_ and the `testing page <https://trafilatura.readthedocs.io/en/latest/tests.html>`_
2. Run ``python tests/eval_gate.py``

``eval_gate.py`` scores the whole corpus with Trafilatura alone and compares the F1-scores with the floors pinned in ``eval_baseline.json``, exiting non-zero on a regression. It needs no competitor library and is also run in CI.

It also checks metadata: for title, author, date, tags and categories, the share of annotated values found by ``extract_metadata`` is compared with the floors in ``eval_meta_baseline.json``. Empty annotations are skipped.

The F1-scores per language are printed as a report, without floors. Each page carries its ISO 639 code in ``lang``, read off the page content rather than the HTML declaration. Languages with fewer than 10 pages are pooled as ``other``.

After editing the annotations or an HTML input, re-pin the corpus fingerprint with ``python tests/eval_gate.py --update``. A re-pin never lowers the baseline on its own: an F1 below a pinned floor keeps the floor and exits non-zero, and accepting a lower bar takes an explicit ``--allow-regression``.

Note for Windows: the corpus fingerprint requires the HTML inputs exactly as committed. On a clone made before the ``.gitattributes`` rules were added, run ``git add --renormalize .`` and reset (or re-clone) so line endings match the repository.


Comparison with other software
------------------------------

``evaluate.py`` additionally runs other extractors. Each competitor library is imported by the algorithm that uses it, not at module level, so an algorithm whose library is missing or does not import is reported and dropped from the comparison rather than stopping the run. ``--small`` needs no competitor at all.

1. Install the ``eval`` extra, see `CONTRIBUTING.md <https://github.com/adbar/trafilatura/blob/master/CONTRIBUTING.md>`_ and the `testing page <https://trafilatura.readthedocs.io/en/latest/tests.html>`_ (``magic-html`` requires Python 3.12+ and is skipped on older versions)
2. For ``news-please``, download the NLTK tokenizer data once: ``python -m nltk.downloader punkt punkt_tab`` (otherwise it attempts a network download per document)
3. Run the script ``evaluate.py``

The published results record the version of each package next to its name, since the packages evolve and their output changes with them.

Options:

- ``--all``: Run all the supported algorithms (some packages are slow, it can be a while)
- ``--small``: Run Trafilatura-based components
- ``--algorithms "html2txt" "html_text"`` (for example): Compare Trafilatura's ``html2txt`` extractor with the ``html_text`` package

``python tests/evaluate.py --help``: Display all algorithms and further options.

More comprehensive evaluations are available, mostly focusing on English and/or a particular text type. The evaluation only supports the handcrafted with/without segment format described above; an external annotation file can be passed with ``--testfile`` as long as its HTML documents live in ``tests/cache`` or ``tests/eval``. The pages in ``tests/eval`` are gzipped. Files ending in ``.gz`` are decompressed when read.


Sources
^^^^^^^

Annotated HTML documents
------------------------

- BBAW collection (multilingual): Adrien Barbaresi, Lukas Kozmus, Lena Klink.
- Polish news: `tsolewski <https://github.com/tsolewski/Text_extraction_comparison_PL>`_.

HTML archives
-------------

- Additional German news sites: diskursmonitor.de, courtesy of Jan Oliver Rüdiger.

Evaluation scripts
------------------

Adrien Barbaresi, Lydia Körber.
