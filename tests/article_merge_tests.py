# pylint:disable-msg=W1401
"""
Tests for the recall-mode merge of top-level <article> elements (GH#1245).
"""

from trafilatura import extract

SECTION_TEXT = {
    "First": "Anatomia: o que sao os gluteos. " * 12,
    "Second": "Que desportos ajudam a fortalecer os gluteos. " * 12,
    "Third": "E a nutricao, o que muda no treino. " * 12,
}


def _sectioned_articles_html() -> str:
    "A guide split into several top-level <article> elements, one per section (#1245)."
    sections = "".join(
        f"<div class='grid'><article class='section'><h2>{name} section</h2><p>{text}</p></article></div>"
        for name, text in SECTION_TEXT.items()
    )
    return f"<html><body><main><div class='page'>{sections}</div></main></body></html>"


def test_recall_merges_top_level_articles():
    "GH#1245: a document split into several top-level <article> elements keeps only the \
    first section, recall mode has to merge the others in document order."
    result = extract(_sectioned_articles_html(), favor_recall=True)
    for name, text in SECTION_TEXT.items():
        assert name in result, f"{name} section missing"
        assert text.strip() in result
    # document order, not the order the merge happens to collect them in
    assert result.index("First section") < result.index("Second section") < result.index("Third section")


def test_article_merge_stays_out_of_default_mode():
    "GH#1245 is recall-only: the default and the fast paths keep the first article alone."
    for kwargs in ({}, {"fast": True}, {"favor_precision": True}):
        result = extract(_sectioned_articles_html(), **kwargs)
        assert "First section" in result, kwargs
        assert "Second section" not in result, kwargs
        assert "Third section" not in result, kwargs


def test_article_merge_leaves_nested_articles_alone():
    "Only top-level articles are merged: a nested <article> comes with its parent, once."
    nested = (
        "<html><body><main><div class='page'>"
        f"<div><article class='section'><h2>Outer section</h2><p>{SECTION_TEXT['First']}</p>"
        f"<article class='section'><h2>Inner section</h2><p>{SECTION_TEXT['Second']}</p></article>"
        "</article></div>"
        f"<div><article class='section'><h2>Last section</h2><p>{SECTION_TEXT['Third']}</p></article></div>"
        "</div></main></body></html>"
    )
    result = extract(nested, favor_recall=True)
    assert result.count("Inner section") == 1
    assert "Last section" in result
