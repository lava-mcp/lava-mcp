from __future__ import annotations

import responses

from lava_mcp.server import _ref_from_version
from lava_mcp.source import RemoteLavaDocs

API = "https://gitlab.example.com/api/v4/projects/lava%2Flava"


def _docs(version: str) -> RemoteLavaDocs:
    return RemoteLavaDocs(
        project_url="https://gitlab.example.com/lava/lava.git",
        version_fn=lambda: version,
        ref_from_version=_ref_from_version,
    )


@responses.activate
def test_exact_commit_when_the_project_has_it() -> None:
    responses.get(API + "/repository/commits/abc1234", json={})
    responses.get(API + "/repository/files/doc%2Fa.md/raw", body="hello")
    out = _docs("2026.10-5-gabc1234").read("doc/a.md")
    assert out == {"path": "doc/a.md", "text": "hello", "ref": "abc1234"}


@responses.activate
def test_falls_back_to_the_release_then_master() -> None:
    responses.get(API + "/repository/commits/6026a02ed", status=404)
    responses.get(API + "/repository/commits/2026.10", json={})
    responses.get(API + "/repository/files/doc%2Fa.md/raw", body="x")
    out = _docs("2026.10-qualcomm-2026.10-56-6026a02ed").read("doc/a.md")
    assert out["ref"] == "2026.10" and "not the exact build" in out["note"]
    assert responses.calls[-1].request.params["ref"] == "2026.10"


@responses.activate
def test_unknown_version_uses_master() -> None:
    responses.get(API + "/repository/commits/garbage", status=404)
    responses.get(API + "/repository/commits/master", json={})
    responses.get(API + "/repository/files/doc%2Fa.md/raw", body="x")
    assert _docs("garbage").read("doc/a.md")["ref"] == "master"


@responses.activate
def test_list_pages_through_the_tree() -> None:
    responses.get(API + "/repository/commits/2026.07", json={})
    responses.get(
        API + "/repository/tree",
        json=[{"type": "blob", "path": "doc/b.md"}, {"type": "tree", "path": "doc/x"}],
        headers={"X-Next-Page": "2"},
        match=[
            responses.matchers.query_param_matcher({"page": "1"}, strict_match=False)
        ],
    )
    responses.get(
        API + "/repository/tree",
        json=[{"type": "blob", "path": "doc/x/a.md"}],
        match=[
            responses.matchers.query_param_matcher({"page": "2"}, strict_match=False)
        ],
    )
    out = _docs("2026.07").list("doc/")
    assert out["files"] == ["doc/b.md", "doc/x/a.md"] and out["ref"] == "2026.07"


def test_rejects_escaping_paths() -> None:
    docs = _docs("2026.07")
    assert "error" in docs.read("doc/../../etc/passwd")
    assert "error" in docs.list("../")
