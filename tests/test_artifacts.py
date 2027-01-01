from __future__ import annotations

import asyncio
import time

import pytest

from lava_mcp.artifacts import ArtifactError, ArtifactStore, safe_filename


def make_store(tmp_path, **kw) -> ArtifactStore:
    opts = {
        "base_url": "https://h/mcp/artifacts",
        "ttl_default": 6 * 3600.0,
        "ttl_max": 6 * 3600.0,
        "max_bytes": 6 * 1024**3,
        "min_free_fraction": 0.10,
    }
    opts.update(kw)
    return ArtifactStore(str(tmp_path), **opts)


async def _drain(store, art, chunks, length=None):
    async def gen():
        for c in chunks:
            yield c

    return await store.write_stream(art, gen(), length)


def test_safe_filename_strips_paths_and_unsafe_chars() -> None:
    assert safe_filename("kernel.img") == "kernel.img"
    assert safe_filename("../../etc/passwd") == "passwd"
    assert safe_filename("/abs/path/boot.img.gz") == "boot.img.gz"
    assert safe_filename("weird name!@#.bin") == "weird_name_.bin"
    assert safe_filename("") == "artifact"
    assert safe_filename("...") == "artifact"


def test_create_then_stream_and_read_roundtrip(tmp_path) -> None:
    store = make_store(tmp_path)
    art, token = store.create("boot.img.gz", 5, "alice")
    assert art.state == "await_upload"
    # canonical URL carries id + real filename
    assert (
        store.get_url(art) == f"https://h/mcp/artifacts/{art.artifact_id}/boot.img.gz"
    )
    # token is verifiable, a wrong one is not
    assert store.verify_token(art, token)
    assert not store.verify_token(art, "nope")
    assert not store.verify_token(art, None)

    asyncio.run(_drain(store, art, [b"hel", b"lo"], length=5))
    assert art.state == "stored"
    assert art.size_actual == 5
    assert store.blob_path(art).read_bytes() == b"hello"
    # metadata survives a reload from disk
    reloaded = make_store(tmp_path)
    got = reloaded.get(art.artifact_id)
    assert got is not None and got.size_actual == 5


def test_admission_rejects_oversize_and_disk_floor(tmp_path) -> None:
    store = make_store(tmp_path, max_bytes=10)
    with pytest.raises(ArtifactError) as cap:
        store.create("big.bin", 20, "alice")  # exceeds per-artifact cap
    assert cap.value.reason == "exceeds_cap"
    assert cap.value.details["needed_bytes"] == 20
    assert cap.value.details["max_artifact_bytes"] == 10

    floor = make_store(tmp_path, min_free_fraction=1.0)
    with pytest.raises(ArtifactError) as disk:
        floor.create("x.bin", 1, "alice")  # can never leave 100% free
    assert disk.value.reason == "insufficient_disk"
    # the refusal tells the agent how much could be accepted right now (not the
    # volume total) so it can resize; with a 100% floor that is zero.
    assert disk.value.details["needed_bytes"] == 1
    assert disk.value.details["acceptable_bytes_now"] == 0
    assert "total_bytes" not in disk.value.details  # capacity is NOT exposed


def test_upload_logs_who_what_and_why(tmp_path, caplog) -> None:
    store = make_store(tmp_path)
    with caplog.at_level("INFO", logger="lava_mcp"):
        art, _ = store.create("boot.img", 5, "alice")
        asyncio.run(_drain(store, art, [b"hello"], length=5))
    text = caplog.text
    assert "reserved" in text and "owner=alice" in text and "boot.img" in text
    assert "stored" in text and "bytes=5" in text

    caplog.clear()
    small = make_store(tmp_path, max_bytes=4)
    with caplog.at_level("WARNING", logger="lava_mcp"):
        with pytest.raises(ArtifactError):
            store_art, _ = small.create("f.bin", 0, "bob")
            asyncio.run(_drain(small, store_art, [b"toolong"], length=None))
    assert "REJECTED" in caplog.text and "owner=bob" in caplog.text
    assert "reason=exceeds_cap" in caplog.text


def test_stream_over_cap_aborts_and_keeps_await_state(tmp_path) -> None:
    store = make_store(tmp_path, max_bytes=4)
    art, _ = store.create("f.bin", 0, "alice")  # declared 0 passes admission
    with pytest.raises(ArtifactError):
        asyncio.run(_drain(store, art, [b"toolong"], length=None))
    assert art.state == "await_upload"
    assert not store.blob_path(art).exists()
    assert not store._part_path(art.artifact_id).exists()


def test_expiry_reaps_and_get_returns_none(tmp_path) -> None:
    store = make_store(tmp_path)
    art, _ = store.create("f.bin", 3, "alice", ttl_seconds=1)
    art.expires = time.time() - 1  # force expiry
    assert store.get(art.artifact_id) is None
    assert store.get(art.artifact_id) is None  # already gone


def test_ttl_is_capped_at_max(tmp_path) -> None:
    store = make_store(tmp_path, ttl_max=100.0)
    art, _ = store.create("f.bin", 1, "alice", ttl_seconds=9999)
    assert art.expires - art.created == pytest.approx(100.0, abs=1.0)


def test_quota_counts_each_users_live_artifacts(tmp_path) -> None:
    store = make_store(tmp_path, user_quota_bytes=10)
    store.create("a.bin", 6, "alice")
    with pytest.raises(ArtifactError) as exc:
        store.create("b.bin", 5, "alice")
    assert exc.value.reason == "over_quota"
    assert exc.value.details["used_bytes"] == 6
    assert exc.value.details["acceptable_bytes_now"] == 4
    # another user has their own allowance, and deleting frees it
    store.create("c.bin", 10, "bob")
    (art,) = store.list_for("alice")
    store.delete(art.artifact_id, owner="alice")
    store.create("b.bin", 10, "alice")


def test_upload_larger_than_declared_cannot_pass_the_quota(tmp_path) -> None:
    store = make_store(tmp_path, user_quota_bytes=10)
    store.create("a.bin", 4, "alice")
    art, _ = store.create("b.bin", 1, "alice")
    with pytest.raises(ArtifactError) as exc:
        asyncio.run(_drain(store, art, [b"x" * 7]))
    assert exc.value.reason == "over_quota"
    assert art.state == "await_upload"
    art2, _ = store.create("c.bin", 1, "alice")
    assert asyncio.run(_drain(store, art2, [b"x" * 5])).size_actual == 5


def test_zero_quota_means_no_quota(tmp_path) -> None:
    store = make_store(tmp_path, user_quota_bytes=0)
    store.create("a.bin", 6, "alice")
    store.create("b.bin", 6, "alice")


def test_extend_keeps_id_and_pushes_expiry(tmp_path) -> None:
    store = make_store(tmp_path, ttl_max=1000.0)
    art, token = store.create("f.bin", 1, "alice", ttl_seconds=10)
    assert store.extend(art.artifact_id, "bob", 500) is None
    got = store.extend(art.artifact_id, "alice", 99999)
    assert got is art
    assert art.expires - time.time() == pytest.approx(1000.0, abs=1.0)
    assert store.verify_token(art, token)
    # a shorter extension never shortens it
    store.extend(art.artifact_id, "alice", 10)
    assert art.expires - time.time() == pytest.approx(1000.0, abs=1.0)
    # the new expiry survives a restart
    again = make_store(tmp_path, ttl_max=1000.0).get(art.artifact_id)
    assert again is not None and again.expires == pytest.approx(art.expires)


def test_extend_refuses_an_expired_artifact(tmp_path) -> None:
    store = make_store(tmp_path)
    art, _ = store.create("f.bin", 1, "alice")
    art.expires = time.time() - 1
    assert store.extend(art.artifact_id, "alice") is None


def test_delete_is_owner_scoped_and_queues_token(tmp_path) -> None:
    store = make_store(tmp_path)
    art, _ = store.create("f.bin", 1, "alice")
    store.set_lava_token_name(art.artifact_id, "lava-mcp-artifact-x")
    # a different owner cannot delete it
    assert store.delete(art.artifact_id, owner="bob") is None
    removed = store.delete(art.artifact_id, owner="alice")
    assert removed is not None
    # the LAVA token is queued for the owner to flush
    assert store.take_pending_token_deletions("alice") == ["lava-mcp-artifact-x"]
    assert store.take_pending_token_deletions("alice") == []


def test_list_for_is_owner_scoped(tmp_path) -> None:
    store = make_store(tmp_path)
    store.create("a.bin", 1, "alice")
    store.create("b.bin", 1, "bob")
    assert [a.filename for a in store.list_for("alice")] == ["a.bin"]


def test_pending_token_deletions_survive_a_restart(tmp_path) -> None:
    store = make_store(tmp_path)
    art, _ = store.create("a.bin", 1, "alice")
    store.set_lava_token_name(art.artifact_id, "lava-mcp-artifact-x")
    store.delete(art.artifact_id, owner="alice")
    # a restart before alice's next call must not orphan her LAVA token
    again = make_store(tmp_path)
    assert again.take_pending_token_deletions("alice") == ["lava-mcp-artifact-x"]
    assert make_store(tmp_path).take_pending_token_deletions("alice") == []
    # a failed delete is put back for a later call
    again.requeue_token_deletion("alice", "lava-mcp-artifact-x")
    assert make_store(tmp_path).take_pending_token_deletions("alice") == [
        "lava-mcp-artifact-x"
    ]
