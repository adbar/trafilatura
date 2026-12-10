"""
Unit tests for the shared eval scorer (tests/eval_common.py).
"""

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


def test_real_corpus_is_well_formed():
    "A malformed evaldata.json edit must fail the default suite, not just the CI gate leg."
    validate(load_evaldata(os.path.dirname(os.path.abspath(__file__))), require_lang=True)


def test_validate_rejects_empty_or_non_dict_corpus():
    with pytest.raises(ValueError):
        validate({})
    with pytest.raises(ValueError):
        validate([{"file": "a.html", "with": ["x"], "without": ["y"]}])


def test_load_evaldata_reports_a_missing_file_as_such(tmp_path):
    "A typo'd path must not be reinterpreted as a directory holding evaldata.json."
    with pytest.raises(FileNotFoundError):
        load_evaldata(str(tmp_path / "typo.json"))


def test_validate_accepts_well_formed_corpus():
    validate({"url": {"file": "a.html", "with": ["x"], "without": ["y"]}})
    validate({"url": {"file": "a.html", "with": ["x"], "without": ["y"], "date": "2022-11-29"}})
    validate({"url": {"file": "a.html", "with": ["\u0915\u094d\u200d\u0937"], "without": ["y"]}})  # zero-width joiner kept


def test_validate_rejects_missing_file():
    with pytest.raises(ValueError):
        validate({"url": {"file": "", "with": [], "without": []}})


@pytest.mark.parametrize(
    "item",
    [
        {"file": "a.html", "with": [None], "without": []},  # non-string chunk
        {"file": "a.html", "with": ["x"]},  # missing 'without'
        {"file": "a.html", "with": "x", "without": []},  # string instead of list
        {"file": "a.html", "with": [" "], "without": ["y"]},  # blank chunk always matches
        {"file": "a.html", "with": [], "without": ["y"]},  # nothing to score
        {"file": "a.html", "with": [str(n) for n in range(MAX_CHUNKS + 1)], "without": ["y"]},  # over the annotation bound
        {"file": "a.html", "with": ["x", " x "], "without": []},  # duplicate double-counts
        {"file": "a.html", "with": ["hello world"], "without": ["world"]},  # unsatisfiable
        {"file": "a.html", "with": ["soft\u00adhyphen"], "without": ["y"]},  # format character never in output
        {"file": "a.html", "with": ["cafe\u0301"], "without": ["y"]},  # not NFC
        {"file": "a.html", "with": ["icon\ue001glyph"], "without": ["y"]},  # private-use character never in output
        {"file": "a.html", "with": ["x"], "without": ["y"], "title": "soft\u00adhyphen"},  # title never matched
        {"file": "a.html", "with": ["x"], "without": ["y"], "author": ["A", "cafe\u0301"]},  # author list not NFC
        {"file": "a.html", "with": ["x"], "without": ["y"], "tags": ["Klima\u00adwandel"]},  # tag never matched
        {"file": "a.html", "with": ["x"], "without": ["y"], "categories": ["cafe\u0301"]},  # category not NFC
        {"file": "a.html", "with": ["x"], "without": ["y"], "date": "2022-29-11"},  # month out of range
        {"file": "a.html", "with": ["x"], "without": ["y"], "date": "2022-11-1"},  # not zero-padded
        {"file": "a.html", "with": ["x"], "without": ["y"], "date": "2022-01.26"},  # wrong separator
        {"file": "a.html", "with": ["x"], "without": ["y"], "lang": "de-DE"},  # region subtag
        {"file": "a.html", "with": ["x"], "without": ["y"], "lang": "DE"},  # upper case
        {"file": "a.html", "with": ["x"], "without": ["y"], "lang": ""},  # empty
    ],
)
def test_validate_rejects_malformed_item(item):
    with pytest.raises(ValueError):
        validate({"url": item})


def test_validate_requires_lang_on_request():
    item = {"file": "a.html", "with": ["x"], "without": ["y"]}
    validate({"url": item})  # external annotation files may omit it
    with pytest.raises(ValueError, match="lang"):
        validate({"url": item}, require_lang=True)
    validate({"url": {**item, "lang": "pap"}}, require_lang=True)


def test_validate_names_the_invisible_character():
    with pytest.raises(ValueError, match=r"soft\\xadhyphen"):
        validate({"url": {"file": "a.html", "with": ["x", "soft\u00adhyphen"], "without": ["y"]}})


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
