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


# ------------------------------------------------------------------ operations
import pytest  # noqa: E402

from app.changes import (  # noqa: E402
    CLEAR,
    ChangeRejected,
    delete_connection,
    remove_connection_key,
    set_connection_key,
    set_settings,
    take_over,
    upsert_connection,
    upsert_route,
)
from app.config import Settings  # noqa: E402
from app.crypto import EncryptedValue, Keyring, connection_aad  # noqa: E402
from app.resolve import resolve  # noqa: E402


@pytest.fixture
def kr(master_key_file):
    return Keyring.load(master_key_file, None)


def settings(**kw):
    kw.setdefault("api_key", "env-text-key")
    kw.setdefault("api_key_file", None)
    return Settings(_env_file=None, **kw)


def decrypt(kr, snapshot, cid):
    c = snapshot.connections[cid]
    return kr.decrypt(EncryptedValue(c.api_key_ct, c.api_key_nonce, c.api_key_kid),
                      connection_aad(cid))


def new_conn(cid="c1", **kw):
    args = dict(kind="openrouter", display_name="X", base_url=None, openrouter_referer=None,
                openrouter_title=None, enabled=True)
    args.update(kw)
    return upsert_connection(cid, **args)


def test_upsert_connection_creates_and_updates_preserving_key(kr):
    s1 = new_conn()(StoreSnapshot.empty())
    c = s1.connections["c1"]
    assert c.created_at and c.updated_at and c.kind == "openrouter"
    s2 = set_connection_key("c1", "abc", kr)(s1)
    s3 = new_conn(base_url="https://x.test/v1", display_name="Y")(s2)
    assert decrypt(kr, s3, "c1") == "abc"
    assert s3.connections["c1"].base_url == "https://x.test/v1"
    assert s3.connections["c1"].created_at == c.created_at


@pytest.mark.parametrize("cid", ["env:text", "Bad", "", "-x", "a" * 41, "new"])
def test_upsert_connection_rejects_bad_id(cid):
    with pytest.raises(ChangeRejected):
        new_conn(cid)(StoreSnapshot.empty())


def test_upsert_connection_rejects_bad_kind():
    with pytest.raises(ChangeRejected):
        new_conn(kind="nope")(StoreSnapshot.empty())


def test_set_key_strips_whitespace(kr):
    snap = set_connection_key("c1", "  abc\n", kr)(new_conn()(StoreSnapshot.empty()))
    assert decrypt(kr, snap, "c1") == "abc"
    assert snap.connections["c1"].api_key_set_at


def test_set_key_whitespace_only_is_noop(kr):
    base = new_conn()(StoreSnapshot.empty())
    with_key = set_connection_key("c1", "abc", kr)(base)
    assert set_connection_key("c1", " \n\t ", kr)(with_key) is with_key
    assert set_connection_key("c1", "", kr)(base) is base


def test_set_key_refused_without_master_key(tmp_path):
    ring = Keyring.load(str(tmp_path / "missing"), None)
    assert not ring.available
    base = new_conn()(StoreSnapshot.empty())
    with pytest.raises(ChangeRejected, match="Ana anahtar"):
        set_connection_key("c1", "abc", ring)(base)


def test_set_key_unknown_connection(kr):
    with pytest.raises(ChangeRejected):
        set_connection_key("zz", "abc", kr)(StoreSnapshot.empty())


def test_pasted_key_is_registered_with_scrub(kr):
    from app.scrub import scrub

    set_connection_key("c1", "PASTED-SECRET-VALUE-1234", kr)(new_conn()(StoreSnapshot.empty()))
    assert "PASTED-SECRET-VALUE-1234" not in scrub("x PASTED-SECRET-VALUE-1234 y")


def test_remove_key(kr):
    snap = set_connection_key("c1", "abc", kr)(new_conn()(StoreSnapshot.empty()))
    snap = remove_connection_key("c1")(snap)
    assert snap.connections["c1"].api_key_ct is None
    assert snap.connections["c1"].api_key_kid is None
    with pytest.raises(ChangeRejected):
        remove_connection_key("zz")(snap)


def test_delete_refused_while_route_uses_connection():
    snap = new_conn()(StoreSnapshot.empty())
    snap = upsert_route("chat", connection_id="c1", model=None, enabled=None, params={})(snap)
    with pytest.raises(ChangeRejected, match="kullan"):
        delete_connection("c1")(snap)
    snap = upsert_route("chat", connection_id=CLEAR, model=None, enabled=None, params={})(snap)
    assert "c1" not in delete_connection("c1")(snap).connections
    with pytest.raises(ChangeRejected):
        delete_connection("c1")(StoreSnapshot.empty())


def test_upsert_route_none_leaves_and_clear_removes():
    empty = StoreSnapshot.empty()
    s1 = upsert_route("embeddings", connection_id=None, model="m", enabled=True,
                      params={"dimensions": 768, "allow_truncate": True})(empty)
    r = s1.routes["embeddings"]
    assert (r.model, r.enabled) == ("m", True)
    assert r.params == {"dimensions": 768, "allow_truncate": True}
    s2 = upsert_route("embeddings", connection_id=None, model=None, enabled=None,
                      params={"dimensions": CLEAR})(s1)
    r = s2.routes["embeddings"]
    assert r.model == "m" and r.enabled is True and r.params == {"allow_truncate": True}
    s3 = upsert_route("embeddings", connection_id=None, model=CLEAR, enabled=CLEAR,
                      params={"allow_truncate": CLEAR})(s2)
    assert "embeddings" not in s3.routes  # an all-empty route row is dropped


def test_upsert_route_rejects_unknown_feature_and_param():
    with pytest.raises(ChangeRejected):
        upsert_route("bogus", connection_id=None, model=None, enabled=None, params={})(
            StoreSnapshot.empty())
    with pytest.raises(ChangeRejected):
        upsert_route("chat", connection_id=None, model=None, enabled=None,
                     params={"dimensions": 1})(StoreSnapshot.empty())


def test_set_settings_sets_and_clears():
    s1 = set_settings({"callback_retries": 4, "odoo_webhook_path": "/x"})(StoreSnapshot.empty())
    assert s1.settings == {"callback_retries": 4, "odoo_webhook_path": "/x"}
    s2 = set_settings({"callback_retries": CLEAR})(s1)
    assert s2.settings == {"odoo_webhook_path": "/x"}
    with pytest.raises(ChangeRejected):
        set_settings({"max_request_bytes": 1})(s1)


def _cfg(s):
    return resolve(s, None, None).config


def test_take_over_points_routes_and_keeps_values(kr):
    s = settings(
        provider="openrouter", embeddings_enabled=True, embeddings_dimensions=768,
        embeddings_model="emb-m", base_url="https://gw.test/v1",
    )
    env = _cfg(s)
    snap = take_over("env:embeddings", new_id="emb", config=env, copy_key=False, keyring=kr)(
        StoreSnapshot.empty())
    c = snap.connections["emb"]
    assert c.env_fallback == "env:embeddings" and c.kind == "openrouter"
    assert c.created_at and c.api_key_ct is None
    assert snap.routes["embeddings"].connection_id == "emb"
    assert "chat" not in snap.routes  # other routes untouched
    after = resolve(s, snap, kr).config
    assert after.connection("embeddings").base_url == env.connection("embeddings").base_url
    assert after.routes["embeddings"].model == "emb-m"
    assert after.embeddings_params().dimensions == 768
    assert after.connection("embeddings").api_key.get_secret_value() == "env-text-key"


def test_take_over_text_keeps_followers_following(kr):
    s = settings()
    snap = take_over("env:text", new_id="txt", config=_cfg(s), copy_key=False, keyring=kr)(
        StoreSnapshot.empty())
    assert set(snap.routes) == {"chat"}
    cfg = resolve(s, snap, kr).config
    for f in ("chat", "chat.reasoning", "ocr.extract.invoice"):
        assert cfg.routes[f].connection_id == "txt"
    assert cfg.connection("chat").base_url == "https://openrouter.ai/api/v1"


def test_take_over_copies_key_only_when_ticked(kr):
    s = settings()
    env = _cfg(s)
    plain = take_over("env:text", new_id="a", config=env, copy_key=False, keyring=kr)(
        StoreSnapshot.empty())
    assert plain.connections["a"].api_key_ct is None
    ticked = take_over("env:text", new_id="a", config=env, copy_key=True, keyring=kr)(
        StoreSnapshot.empty())
    assert decrypt(kr, ticked, "a") == "env-text-key"
    assert ticked.connections["a"].api_key_set_at


def test_take_over_copy_key_refused_without_master_key(tmp_path):
    ring = Keyring.load(str(tmp_path / "missing"), None)
    with pytest.raises(ChangeRejected, match="Ana anahtar"):
        take_over("env:text", new_id="a", config=_cfg(settings()), copy_key=True, keyring=ring)(
            StoreSnapshot.empty())


def test_take_over_unknown_kind_becomes_openai_compatible(kr):
    s = settings(image_generation_enabled=True, image_provider="weirdo",
                 image_base_url="https://img.test/v1")
    snap = take_over("env:image", new_id="img", config=_cfg(s), copy_key=False, keyring=kr)(
        StoreSnapshot.empty())
    assert snap.connections["img"].kind == "openai_compatible"
    cfg = resolve(s, snap, kr).config
    assert cfg.connection("image").base_url == "https://img.test/v1"


def test_take_over_rejects_bad_requests(kr):
    env = _cfg(settings())
    with pytest.raises(ChangeRejected):
        take_over("env:nope", new_id="a", config=env, copy_key=False, keyring=kr)(
            StoreSnapshot.empty())
    with pytest.raises(ChangeRejected):
        take_over("env:text", new_id="env:a", config=env, copy_key=False, keyring=kr)(
            StoreSnapshot.empty())
    taken = take_over("env:text", new_id="a", config=env, copy_key=False, keyring=kr)(
        StoreSnapshot.empty())
    with pytest.raises(ChangeRejected, match="zaten"):
        take_over("env:embeddings", new_id="a", config=env, copy_key=False, keyring=kr)(taken)
