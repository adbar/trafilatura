Command-line usage
==================

.. meta::
    :description lang=en:
        Trafilatura offers a robust CLI. Learn how to download and extract text from HTML web pages without writing code, including parallel processing and data mining capabilities.


Introduction
------------

Trafilatura offers a robust command-line interface and can be conveniently used without writing code.

For the very first steps:

- Multilingual `Introduction to the command-line interface <https://tutorial.djangogirls.org/en/intro_to_command_line/>`_
- Section of the `Introduction to Cultural Analytics & Python <https://melaniewalsh.github.io/Intro-Cultural-Analytics/01-Command-Line/01-The-Command-Line.html>`_


Quickstart
----------

All instructions for the terminal window are followed by pressing the enter key.


URLs can be used directly (``-u/--URL``):

.. code-block:: bash

    # outputs main content and comments as plain text ...
    $ trafilatura -u "https://github.blog/2019-03-29-leader-spotlight-erin-spiceland/"

    # outputs main text with basic XML structure ...
    $ trafilatura --xml --URL "https://github.blog/2019-03-29-leader-spotlight-erin-spiceland/"

    # displays help message
    $ trafilatura -h

    # displays the versions of Trafilatura and Python
    $ trafilatura --version

    # displays more information on the processing (-v) or debugging messages (-vv)
    $ trafilatura -v -u "https://github.blog/2019-03-29-leader-spotlight-erin-spiceland/"


You can also pipe a HTML document (and response body) to trafilatura:

.. code-block:: bash

    # use the contents of an already existing file
    $ cat myfile.html | trafilatura

    # alternative syntax
    $ < myfile.html trafilatura

    # use a custom download utility and pipe it to trafilatura
    $ wget -qO- "https://de.creativecommons.org/index.php/was-ist-cc/" | trafilatura


Extraction parameters
---------------------


Choice of HTML elements
~~~~~~~~~~~~~~~~~~~~~~~

Several elements can be included or discarded (see list of options below):

- Text elements
   - Comments and tables are extracted by default.
   - ``--no-comments`` and ``--no-tables`` deactivate these settings.

- Structural elements
   ``--formatting``
      Keep structural elements related to formatting (``<b>``/``<strong>``, ``<i>``/``<emph>`` etc.)
   ``--links``
      Keep link targets (in ``href="..."``), converting relative URLs to absolute where possible (pass ``--links reference`` for numbered links, unreleased)
   ``--images``
      Keep track of images along with their targets (``<img>`` attributes: alt, src, title), also from lazy-loading attributes, ``srcset``, ``<picture>`` and ``<noscript>``

.. warning::
    .. versionchanged:: 2.4.0
        With ``--no-tables``, text inside layout tables is removed as well, unless the page has hardly any other text. With ``--precision`` it can be removed even then.

.. versionadded:: 2.4.0
    Images from more lazy-loading attributes (``data-lazy-src``, ``data-original``), ``srcset``, ``<picture>`` and ``<noscript>``.

.. note::
    Certain elements are only visible in the output if the chosen format allows it (e.g. images and XML). Including extra elements works best with conversion to XML/XML-TEI.

    The heuristics used by the main algorithm change according to the presence of certain elements in the HTML. If the output seems odd, try removing a constraint (e.g. formatting) to improve the result.


Output format
~~~~~~~~~~~~~

Output as TXT without metadata is the default, another format can be selected in two different ways:

-  ``--csv``, ``--html``, ``--json``, ``--markdown``, ``--xml`` or ``--xmltei``
-  ``--output-format`` {csv,json,html,markdown,txt,xml,xmltei}

With ``--validate-tei``, XML-TEI output is checked against the TEI schema. Invalid documents are reported in the logs and still written.

.. hint::
    Combining TXT and CSV formats with certain structural elements (e.g. formatting or links) triggers output in Markdown format. Selecting Markdown automatically includes text formatting. Note: ``--formatting`` has no effect on JSON output.



Fast mode
~~~~~~~~~

The ``--fast`` or ``-f`` flag skips the fallback extraction cascade (readability and jusText), making extraction faster. Use it when speed matters more than completeness:

.. code-block:: bash

    $ trafilatura --fast -u "https://example.org"

See `how extraction works <extraction-overview.html>`_ for details on what is skipped.


Optimizing for precision and recall
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The arguments ``--precision`` or ``--recall`` can be passed to adjust the focus of the extraction process.

- ``--precision``: use when results contain too much boilerplate — comments are pruned more aggressively, link-heavy sections are discarded, and the baseline rescue and recall escalation are skipped.
- ``--recall``: use when parts of documents are missing — more elements are kept, link density thresholds are relaxed.
- If parts of the contents are still missing, see `troubleshooting <troubleshooting.html>`_.

For details on what each mode changes internally, see `how extraction works <extraction-overview.html#extraction-modes>`_.


Language identification
~~~~~~~~~~~~~~~~~~~~~~~

Passing the argument ``--target-language`` along with a 2-letter code (ISO 639-1) will trigger language filtering of the output if the identification component has been `installed <installation.html>`_ and if the target language is available.

.. note::
    Additional components are required: ``pip install trafilatura[all]``.
    This feature currently uses the `py3langid package <https://github.com/adbar/py3langid>`_ and is dependent on language availability and performance of the original model.



Metadata
~~~~~~~~

- ``--with-metadata``: extract metadata (title, author, date, etc.) and include it in the output. Off by default.
- ``--only-with-metadata``: only output documents that have all essential metadata (title, URL, date).

.. warning::
    .. versionchanged:: 1.11.0
        Metadata is no longer extracted by default.


Deduplication
~~~~~~~~~~~~~

The ``--deduplicate`` flag activates duplicate detection across documents. Repeated segments (e.g. navigation text) longer than ``MIN_DUPLCHECK_SIZE`` are removed from the output once they have been seen in more than ``MAX_REPETITIONS`` earlier documents (see `settings <settings.html#file-structure>`_), and so are repeated whole documents. The count is kept per process: with ``--input-dir``, each of the ``--parallel`` processes has its own. See `deduplication <deduplication.html>`_.


Blacklist
~~~~~~~~~

The ``-b`` / ``--blacklist`` flag accepts a file containing URLs to skip (one URL per line). It applies to the input URLs and to the links found with ``--feed``, ``--sitemap``, ``--crawl`` and ``--explore``. URLs are compared without their protocol and trailing slashes, the rest has to match exactly.

.. versionchanged:: 2.4.0
    The blacklist also applies to discovered and crawled links.


Changing default settings
~~~~~~~~~~~~~~~~~~~~~~~~~

The ``--config-file`` flag overrides extraction settings with a custom configuration file. See `documentation page on settings <settings.html>`_.



Process files locally
---------------------

In case web pages have already been downloaded and stored, it is possible to process single files or directories as a whole. It can be especially helpful to separate download and extraction to circumvent blocking mechanisms, either by scrambling IPs used to access the pages or by using web browser automation software to bypass issues related to cookies and paywalls.

Trafilatura will work as well provided web pages (HTML documents) are used as input. The following command line arguments are relevant:

-  ``--input-dir`` to select a directory to read files from
-  ``-o`` or ``--output-dir`` to define a directory to eventually store the results
-  ``--keep-dirs`` to mirror the input directory structure in the output (requires ``--input-dir`` and ``-o/--output-dir``)


.. note::
    In case no directory is selected, results are printed to standard output (*STDOUT*, e.g. in the terminal window).



Process a list of links
-----------------------

.. note::
    Beware that there should be a tacit scraping etiquette and that a server may block you after the download of a certain number of pages from the same website/domain in a short period of time.

    In addition, some websites may block the default `user-agent <https://en.wikipedia.org/wiki/User_agent>`_. Thus, *trafilatura* waits a few seconds per default between requests.

    For more information see the `page on downloads <downloads.html>`_.


The following command line arguments are relevant:

-  ``-i`` or ``--input-file`` to select an input list to read links from.

   This option allows for bulk download and processing of a list of URLs from a file listing one link per line. The input list will be read sequentially, only lines beginning with a valid URL will be read. Each line is cut at the first space or tab, so the rest of the line can hold other information which will be discarded.

   The list can also be piped: ``cat list.txt | trafilatura -i /dev/stdin`` (Linux and macOS).

-  ``-o`` or ``--output-dir`` to define a directory to eventually store the results.

   The output directory can be created on demand, but it must be writable.


.. code-block:: bash

    $ trafilatura -i list.txt -o txtfiles/		# output as raw text
    $ trafilatura --xml -i list.txt -o xmlfiles/	# output in XML format
    $ trafilatura --parallel 4 -i list.txt -o txtfiles/	# use 4 threads


.. hint::
    Backup of HTML sources can be useful for archival and further processing:
    
    ``$ trafilatura --input-file links.txt --output-dir converted/ --backup-dir html-sources/ --xml``


.. hint::
    Long batch runs on URL lists or input directories can display a progress bar with ``--progress``. This option requires the optional ``tqdm`` package (``pip install tqdm``):

    ``$ trafilatura --input-file links.txt --output-dir converted/ --progress``

.. versionadded:: 2.4.0
    ``--progress``


Source-based file names
~~~~~~~~~~~~~~~~~~~~~~~

.. versionadded:: 2.4.0

Use ``--name-from-url`` to identify downloaded pages by their output file names:

.. code-block:: bash

    $ trafilatura --input-file links.txt --output-dir converted/ --name-from-url

For example, ``https://www.example.com/page3`` produces
``www.example.com_page3-<url-hash>.txt``. The readable prefix contains the host
and path, with unsafe characters replaced by underscores and a limit of 120
ASCII characters. A 16-character hash of the full URL distinguishes query
strings, sanitized paths, and truncated names. Credentials and query strings
are not included in the readable prefix. The selected output format still
determines the extension.

This option requires ``--output-dir`` and URL extraction input (``--URL``,
``--input-file``, ``--feed``, ``--sitemap``, or ``--explore``). It cannot be
combined with ``--keep-dirs``, local directory input, ``--crawl``, or ``--probe``.
With ``--backup-dir``, the HTML backup uses the same base name with the
``.html.gz`` extension. Processing the same URL again replaces its previous
output and backup. Without this option, the existing naming behavior is unchanged.


Internet Archive
~~~~~~~~~~~~~~~~

Using the option ``--archived`` will trigger queries to the `Internet Archive <https://web.archive.org/>`_ for web pages which could not be downloaded.

There is a fair chance to find archived versions for larger websites, whereas pages of lesser-known websites may not have been preserved there. The retrieval process is slow as it depends on a single web portal only, it is best performed for a relatively small number of URLs.


Link discovery
--------------

Link discovery can be performed over `web feeds <https://en.wikipedia.org/wiki/Web_feed>`_ (Atom, RSS and JSON Feed, mostly for fresh content), `sitemaps <https://en.wikipedia.org/wiki/Sitemaps>`_ for exhaustivity (all potential pages as listed by the owners), and discovery by web crawling (i.e. by following the internal links, more experimental).

Both the homepage and a particular page can be used as input depending on the selected options (e.g. a sitemap or feed URL). The URL is given either as the option's value or with ``-u``/``--URL`` or ``-i``/``--input-file``, not both.

Without ``--list``, the links found in feeds and sitemaps are downloaded and processed, the input URLs themselves are not. Crawled links are printed, not processed, see `web crawling`_ below. Links from feeds and sitemaps are not checked against the ``Disallow`` rules of ``robots.txt``. The ``--list`` option is useful to list URLs prior to processing. This option can be combined with an input file (``-i``) containing a list of sources which will then be processed in parallel.

.. warning::
    .. versionchanged:: 2.4.0
        Without ``--list``, the feed or sitemap URL itself is no longer processed.

For more information please refer to the `tutorial on content discovery <tutorial-corpus.html#content-discovery>`_.

Feeds
~~~~~

.. code-block:: bash

    # automatically detecting feeds starting from the homepage
    $ trafilatura --feed "https://www.dwds.de/" --list

    # already known feed
    $ trafilatura --feed "https://www.dwds.de/api/feed/themenglossar/Corona" --list

    # processing a list in parallel
    $ trafilatura -i mylist.txt --feed --list


.. raw:: html

    <iframe width="560" height="315" src="https://www.youtube-nocookie.com/embed/NW2ISdOx08M?start=406" title="YouTube video player" frameborder="0" allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture" allowfullscreen></iframe>


Youtube tutorial: `Extracting links from web feeds <https://www.youtube.com/watch?v=NW2ISdOx08M&list=PL-pKWbySIRGMgxXQOtGIz1-nbfYLvqrci&index=2&t=398s>`_


Sitemaps
~~~~~~~~

.. code-block:: bash

    # run link discovery through a sitemap for sitemaps.org and store the resulting links in a file
    $ trafilatura --sitemap "https://www.sitemaps.org/" --list > mylinks.txt

    # using an already known sitemap URL
    $ trafilatura --sitemap "https://www.sitemaps.org/sitemap.xml" --list

    # targeting webpages in German
    $ trafilatura --sitemap "https://www.sitemaps.org/" --list --target-language "de"


For more information on sitemap use and filters for lists of links see this blog post: `Using sitemaps to crawl websites <https://adrien.barbaresi.eu/blog/using-sitemaps-crawl-websites.html>`_.


.. raw:: html

    <iframe width="560" height="315" src="https://www.youtube-nocookie.com/embed/uWUyhxciTOs?start=330" title="YouTube video player" frameborder="0" allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture" allowfullscreen></iframe>


Youtube tutorial: `Listing all website contents with sitemaps <https://www.youtube.com/watch?v=uWUyhxciTOs&list=PL-pKWbySIRGMgxXQOtGIz1-nbfYLvqrci&index=3&t=330s>`_


Web crawling
~~~~~~~~~~~~

Selecting the ``--crawl`` option automatically looks for pages by following a fixed number of internal links on the website, starting from the given URL and returning a list of links.

See the `page on web crawling <crawls.html>`_ for more information.


Explore and probe
~~~~~~~~~~~~~~~~~

- ``--explore``: combines sitemap and crawl discovery for broader coverage. Websites whose sitemaps yield no links are crawled, and as with ``--crawl`` the crawled links are printed, not processed.
- ``--probe``: probes pages for extractable content and prints the URLs of those which have some, works best with ``--target-language`` to find pages in a specific language.


URL inspection prior to download and processing
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~


.. code-block:: bash

    # --url-filter selects which seed URLs given with -u or -i get processed
    $ trafilatura --sitemap -i seeds.txt --list --url-filter "sitemaps.org"

To filter the discovered *links* by pattern instead, pass a subpart of the site directly as the sitemap URL. For example, ``--sitemap "https://www.sitemaps.org/de/"`` only lists German-language pages. ``--url-filter`` does not filter individual discovered links, only which seed URLs (from ``-u`` or ``-i``) are processed in the first place.

For more information on sitemap use and filters for lists of links see this blog post: `Using sitemaps to crawl websites <https://adrien.barbaresi.eu/blog/using-sitemaps-crawl-websites.html>`_ and this `tutorial on link filtering <tutorial-corpus.html#link-filtering>`_.


Exit codes
----------

- ``0``: success, including inputs without extractable content and local files or STDIN input rejected for their size.
- ``1``: some inputs could not be downloaded or read (downloads rejected for their size count as failed), ``--feed`` or ``--sitemap`` found no links for some of them, no valid input URL is left (also for an empty input list), or the output directory cannot be written.
- ``126``: more than 99% of the inputs could not be downloaded (also when ``--crawl``, ``--probe`` or ``--explore`` cannot fetch the start pages).
- ``2``: invalid arguments, for example a missing input file, a malformed ``--config-file``, ``--parallel 0``, or ``--feed`` without a URL.

.. versionchanged:: 2.4.0
    A malformed config file exits with code 2.


Deprecations
------------

See the `deprecations and migration <deprecations.html>`_ page for a full list of deprecated CLI arguments and migration instructions.



Further information
-------------------


.. hint::
    See also `how to modify the default settings <settings.html>`_.


For all usage instructions see ``trafilatura -h``:

.. program-output:: trafilatura -h

.. seealso::
    `Settings and customization <settings.html>`_, `Python usage <usage-python.html>`_

