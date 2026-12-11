import pytest

from opencode_pipeline.v2_session_audit import active_empty, collect_pages


def page(ids, nxt):
    return {"data": [{"id": value} for value in ids], "cursor": {"next": nxt}}


def test_traverse_short_page_with_cursor():
    pages = {None: page(["first"], "next"), "next": page(["second"], "end"), "end": page([], None)}
    assert collect_pages(pages.__getitem__) == [{"id": "first"}, {"id": "second"}]


@pytest.mark.parametrize("pages", [
    {None: {"data": []}},
    {None: page(["a"], "again"), "again": page(["b"], "again")},
    {None: page(["a"], "next"), "next": page(["a"], None)},
    {None: page([], "next")},
    {None: page([None], None)},
    {None: page(["a"], 3)},
])
def test_incomplete_pages_refused(pages):
    with pytest.raises(ValueError):
        collect_pages(pages.__getitem__)


@pytest.mark.parametrize("value,expected", [({"data": {}}, True), ({"data": []}, False), ({}, False), ({"data": {"a": True}}, False), (None, False)])
def test_active_shape(value, expected):
    assert active_empty(value) is expected
