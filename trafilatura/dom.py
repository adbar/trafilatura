from typing import TYPE_CHECKING

# type-check against the lxml shim: mypy targets Python 3.10, which turbohtml does not support
if TYPE_CHECKING:
    from ._lxml import (
        Element,
        HtmlElement,
        SubElement,
        XPath,
        _Element,
        document_context,
        document_fromstring,
        fragment_fromstring,
        from_lxml,
        fromstring,
        strip_elements,
        strip_tags,
        to_lxml,
        to_lxml_html,
        tostring,
    )

    TURBOHTML: bool
else:
    try:
        from turbohtml.etree import (
            Element,
            ElementView,
            SubElement,
            XPath,
            document_context,
            document_fromstring,
            fragment_fromstring,
            from_lxml,
            fromstring,
            strip_elements,
            strip_tags,
            to_lxml,
            to_lxml_html,
            tostring,
        )
    except ImportError:
        from ._lxml import (
            Element,
            HtmlElement,
            SubElement,
            XPath,
            _Element,
            document_context,
            document_fromstring,
            fragment_fromstring,
            from_lxml,
            fromstring,
            strip_elements,
            strip_tags,
            to_lxml,
            to_lxml_html,
            tostring,
        )

        TURBOHTML = False
    else:
        HtmlElement = _Element = ElementView
        TURBOHTML = True


__all__ = [
    "TURBOHTML",
    "Element",
    "HtmlElement",
    "SubElement",
    "XPath",
    "_Element",
    "document_context",
    "document_fromstring",
    "fragment_fromstring",
    "from_lxml",
    "fromstring",
    "strip_elements",
    "strip_tags",
    "to_lxml",
    "to_lxml_html",
    "tostring",
]
