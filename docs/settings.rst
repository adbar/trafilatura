Settings and customization
==========================

.. meta::
    :description lang=en:
        Tailor Trafilatura to your needs. Its modular design and configuration options allow for
        extensive customization. See examples for Python and the command-line.


Tailor Trafilatura to your needs, its modular design and configuration options allow for extensive customization. In a nutshell, there are two main files which can be edited in order to modify the default download and extraction behavior:

1. ``settings.cfg`` — user-facing configuration: download timeouts, extraction thresholds, deduplication. Safe to override with a custom file.
2. ``settings.py`` — package-wide constants and element lists. Editing requires reinstalling the package (advanced).


Configuration file
------------------

Text extraction can be parametrized by providing a custom configuration file which overrides the standard settings. Useful adjustments include download parameters, minimal extraction length, or de-duplication settings.


File structure
^^^^^^^^^^^^^^

The default file included in the package is `settings.cfg <https://github.com/adbar/trafilatura/blob/master/trafilatura/settings.cfg>`_:

.. literalinclude:: ../trafilatura/settings.cfg
    :language: ini

The settings in detail:

- Download
   * ``DOWNLOAD_TIMEOUT`` the time (in seconds) before requests are dropped, for each attempt. A higher value can also mean longer waits between `retries <downloads.html#simple-downloads>`_
   * ``SLEEP_TIME`` time between requests (in seconds, higher is better to avoid detection)
   * ``USER_AGENTS`` (one per line, a random one is picked for each request) and ``COOKIE`` for HTTP requests
   * ``COOKIE_FILE`` path to a ``cookies.txt`` file in Netscape format, only the cookies matching each URL's domain and path are sent. Takes precedence over ``COOKIE``
   * ``SSRF_PROTECTION`` block requests to non-public IP addresses, set to ``off`` for intranet use cases. Inactive when a proxy is configured, and for pycurl downloads when a proxy is set by environment variables such as ``https_proxy``: hosts listed in ``no_proxy`` (e.g. ``169.254.169.254``) are then reached unchecked
   * ``INSECURE_SSL_FALLBACK`` retry without certificate verification after an SSL error. This keeps sites with broken certificates reachable but lets an attacker on the network path read or alter the download, including a configured ``COOKIE``. Set to ``off`` to refuse unverified connections
- Input (downloads and command-line tool)
   * ``MAX_FILE_SIZE`` maximum acceptable size of input (in bytes). ``extract()`` does not check the size of its input, except compressed input, capped at this size once decompressed. Sitemaps can always reach 50 MiB (52428800 bytes), the size allowed by the sitemap protocol
   * ``MIN_FILE_SIZE`` minimum acceptable size of input (in bytes)
- Extraction
   * ``MIN_EXTRACTED_SIZE`` acceptable size in characters (used to trigger fallbacks)
   * ``MIN_OUTPUT_SIZE`` absolute acceptable minimum for main text output
   * ``MIN_OUTPUT_COMM_SIZE`` works the same for comment extraction, a document is only discarded if both the main text and the comments are below their minimum
   * ``MAX_TREE_SIZE`` discard documents whose output has more top-level elements than this number, checked once the extraction is done (empty means no limit)
- Deduplication (not active by default)
   * ``MIN_DUPLCHECK_SIZE`` minimum size in characters to run deduplication on
   * ``MAX_REPETITIONS`` maximum number of duplicates allowed
- Metadata
   * ``EXTENSIVE_DATE_SEARCH`` set to ``off`` to deactivate ``htmldate``'s opportunistic search (lower recall, higher precision)
- Navigation
   * ``EXTERNAL_URLS`` set to ``on`` to also take URLs from other websites in feeds and sitemaps (CLI mode)
   * ``MAX_REDIRECTS`` maximum number of `URL redirections <https://en.wikipedia.org/wiki/URL_redirection>`_ to be followed. Set to 0 to not follow any redirection.

.. warning::
    .. versionchanged:: 2.3.0
        Requests to non-public addresses such as ``localhost`` are blocked by default, see ``SSRF_PROTECTION``.

.. versionadded:: 2.4.0
    ``COOKIE_FILE``

.. versionchanged:: 2.4.0
    ``EXTRACTION_TIMEOUT`` removed, it had no effect.

.. versionadded:: 2.3.0
    ``INSECURE_SSL_FALLBACK``, the retry without certificate verification was not configurable before.

.. versionchanged:: 2.0.0
    ``MAX_TREE_SIZE`` replaces the ``max_tree_size`` argument, which raises an error.


Using a custom file on the command-line
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

With the ``--config-file`` option, followed by the file name or path. Values missing from the custom file fall back to the defaults.


Adapting settings in Python
^^^^^^^^^^^^^^^^^^^^^^^^^^^

The standard `settings file <https://github.com/adbar/trafilatura/blob/master/trafilatura/settings.cfg>`_ can be modified, or a custom configuration file can be provided with the ``config`` parameter to the ``bare_extraction()`` and ``extract()`` functions.

In the following, a single default value is changed, which has an immediate effect on extraction. The resulting text is indeed too short and ends up being discarded. On the contrary, lowering default values can trigger a more opportunistic extraction.

.. doctest::

    # load necessary functions and data
    >>> from copy import deepcopy
    >>> from trafilatura import extract
    >>> from trafilatura.settings import DEFAULT_CONFIG

    # a very short HTML file
    >>> my_html = "<html><body><p>Text.</p></body></html>"

    # load the configuration and change the minimum output length
    >>> my_config = deepcopy(DEFAULT_CONFIG)
    >>> my_config['DEFAULT']['MIN_OUTPUT_SIZE'] = '1000'

    # apply new settings, extraction will fail (returns None)
    >>> extract(my_html, config=my_config)

    # default extraction works
    >>> extract(my_html)
    'Text.'


Alternatively, for persistent or shared settings, load a custom configuration file where all necessary values have been specified:

.. code-block:: python

    # load the required functions
    >>> from trafilatura import extract
    >>> from trafilatura.settings import use_config

    # load the new settings by providing a file name
    >>> newconfig = use_config("myfile.cfg")

    # use with a previously downloaded document
    >>> extract(downloaded, config=newconfig)

    # provide a file name directly (can be slower)
    >>> extract(downloaded, settingsfile="myfile.cfg")


.. note::
    Useful adjustments include download parameters, minimal extraction length, or de-duplication settings.
    User agent settings can also be specified in a custom ``settings.cfg`` file.


Package settings
----------------

For further configuration it is possible to edit package-wide variables contained in the `settings.py <https://github.com/adbar/trafilatura/blob/master/trafilatura/settings.py>`_ file provided with Trafilatura.

These settings notably include:

- Lists of HTML elements to accept or to discard
- Configuration of parallel processing
- Further download and deduplication settings
- Files written in CLI mode

Here is how to change them:

1. Find the locally installed version of the package or `clone the repository <https://docs.github.com/en/repositories/creating-and-managing-repositories/cloning-a-repository>`_
2. Edit ``settings.py``
3. Reinstall the package locally: ``pip install --no-deps -U .`` in the home directory of the cloned repository

.. warning::
    These changes will be overwritten when upgrading the package. Consider using the ``Extractor`` object or in-place list modification (below) for changes that should survive upgrades.

These remaining variables greatly alter the functioning of the package!


Adapting element lists in Python
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Some of these variables are Python lists which can also be adapted on the fly, without editing and reinstalling the package. This is convenient to discard or keep particular HTML elements, e.g. for documents which are not news articles. The lists ``MANUALLY_CLEANED`` (elements removed along with their content) and ``MANUALLY_STRIPPED`` (elements whose tags are removed but whose text is kept) have to be modified **in place**, so that the changes are seen by the extraction functions:

.. code-block:: python

    >>> from trafilatura import extract
    >>> from trafilatura.settings import MANUALLY_CLEANED, MANUALLY_STRIPPED

    # discard additional elements along with their content
    >>> MANUALLY_CLEANED.append("section")

    # remove the tags of additional elements but keep their text
    >>> MANUALLY_STRIPPED.append("u")

    # keep elements which are discarded by default
    >>> MANUALLY_CLEANED.remove("aside")

    # the changes affect all subsequent extractions
    >>> extract(my_document)


.. warning::
    Use the in-place methods ``.append()``, ``.remove()`` or ``.extend()``. Reassigning the names (e.g. ``MANUALLY_CLEANED = [...]``) only rebinds the local variable and has no effect on extraction. These lists are global to the process, so the change applies to all following extractions.


.. hint::
    Most extraction parameters and options can be defined in an ``Extractor`` object which is then passed to the extraction functions instead of the arguments and (in some cases) instead of the config file. See `function parameters <usage-python.html#function-parameters>`_ for an example.

.. seealso::
    `Python usage <usage-python.html>`_, `Command-line usage <usage-cli.html>`_
