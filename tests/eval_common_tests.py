"""
Unit tests for the shared eval scorer (tests/eval_common.py).
"""

import gzip
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from eval_common import (
    MAX_CHUNKS,
    ConfusionMatrix,
    count_item,
    load_evaldata,
    norm,
    read_corpus,
    read_document,
    resolve,
    run_and_count,
    validate,
)

HERE = os.path.dirname(os.path.abspath(__file__))
ITEM = {"file": "a.html", "with": ["x"], "without": ["y"]}


def test_real_corpus_is_well_formed():
    "A malformed evaldata.json edit must fail the default suite, not just the CI gate leg."
    validate(load_evaldata(HERE), require_lang=True)


def test_eval_dir_holds_only_annotated_gz_pages():
    "A page added as plain .html, or left without annotation, would escape the checks."
    files = {item["file"] for item in load_evaldata(HERE).values()}
    assert {f for f in os.listdir(os.path.join(HERE, "eval")) if not f.endswith(".html.gz") or f not in files} == set()


def test_validate_rejects_empty_or_non_dict_corpus():
    with pytest.raises(ValueError):
        validate({})
    with pytest.raises(ValueError):
        validate([ITEM])


def test_load_evaldata_reports_a_missing_file_as_such(tmp_path):
    "A typo'd path must not be reinterpreted as a directory holding evaldata.json."
    with pytest.raises(FileNotFoundError):
        load_evaldata(str(tmp_path / "typo.json"))


def test_validate_accepts_well_formed_corpus():
    validate({"url": ITEM})
    validate({"url": {**ITEM, "date": "2022-11-29"}})
    validate({"url": {**ITEM, "with": ["\u0915\u094d\u200d\u0937"]}})  # zero-width joiner kept


def test_validate_rejects_missing_file():
    with pytest.raises(ValueError):
        validate({"url": {"file": "", "with": [], "without": []}})


@pytest.mark.parametrize(
    "item",
    [
        {**ITEM, "with": [None]},  # non-string chunk
        {"file": "a.html", "with": ["x"]},  # missing 'without'
        {**ITEM, "with": "x"},  # string instead of list
        {**ITEM, "with": [" "]},  # blank chunk always matches
        {**ITEM, "with": []},  # nothing to score
        {**ITEM, "with": [str(n) for n in range(MAX_CHUNKS + 1)]},  # over the annotation bound
        {**ITEM, "with": ["x", " x "]},  # duplicate double-counts
        {**ITEM, "with": ["hello world"], "without": ["world"]},  # unsatisfiable
        {**ITEM, "with": ["soft\u00adhyphen"]},  # format character never in output
        {**ITEM, "with": ["cafe\u0301"]},  # not NFC
        {**ITEM, "with": ["icon\ue001glyph"]},  # private-use character never in output
        {**ITEM, "title": "soft\u00adhyphen"},  # title never matched
        {**ITEM, "author": ["A", "cafe\u0301"]},  # author list not NFC
        {**ITEM, "tags": ["Klima\u00adwandel"]},  # tag never matched
        {**ITEM, "categories": ["cafe\u0301"]},  # category not NFC
        {**ITEM, "date": "2022-29-11"},  # month out of range
        {**ITEM, "date": "2022-11-1"},  # not zero-padded
        {**ITEM, "date": "2022-01.26"},  # wrong separator
        {**ITEM, "lang": "de-DE"},  # region subtag
        {**ITEM, "lang": "DE"},  # upper case
        {**ITEM, "lang": ""},  # empty
    ],
)
def test_validate_rejects_malformed_item(item):
    with pytest.raises(ValueError):
        validate({"url": item})


def test_validate_requires_lang_on_request():
    validate({"url": ITEM})  # external annotation files may omit it
    with pytest.raises(ValueError, match="lang"):
        validate({"url": ITEM}, require_lang=True)
    validate({"url": {**ITEM, "lang": "pap"}}, require_lang=True)


def test_validate_names_the_invisible_character():
    with pytest.raises(ValueError, match=r"soft\\xadhyphen"):
        validate({"url": {**ITEM, "with": ["x", "soft\u00adhyphen"]}})


def test_norm_collapses_whitespace():
    assert norm("hello   world\n\n") == "hello world"


def test_count_item_matches_both_sides():
    item = {"with": ["hello world", "second chunk"], "without": ["boiler plate"]}
    assert count_item(item, "hello world text second chunk here") == (2, 0, 0, 1)


def test_count_item_whitespace_normalized():
    item = {"with": ["hello   world"], "without": []}
    assert count_item(item, "prefix hello world suffix") == (1, 0, 0, 0)


def test_count_item_canonicalizes_output():
    item = {"with": ["Klimawandel", "caf\u00e9"], "without": []}
    assert count_item(item, "Klima\u00adwandel cafe\u0301") == (2, 0, 0, 0)


def test_read_corpus_rejects_unresolvable_file(tmp_path):
    with pytest.raises(ValueError):
        read_corpus(str(tmp_path), {"url": {"file": "does-not-exist.html"}})


def test_resolve_prefers_cache_over_eval(tmp_path):
    "corpus_sha and every document read depend on this lookup order."
    for subdir in ("cache", "eval"):
        (tmp_path / subdir).mkdir()
        (tmp_path / subdir / "a.html").write_bytes(f"<html>{subdir}</html>".encode())
    assert resolve(str(tmp_path), "a.html") == str(tmp_path / "cache" / "a.html")
    assert read_document(str(tmp_path), "a.html") == b"<html>cache</html>"
    assert resolve(str(tmp_path), "missing.html") is None
    assert read_document(str(tmp_path), "missing.html") is None


def test_read_gunzips_gz_files(tmp_path):
    (tmp_path / "eval").mkdir()
    (tmp_path / "eval" / "a.html.gz").write_bytes(gzip.compress(b"<html>a</html>"))
    assert read_document(str(tmp_path), "a.html.gz") == b"<html>a</html>"
    assert read_corpus(str(tmp_path), {"url": {"file": "a.html.gz"}}) == {"url": ("eval/a.html.gz", b"<html>a</html>")}


def test_count_item_counts_a_false_positive():
    item = {"with": ["hello world"], "without": ["boiler plate", "imprint"]}
    assert count_item(item, "hello world and boiler plate") == (1, 1, 0, 1)


def test_count_item_none_result_counts_as_full_miss():
    item = {"with": ["a", "b"], "without": ["c"]}
    assert count_item(item, None) == (0, 0, 2, 1)


def test_count_item_non_string_result_counts_as_full_miss():
    item = {"with": ["a", "b"], "without": ["c"]}
    assert count_item(item, 123) == (0, 0, 2, 1)


def test_confusion_matrix_add_accumulates():
    cm = ConfusionMatrix()
    cm.add((2, 1, 0, 3))
    cm.add((1, 0, 1, 2))
    assert (cm.tp, cm.fp, cm.fn, cm.tn) == (3, 1, 1, 5)


def test_confusion_matrix_f1_matches_hand_computation():
    cm = ConfusionMatrix()
    cm.add((1, 0, 1, 2))
    assert cm.f1() == pytest.approx(2 / 3)


def test_confusion_matrix_f1_guarded_on_empty():
    assert ConfusionMatrix().f1() == 0.0


def test_confusion_matrix_scores_zero_on_empty():
    assert ConfusionMatrix().scores() == (0.0, 0.0, 0.0, 0.0)


def test_confusion_matrix_scores_order_matches_hand_computation():
    "Asymmetric counts so no two metrics coincide; METRICS labels these positions."
    cm = ConfusionMatrix()
    cm.add((6, 2, 3, 8))
    precision, recall, accuracy, f1 = 6 / 8, 6 / 9, 14 / 19, 12 / 17
    assert cm.scores() == pytest.approx((precision, recall, accuracy, f1))


def test_run_and_count_scores_a_successful_run():
    item = {"with": ["hello world"], "without": ["boiler plate"]}
    result, counts, err = run_and_count(lambda htmlbinary: "hello world here", b"", item)
    assert result == "hello world here"
    assert counts == (1, 0, 0, 1)
    assert err is None


def test_run_and_count_treats_a_crash_as_a_full_miss():
    item = {"with": ["a", "b"], "without": ["c"]}

    def boom(htmlbinary):
        raise RuntimeError("synthetic failure")

    result, counts, err = run_and_count(boom, b"", item)
    assert result is None
    assert counts == (0, 0, 2, 1)
    assert isinstance(err, RuntimeError)
