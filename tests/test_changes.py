import json
from dataclasses import replace

from app.changes import diff
from app.runtime_config import StoreConnection, StoreRoute, StoreSnapshot

NOW = "2026-11-07T10:00:00Z"
CT1 = bytes.fromhex("aabbccddeeff00112233445566778899")
CT2 = bytes.fromhex("99887766554433221100ffeeddccbbaa")
NONCE = bytes.fromhex("0102030405060708090a0b0c")


def conn(**kw):
    base = dict(
        id="c1", kind="openrouter", display_name=None, base_url=None,
        openrouter_referer=None, openrouter_title=None, env_fallback=None,
        api_key_ct=None, api_key_nonce=None, api_key_kid=None, api_key_set_at=None,
        enabled=True, created_at=NOW, updated_at=NOW,
    )
    base.update(kw)
    return StoreConnection(**base)


def route(**kw):
    base = dict(feature="chat", connection_id=None, model=None, enabled=None,
                params={}, updated_at=NOW)
    base.update(kw)
    return StoreRoute(**base)


def snap(connections=(), routes=(), settings=None):
    return StoreSnapshot(
        connections={c.id: c for c in connections},
        routes={r.feature: r for r in routes},
        settings=settings or {},
    )


def test_diff_records_old_and_new_for_non_secret_fields():
    before = snap(routes=[route(model="a")])
    after = snap(routes=[route(model="b")])
    result = diff(before, after)
    assert len(result) == 1
    assert (result[0].entity, result[0].entity_id) == ("route", "chat")
    assert result[0].changes == [{"field": "model", "old": "a", "new": "b"}]

    after2 = snap(routes=[route(model="a", params={"dimensions": 1024})])
    result = diff(before, after2)
    assert result[0].changes == [{"field": "params.dimensions", "old": None, "new": 1024}]


def test_diff_no_changes_is_empty_and_ignores_timestamps():
    before = snap(connections=[conn()], routes=[route()])
    after = snap(connections=[replace(conn(), updated_at="later")], routes=[route()])
    assert diff(before, after) == []


def test_diff_key_set_replaced_removed():
    def key_change(a, b):
        res = diff(snap(connections=[conn(**a)]), snap(connections=[conn(**b)]))
        assert len(res) == 1
        return res[0].changes

    k1 = dict(api_key_ct=CT1, api_key_nonce=NONCE, api_key_kid="deadbeef")
    k2 = dict(api_key_ct=CT2, api_key_nonce=NONCE, api_key_kid="deadbeef")
    assert key_change({}, k1) == [{"field": "api_key", "change": "set"}]
    assert key_change(k1, k2) == [{"field": "api_key", "change": "replaced"}]
    assert key_change(k1, {}) == [{"field": "api_key", "change": "removed"}]


def test_diff_never_contains_key_material():
    k1 = dict(api_key_ct=CT1, api_key_nonce=NONCE, api_key_kid="deadbeef",
              api_key_set_at=NOW)
    k2 = dict(api_key_ct=CT2, api_key_nonce=NONCE, api_key_kid="deadbeef")
    cases = [
        diff(snap(), snap(connections=[conn(**k1)])),
        diff(snap(connections=[conn(**k1)]), snap(connections=[conn(**k2)])),
        diff(snap(connections=[conn(**k1)]), snap()),
    ]
    import base64

    for res in cases:
        text = json.dumps([c.changes for c in res])
        for blob in (CT1, CT2, NONCE):
            assert blob.hex() not in text
            assert base64.b64encode(blob).decode() not in text
        assert "deadbeef" not in text
        assert "nonce" not in text


def test_diff_connection_created_and_deleted():
    created = diff(snap(), snap(connections=[conn(base_url="https://x")]))
    assert created[0].entity == "connection" and created[0].entity_id == "c1"
    assert {"field": "base_url", "old": None, "new": "https://x"} in created[0].changes
    deleted = diff(snap(connections=[conn(base_url="https://x")]), snap())
    assert {"field": "base_url", "old": "https://x", "new": None} in deleted[0].changes


def test_settings_diff():
    before = snap(settings={"callback_retries": 2, "allow_inline_images": True})
    after = snap(settings={"callback_retries": 3, "odoo_webhook_path": "/x"})
    res = {c.entity_id: c for c in diff(before, after)}
    assert all(c.entity == "setting" for c in res.values())
    assert res["callback_retries"].changes == [{"field": "callback_retries", "old": 2, "new": 3}]
    assert res["allow_inline_images"].changes == [
        {"field": "allow_inline_images", "old": True, "new": None}]
    assert res["odoo_webhook_path"].changes == [
        {"field": "odoo_webhook_path", "old": None, "new": "/x"}]
