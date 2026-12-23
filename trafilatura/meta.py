"""
Meta-functions to be applied module-wide.
"""

import gc

from courlan.meta import clear_caches as reset_caches_courlan
from htmldate.meta import reset_caches as reset_caches_htmldate

from .deduplication import LRU_TEST, _vector_to_add, is_similar_domain
from .downloads import _load_cookie_file
from .readability_lxml import _attribute_weight
from .utils import line_processing, return_printables_and_spaces, trim
from .xpaths import _discard_class, _hidden_class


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
    _discard_class.cache_clear()
    _hidden_class.cache_clear()
    # garbage collection
    gc.collect()
