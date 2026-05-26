from __future__ import annotations

from skillhub.cache import _cache_key, get_from_l1, invalidate_l1, set_to_l1


def test_cache_key_deterministic():
    k1 = _cache_key("hello", 3, None)
    k2 = _cache_key("hello", 3, None)
    assert k1 == k2


def test_cache_key_differs_for_different_inputs():
    k1 = _cache_key("hello", 3, None)
    k2 = _cache_key("world", 3, None)
    assert k1 != k2


def test_l1_cache_set_get():
    invalidate_l1()
    assert get_from_l1("test_key") is None
    set_to_l1("test_key", {"data": 42})
    assert get_from_l1("test_key") == {"data": 42}


def test_l1_cache_invalidate():
    set_to_l1("test_key", {"data": 42})
    invalidate_l1("test_key")
    assert get_from_l1("test_key") is None


def test_l1_cache_clear_all():
    set_to_l1("key1", "val1")
    set_to_l1("key2", "val2")
    invalidate_l1()
    assert get_from_l1("key1") is None
    assert get_from_l1("key2") is None
