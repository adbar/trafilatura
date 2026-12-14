"""
Meta-functions to be applied module-wide.
"""

import gc

from courlan.meta import clear_caches as reset_caches_courlan
from htmldate.meta import reset_caches as reset_caches_htmldate

from .core import _warn_documents_missing
from .deduplication import LRU_TEST, _vector_to_add, is_similar_domain
from .documents import _converter, documents_available
from .downloads import _load_cookie_file
from .readability_lxml import _attribute_weight
from .utils import line_processing, return_printables_and_spaces, trim


def reset_caches() -> None:
    """Reset all known LRU caches used to speed up processing.
    This may release some memory."""
    # handles htmldate and charset_normalizer
    reset_caches_htmldate()
    # courlan
    reset_caches_courlan()
    # own
    is_similar_domain.cache_clear()
    line_processing.cache_clear()
    return_printables_and_spaces.cache_clear()
    trim.cache_clear()
    LRU_TEST.clear()
    _vector_to_add.cache_clear()
    _attribute_weight.cache_clear()
    _load_cookie_file.cache_clear()
    # the docling converter holds the loaded backends
    _converter.cache_clear()
    documents_available.cache_clear()
    _warn_documents_missing.cache_clear()
    # garbage collection
    gc.collect()
