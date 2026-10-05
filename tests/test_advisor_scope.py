"""营养师客户可见范围"""
from __future__ import annotations

from types import SimpleNamespace

from shared.utils.advisor_scope import (
    client_in_advisor_scope, filter_clients, uid_in_advisor_scope,
)


def test_unbound_visible_to_all():
    c = SimpleNamespace(bound_advisor_userid=None)
    assert client_in_advisor_scope(c, "DaXiong")
    assert client_in_advisor_scope(c, "jin")


def test_bound_only_to_owner():
    c = SimpleNamespace(bound_advisor_userid="DaXiong")
    assert client_in_advisor_scope(c, "DaXiong")
    assert not client_in_advisor_scope(c, "jin")


def test_no_advisor_means_no_filter():
    c = SimpleNamespace(bound_advisor_userid="DaXiong")
    assert client_in_advisor_scope(c, "")
    assert client_in_advisor_scope(c, None)


def test_filter_clients_mix():
    a = SimpleNamespace(bound_advisor_userid="DaXiong", name="a")
    b = SimpleNamespace(bound_advisor_userid="jin", name="b")
    u = SimpleNamespace(bound_advisor_userid="", name="u")
    got = filter_clients([a, b, u], "DaXiong")
    assert {x.name for x in got} == {"a", "u"}


def test_unknown_uid_treated_as_unbound():
    assert uid_in_advisor_scope("ghost", {}, "DaXiong")


def test_filter_by_client_id():
    from shared.utils.advisor_scope import filter_by_client_id
    a = SimpleNamespace(id=1, bound_advisor_userid="DaXiong")
    b = SimpleNamespace(id=2, bound_advisor_userid="jin")
    u = SimpleNamespace(id=3, bound_advisor_userid="")
    items = [
        SimpleNamespace(client_id=1, title="a"),
        SimpleNamespace(client_id=2, title="b"),
        SimpleNamespace(client_id=3, title="u"),
    ]
    got = filter_by_client_id(items, {1: a, 2: b, 3: u}, "DaXiong")
    assert {x.title for x in got} == {"a", "u"}
