"""A local mirror of the deployed LAVA's source, kept in sync in the background.

The MCP server can start before LAVA is reachable: a daemon thread periodically reads
the deployed version from the LAVA API (unless a ref is pinned), then clones/updates a
local checkout of the source repo at that ref. Only once a checkout succeeds does the
``ready`` gate open — so read_lava_docs never serves a guessed ref, and a wrong/missing
version just leaves docs unavailable until the next successful sync.

Reading is then plain filesystem access to the checkout (docs are Markdown under
``doc/content/``; any source file is readable too), so there is no per-file network
fetch and no directory traversal over a git-host API.
"""

from __future__ import annotations

import logging
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote, urlparse

import requests

logger = logging.getLogger("lava_mcp")


def _safe_join(base: Path, relpath: str) -> Path | None:
    """Resolve ``relpath`` under ``base``; None if it escapes ``base`` or is absolute."""
    rel = (relpath or "").strip().lstrip("/").split("#", 1)[0]
    if not rel or "\0" in rel:
        return None
    target = (base / rel).resolve()
    base_r = base.resolve()
    if target != base_r and base_r not in target.parents:
        return None
    return target


# seconds between attempts until the first successful sync
_STARTUP_RETRY = 15.0


class LavaSourceMirror:
    """Keeps a local git checkout of the LAVA source at the deployed ref, refreshed on
    a timer. Thread-safe; reads block only during the brief checkout swap."""

    def __init__(
        self,
        *,
        repo: str,
        explicit_ref: str,
        clone_dir: str | None,
        version_fn: Callable[[], str],
        ref_from_version: Callable[[object], str],
        poll_interval: float = 300.0,
        git_timeout: float = 300.0,
    ) -> None:
        self.repo = repo
        self.explicit_ref = explicit_ref
        self.dir = (
            Path(clone_dir)
            if clone_dir
            else Path(tempfile.gettempdir()) / "lava-mcp-source"
        )
        self._version_fn = version_fn
        self._ref_from_version = ref_from_version
        self.poll_interval = poll_interval
        self.git_timeout = git_timeout
        self._lock = threading.Lock()
        self._ready = False
        self._ref: str | None = None
        self._last_error = ""
        self._started = False

    # -- lifecycle ---------------------------------------------------------
    def ensure_started(self) -> None:
        """Start the background sync thread, once."""
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._run, name="lava-mcp-source", daemon=True).start()

    def _run(self) -> None:
        """Sync the mirror forever, logging failures."""
        while True:
            try:
                self.sync_once()
            except Exception as exc:  # noqa: BLE001 - background loop must not die
                self._last_error = str(exc)
                logger.warning("lava source mirror: sync failed: %s", exc)
            time.sleep(self._next_delay())

    def _next_delay(self) -> float:
        """Seconds until the next sync: short until the first one succeeds."""
        # Until the first sync succeeds, retry quickly: at startup the LAVA API is
        # often not up yet, and docs would otherwise stay dark for a whole interval.
        if self._ready:
            return self.poll_interval
        return min(self.poll_interval, _STARTUP_RETRY)

    def _resolve_ref(self) -> str:
        """The ref to check out: the configured one, else the one the version gives."""
        if self.explicit_ref:
            return self.explicit_ref
        return self._ref_from_version(self._version_fn())

    def _git(self, *args: str) -> None:
        """Run a git command, raising if it fails."""
        subprocess.run(
            ["git", *args],
            check=True,
            capture_output=True,
            timeout=self.git_timeout,
        )

    def sync_once(self) -> bool:
        """Resolve the ref and clone/update the checkout to it. Returns True on success
        (gate open), False if the ref could not be resolved yet."""
        ref = self._resolve_ref()
        if not ref:
            logger.info(
                "lava source mirror: deployed version/ref not resolvable yet "
                "(LAVA API unreachable or no version); docs stay unavailable, will retry"
            )
            return False
        d = str(self.dir)
        first_clone = not (self.dir / ".git").exists()
        if first_clone:
            self.dir.parent.mkdir(parents=True, exist_ok=True)
            # partial clone: all commits/trees, blobs fetched lazily on checkout — small,
            # and lets us check out any tag or (short) commit sha.
            logger.info(
                "lava source mirror: cloning %s into %s (ref %s)", self.repo, d, ref
            )
            self._git("clone", "--filter=blob:none", "--no-checkout", self.repo, d)
        self._git("-C", d, "fetch", "--filter=blob:none", "--tags", "--force", "origin")
        with self._lock:
            self._git(
                "-C",
                d,
                "-c",
                "advice.detachedHead=false",
                "checkout",
                "--force",
                "--detach",
                ref,
            )
            was_ready = self._ready
            prev_ref = self._ref
            self._ref = ref
            self._ready = True
            self._last_error = ""
        if not was_ready:
            logger.info(
                "lava source mirror: ready — %s checked out at ref %s in %s; "
                "read_lava_docs now serving docs and source",
                self.repo,
                ref,
                d,
            )
        elif prev_ref != ref:
            logger.info("lava source mirror: ref updated %s -> %s", prev_ref, ref)
        return True

    # -- state -------------------------------------------------------------
    @property
    def ready(self) -> bool:
        """Whether a checkout is available to read."""
        return self._ready

    @property
    def ref(self) -> str | None:
        """The ref currently checked out."""
        return self._ref

    def _not_ready(self) -> dict:
        """The error returned while there is no checkout yet."""
        detail = f" (last error: {self._last_error})" if self._last_error else ""
        return {
            "error": "the LAVA source is not mirrored yet — the server is starting up "
            "or the LAVA API is unreachable, so the deployed version/ref is unknown. "
            "Retry shortly" + detail
        }

    # -- reads (plain filesystem on the checkout) --------------------------
    def read(self, relpath: str) -> dict:
        """A file from the checkout."""
        if not self._ready:
            return self._not_ready()
        target = _safe_join(self.dir, relpath)
        if target is None:
            return {"error": f"invalid path: {relpath!r}"}
        with self._lock:
            if not target.is_file():
                return {"error": f"not found at ref {self._ref}: {relpath}"}
            try:
                text = target.read_text(errors="replace")
            except OSError as exc:
                return {"error": f"read failed: {exc}"}
            return {"path": relpath, "ref": self._ref, "text": text}

    def list(self, relpath: str) -> dict:
        """The files under a directory of the checkout."""
        if not self._ready:
            return self._not_ready()
        base = _safe_join(self.dir, relpath)
        if base is None or not base.is_dir():
            return {"error": f"not a directory at ref {self._ref}: {relpath}"}
        with self._lock:
            files = sorted(
                str(p.relative_to(self.dir))
                for p in base.rglob("*")
                if p.is_file() and ".git/" not in f"{p.relative_to(self.dir)}/"
            )
        return {"dir": relpath.rstrip("/"), "ref": self._ref, "files": files}


# How long a resolved ref is reused before the instance version is read again.
_REMOTE_REF_TTL = 600.0
_RELEASE = re.compile(r"^(\d{4}\.\d{2}(?:\.\d+)?)")


class RemoteLavaDocs:
    """Reads LAVA docs and source straight from a GitLab project, for when no local
    mirror is configured (e.g. running locally over stdio).

    The ref follows the instance's version: the exact commit if the project has it,
    else the release it is based on, else the default branch. Each answer says which
    ref it came from and whether that is the exact deployed one.
    """

    def __init__(
        self,
        *,
        project_url: str,
        version_fn: Callable[[], str],
        ref_from_version: Callable[[object], str],
        timeout: float = 30.0,
    ) -> None:
        parsed = urlparse(project_url.rstrip("/").removesuffix(".git"))
        self.project = parsed.path.strip("/")
        self.api = f"{parsed.scheme}://{parsed.netloc}/api/v4/projects/" + quote(
            self.project, safe=""
        )
        self._version_fn = version_fn
        self._ref_from_version = ref_from_version
        self.timeout = timeout
        self._http = requests.Session()
        self._lock = threading.Lock()
        self._ref: str | None = None
        self._exact = False
        self._resolved_at = 0.0

    def ensure_started(self) -> None:
        """Nothing runs in the background; refs are resolved on first read."""

    @property
    def ready(self) -> bool:
        """Always ready: files are fetched on demand."""
        return True

    @property
    def ref(self) -> str | None:
        """The ref last resolved."""
        return self._ref

    def _get(self, endpoint: str, **params: object) -> requests.Response:
        """GET a project API endpoint."""
        return self._http.get(self.api + endpoint, params=params, timeout=self.timeout)

    def _has_ref(self, ref: str) -> bool:
        """Whether the project has this commit, tag or branch."""
        try:
            return self._get(f"/repository/commits/{quote(ref, safe='')}").ok
        except requests.RequestException:
            return False

    def _resolve(self) -> tuple[str, bool]:
        """The ref to read from, and whether it is the instance's exact build."""
        with self._lock:
            if self._ref and time.monotonic() - self._resolved_at < _REMOTE_REF_TTL:
                return self._ref, self._exact
            version = self._version_fn()
            exact = self._ref_from_version(version)
            release = _RELEASE.match(version.strip())
            candidates = [(exact, True)]
            if release:
                candidates.append((release.group(1), False))
            candidates.append(("master", False))
            for ref, is_exact in candidates:
                if ref and self._has_ref(ref):
                    self._ref, self._exact = ref, is_exact
                    break
            else:
                self._ref, self._exact = "master", False
            self._resolved_at = time.monotonic()
            return self._ref, self._exact

    def _answer(self, body: dict, ref: str, exact: bool) -> dict:
        """Add the ref, and a note if it isn't exact, to a reply."""
        body["ref"] = ref
        if not exact:
            body["note"] = (
                f"from {self.project} at {ref}, not the exact build this instance runs"
            )
        return body

    def read(self, relpath: str) -> dict:
        """A file from the project at the resolved ref."""
        rel = (relpath or "").strip().lstrip("/").split("#", 1)[0]
        if not rel or "\0" in rel or ".." in rel.split("/"):
            return {"error": f"invalid path: {relpath!r}"}
        ref, exact = self._resolve()
        try:
            resp = self._get(f"/repository/files/{quote(rel, safe='')}/raw", ref=ref)
        except requests.RequestException as exc:
            return {"error": f"read failed: {exc}"}
        if resp.status_code == 404:
            return {"error": f"not found at ref {ref}: {rel}"}
        if not resp.ok:
            return {"error": f"read failed: HTTP {resp.status_code}"}
        return self._answer({"path": rel, "text": resp.text}, ref, exact)

    def list(self, relpath: str) -> dict:
        """The files under a directory of the project at the resolved ref."""
        rel = (relpath or "").strip().strip("/")
        if "\0" in rel or ".." in rel.split("/"):
            return {"error": f"invalid path: {relpath!r}"}
        ref, exact = self._resolve()
        files: list[str] = []
        page: str | None = "1"
        try:
            while page and len(files) < _REMOTE_LIST_MAX:
                resp = self._get(
                    "/repository/tree",
                    path=rel,
                    ref=ref,
                    recursive="true",
                    per_page=100,
                    page=page,
                )
                if not resp.ok:
                    return {"error": f"not a directory at ref {ref}: {relpath}"}
                files += [e["path"] for e in resp.json() if e.get("type") == "blob"]
                page = resp.headers.get("X-Next-Page") or None
        except requests.RequestException as exc:
            return {"error": f"list failed: {exc}"}
        if not files:
            return {"error": f"not a directory at ref {ref}: {relpath}"}
        return self._answer({"dir": rel, "files": sorted(files)}, ref, exact)


_REMOTE_LIST_MAX = 5000
