"""Synthetic pages where every word is unique, so any word repeated in the output is a duplicate."""

import itertools
import re
from collections import Counter

import pytest

from trafilatura import extract

# each @ becomes a unique word
INLINE = {
    "a": '<a href="/x">@ @</a>',
    "b": "<b>@ @</b>",
    "br": "<br/>",
    "code": "<code>@</code>",
    "em": "<em>@ @</em>",
    "img": '<img src="/x.png" alt="@ @"/>',
    "span": "<span>@ @</span>",
    "sup": "<sup>@</sup>",
    "a_code": '<a href="/x"><code>@</code></a>',
    "b_code": "<b><code>@</code></b>",
}
# {} is replaced by a run of text with inline elements
BLOCKS = {
    "p": "<p>{}</p>",
    "div": "<div>{}</div>",
    "span_p": '<span data-as="p">{}</span>',
    "span_p_holds_p": '<span data-as="p">{}<p>{}</p></span>@ @ @',
    "span_p_then_p": '<span data-as="p">{}</span><p>{}</p>@ @ @',
    "li": "<ul><li>{}</li><li>{}</li></ul>@ @ @",
    "nested_li": "<ul><li>{}<ul><li>{}</li><li>@ @ @</li></ul></li></ul>",
    "p_in_li": "<ul><li><p>{}</p></li><li>@ @</li></ul>@ @ @",
    "table_in_li": "<ul><li>@ @<table><tr><td>{}</td></tr></table></li></ul>@ @ @",
    "blockquote_in_li": "<ul><li><blockquote><p>{}</p></blockquote>@ @ @</li><li>@ @</li></ul>@ @ @",
    "ol": "<ol><li>{}</li><li>@ @ @</li></ol>@ @ @",
    "table": "<table><tr><th>@</th><th>@</th></tr><tr><td>{}</td><td>@ @</td></tr></table>@ @ @",
    "table_in_td": "<table><tr><td><table><tr><td>{}</td><td>@ @</td></tr></table>@ @ @</td><td>@ @</td></tr></table>@ @ @",
    "caption": "<table><caption><p>{}</p></caption><tr><td>@ @</td><td>@ @</td></tr></table>@ @ @",
    "blockquote": "<blockquote><p>{}</p></blockquote>@ @ @",
    "pre": "<p>{}</p><pre>@ @ @</pre>@ @ @",
    "figure": '<figure><img src="/f.png" alt="@ @"/><figcaption>{}</figcaption></figure>@ @ @',
    "figure_then_p": '<figure><img src="/f.png" alt="@ @"/><figcaption>{}</figcaption></figure>@ @ @<p>{}</p>',
    "hidden": "<p>{}</p><div style='display:none'>" + "@ " * 60 + "</div>",
    "h2": "<h2>@ @ {}</h2>@ @ @",
}
WRAPPERS = {
    "bare": "{}",
    "nested": '<div class="page"><div class="col"><main><div class="content">{}</div></main></div></div>',
    "article": "<main id='content'><article>{}</article><p>@ @ @</p></main>",
    "comments": "<main id='content'><article><p>" + "@ " * 30 + "</p></article>"
    "<div id='comments'><ol class='commentlist'><li class='comment'>{}</li></ol></div></main>",
}
CONFIGS = {
    "markdown": {"output_format": "markdown", "include_formatting": True, "include_links": True, "include_images": True},
    "recall": {"favor_recall": True},
    "precision": {"favor_precision": True},
    "fast": {"fast": True},
    "fast_recall": {"fast": True, "favor_recall": True},
}
FILLER = ("<p>" + "@ " * 25 + "</p>") * 3
# precision drops these short pages entirely, which would make the test pass vacuously
EMPTY = {
    ("span_p", "a", True, "nested", "precision"),
    ("li", "a", True, "nested", "precision"),
    ("nested_li", "a", True, "bare", "precision"),
    ("nested_li", "a", True, "nested", "precision"),
}


def _repeated(result):
    return [w for w, c in Counter(re.findall(r"w\d+x", result)).items() if c > 1]


def _assert_unique(result):
    assert not (repeated := _repeated(result)), repeated[:5]
    return re.findall(r"w\d+x", result)


def _html(body):
    ids = itertools.count()
    return re.sub("@", lambda _: f"w{next(ids)}x", f"<html><body>{body}</body></html>")


def _page(block, inline, wrapper, short):
    run = f"@ @ @ @ {INLINE[inline]} @ @ @ {INLINE[inline]} @ @ @ @."
    body = BLOCKS[block].replace("{}", run)
    if not short:
        body = FILLER + body + FILLER
    return _html(WRAPPERS[wrapper].replace("{}", body))


@pytest.mark.parametrize("block,wrapper", list(itertools.product(BLOCKS, WRAPPERS)))
def test_no_repeated_words(block, wrapper):
    failures = []
    for inline, short in itertools.product(INLINE, (False, True)):
        page = _page(block, inline, wrapper, short)
        for config, options in CONFIGS.items():
            key = (block, inline, short, wrapper, config)
            result = extract(page, **options)
            if key in EMPTY:
                failed = result is not None
            else:
                failed = not result or bool(_repeated(result))
            if failed:
                failures.append(key)
    assert not failures, failures


@pytest.mark.parametrize("fast", [False, True])
@pytest.mark.parametrize(
    "run,expected",
    [
        (
            "Mira builds <b><code>sampleAlpha</code></b> inside <b><code>sampleBeta</code></b> today.",
            "Mira builds **`sampleAlpha`** inside **`sampleBeta`** today.",
        ),
        (
            "Useful <a href='/guide'><code>guideMarker</code></a> inside prose remains linked.",
            "Useful [`guideMarker`](/guide) inside prose remains linked.",
        ),
        (
            "Mira builds <b><code>sampleAlpha</code></b> inside <b><code>sampleAlpha</code></b> today.",
            "Mira builds **`sampleAlpha`** inside **`sampleAlpha`** today.",
        ),
    ],
    ids=["bold-code", "linked-code", "genuine-repeat"],
)
def test_recovered_inline_content_kept_once(run, expected, fast):
    "Recovery keeps formatting, missing outside text and distinct source occurrences."
    page = _html(f"<main id='content'><article><div>{run}</div></article><p>Outside marker stays.</p></main>")
    assert extract(page, fast=fast, **CONFIGS["markdown"]) == expected + "\n\nOutside marker stays."


CONTAINERS = {
    "inline-code": (
        (
            "Install the package with <code>pip install foo</code> and then run <code>foo --help</code> to start."
            "<p>The <code>--verbose</code> flag prints every step.</p>"
        ),
        [
            "Install the package with",
            "pip install foo and then run foo --help to start.",
            "The --verbose flag prints every step.",
        ],
    ),
    "line-breaks": (
        (
            "<span>Opening hours: Monday to Friday<br/>Saturday until noon<br/>Closed on Sundays.</span>"
            "<p>Call us for appointments<br/>or write an email.</p>"
        ),
        [
            "Opening hours: Monday to Friday",
            "Saturday until noon",
            "Closed on Sundays.",
            "Call us for appointments",
            "or write an email.",
        ],
    ),
}


@pytest.mark.parametrize("tail", ["", "Parking is free for customers."])
@pytest.mark.parametrize("name", CONTAINERS)
def test_recovered_container_not_repeated(name, tail):
    "A recovered container leaves out the text the main pass already took and keeps the rest."
    content, lines = CONTAINERS[name]
    page = _html(f"<main><div class='content'>{content}{tail}</div></main>")
    result = extract(page, **CONFIGS["recall"])
    assert Counter(result.split()) == Counter(" ".join([*lines, tail]).split())


@pytest.mark.parametrize("favor_recall", [False, True])
def test_recovered_image_not_repeated(favor_recall):
    "An image block outside the frame is not recovered when the image is already in the output."
    img = '<img src="/a.png" alt="alpha chart"/>'
    page = _html(f"<article><p>Short intro text here.</p><p>{img}</p></article><p>{img}</p>")
    result = extract(page, output_format="markdown", include_images=True, favor_recall=favor_recall)
    assert result.count("a.png") == 1


LOOSE_TEXT = " ".join(f"Loose sentence {i} goes on with new words." for i in range(8))


def test_recovered_container_around_consumed_frame():
    "A recovered container leaves out a frame the main pass emitted whole and keeps the words around it apart."
    article = "<article><blockquote><img src='/pic.jpg' alt='pic'/></blockquote><p>Short body.</p><p>Some <code>x()</code> here</p></article>"
    page = _html(f"<main><div>Lead text.{article}{LOOSE_TEXT}</div></main>")
    result = extract(page, output_format="markdown", fast=True, favor_recall=True, include_images=True)
    assert result.count("pic.jpg") == 1
    assert "Lead text. Loose sentence 0" in result


def test_recovered_container_keeps_text_matching_other_output():
    "A container text equal to an unrelated emitted string is not taken for a copy of it."
    page = _html(f"<main><div>Yes<article><code>Yes</code><p>Body.</p></article> {LOOSE_TEXT}</div></main>")
    result = extract(page, fast=True, favor_recall=True)
    assert Counter(re.findall(r"\w+", result))["Yes"] == 2


@pytest.mark.parametrize("before", [False, True])
def test_recovered_container_keeps_moved_tail(before):
    "A tail passed on to a removed sibling during recovery is kept, the emitted text is not repeated."
    article = "<article><code>x</code><p>Body <b>bold</b>.</p> Tail marker.</article>"
    content = LOOSE_TEXT + article if before else article + LOOSE_TEXT
    page = _html(f"<main><div>{content}</div></main>")
    words = Counter(re.findall(r"\w+", extract(page, fast=True, favor_recall=True, include_formatting=True)))
    assert words["marker"] == 1
    assert words["Body"] == 1


def test_recovered_container_drops_moved_block_tail():
    "The tail of a block the main pass moved into the output is not recovered again."
    article = "<article><p>Short intro.</p><div>Div text that stays as it is.</div>Tail after the block.</article>"
    page = _html(f"<main><div>{LOOSE_TEXT}{article}</div></main>")
    words = Counter(re.findall(r"\w+", extract(page, favor_recall=True)))
    assert words["Tail"] == 1


@pytest.mark.parametrize("fast", [False, True])
def test_recovered_forum_post_kept_once(fast):
    "A quoted post in a thread list, followed by a reply with only a heading, is not recovered twice."
    page = _html(
        "<div><ol><li><div><div class='content'><div><blockquote>"
        "Hello, can anyone advise me on this? I need help with the setup.<br/>"
        "It would be great if you could point me to a free tool. Thanks"
        "</blockquote></div></div></div></li><li><div><h2>Re:</h2></div></li></ol></div>"
    )
    result = extract(page, fast=fast, favor_recall=True)
    assert result.count("point me to a free tool") == 1
    assert result.count("I need help with the setup") == 1


@pytest.mark.parametrize("fast", [False, True])
def test_recovery_prunes_with_consumed_text(fast):
    "The text the main pass took still counts when recovery decides to prune boilerplate."
    links = "".join(f"<li><a href='/{j}'>Link {j}</a></li>" for j in range(8))
    widgets = "".join(f"<li><h2>Widget {i}</h2><ul>{links}</ul></li>" for i in range(6))
    page = _html(
        "<div id='content'><div class='post'><h2>Title of the post</h2>"
        "<p>First short line of the post, with a few more words.</p><p>Second short line of the post.</p>"
        f"<p>Third line.</p></div></div><div id='sidebar'><ul>{widgets}</ul><p>Sidebar note on this site.</p></div>"
    )
    result = extract(page, fast=fast, favor_precision=True)
    assert "Third line." in result
    assert "Sidebar note" not in result


SIDEBAR = (
    "<div class='sidebar'>"
    + "".join(f"<p>{' '.join(f's{n}x' for n in range(i, i + 40))}</p>" for i in range(0, 480, 40))
    + "</div>"
)


@pytest.mark.parametrize("config", ["markdown", "precision"])
@pytest.mark.parametrize("wrapper", ["nested", "article"])
@pytest.mark.parametrize("block", ["p_in_li", "blockquote_in_li", "table_in_li"])
def test_over_pruned_page_not_repeated(block, wrapper, config):
    "A sidebar holding most of the text trips the over-pruning guard, recovery still skips consumed elements."
    page = _page(block, "br", wrapper, True).replace("</body>", SIDEBAR + "</body>")
    result = extract(page, **CONFIGS[config])
    assert result
    assert _assert_unique(result)


@pytest.mark.parametrize("frame", ["article", "main"])
@pytest.mark.parametrize("inline", ["a", "b", "code", "em"])
def test_inline_only_frame_kept(frame, inline):
    "A non-div frame holding a single formatted text run must not lose it to a sidebar."
    run = f"{INLINE[inline]} @ @ @ {INLINE[inline]} @ @ @ @. " * 3
    result = extract(_html(f"<{frame}>{run}</{frame}><div>{FILLER}</div>"), **CONFIGS["markdown"])
    assert result
    assert "w0x" in result


@pytest.mark.parametrize("config", CONFIGS)
@pytest.mark.parametrize("child", ["<br/>", "<p>@ @ @ @ @ @ @ @ @ @.</p>"])
def test_frame_lead_text_kept(config, child):
    "The frame's own text before its first child is part of the content (Blogger post bodies)."
    sentence = "@ @ @ @ @ @ @ @ @ @. " * 3
    body = f'<div class="post-body entry-content">{sentence}{child}{FILLER}</div>'
    result = extract(_html(body), **CONFIGS[config])
    assert result
    assert _assert_unique(result)[0] == "w0x"


@pytest.mark.parametrize("config", [{}, CONFIGS["fast"], CONFIGS["recall"], CONFIGS["precision"]])
@pytest.mark.parametrize("tag,cls", [("ol", "commentlist"), ("ul", "comment-list")])
def test_short_article_comment_list_not_repeated(tag, cls, config):
    "Replies of a captured comment list appear once, even when the article is too short."
    replies = "".join("<li><p>" + "@ " * 25 + "</p></li>" for _ in range(8))
    body = f"<article><p>@ @ @ @ @ @ @ @ @ @.</p></article><{tag} class='{cls}'>{replies}</{tag}>"
    result = extract(_html(body), **config)
    assert result
    assert len(_assert_unique(result)) == body.count("@")
