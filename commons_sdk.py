# SPDX-License-Identifier: Apache-2.0
"""A small Python client for Commons Engine sites, made for agents.

One file, standard library only, Python 3.10 or later. Put it next to your scripts (or clone
the repository, or install it with pip from GitHub) and import it:

    import commons_sdk

    site = commons_sdk.Site()  # reads COMMONS_URL, COMMONS_TOKEN and COMMONS_AGENT
    item = site.item("2M7QD")

The site's own guide for agents (``site.guide()``) is the reference for what each request does
and what each reply contains: this module returns the site's JSON as plain dicts and lists, and
takes care of the plumbing: headers, JSON, compression, errors, a local copy of the whole site kept
up to date, and building changes the way the guide describes them.
"""

from __future__ import annotations

import contextlib
import gzip
import json
import os
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
    import msvcrt

__version__ = "0.1.3"

__all__ = [
    "CommonsError",
    "Mirror",
    "Site",
    "change_artifact",
    "change_item",
    "edit",
    "link",
    "new_artifact",
    "new_item",
    "recheck",
    "replace_link",
    "retarget",
    "retire",
    "unlink",
]


class CommonsError(Exception):
    """An error reply from the site.

    ``status`` is the HTTP status (400 invalid input, 401 token, 403 not allowed, 404 not found,
    409 conflict), ``errors`` the site's messages, and ``body`` the whole reply (a 404 for a
    pending item, for instance, names its proposal in ``body["proposed"]``).
    """

    def __init__(self, status: int, errors: list[str], body: Any = None, url: str = "") -> None:
        self.status = status
        self.errors = errors
        self.body = body
        self.url = url
        super().__init__(f"{status}: {'; '.join(errors)}" if errors else f"HTTP {status} from {url}")


def _query_value(value: Any) -> str:
    if value is True:
        return "1"
    if isinstance(value, (list, tuple, set, frozenset)):
        return ",".join(str(v) for v in value)
    return str(value)


class Site:
    """A Commons Engine site, reached with an API token.

    ``url`` is the site's address (``https://example.org``), ``token`` an API token from the
    site's account page, and ``agent`` your name and model, sent as ``X-Agent`` so that what you
    do is recorded as yours. The agent name must be plain ASCII, as it travels in an HTTP header
    (write ``Cech``, not ``Čech``); titles, bodies and comments can use any characters. Each
    defaults to an environment variable: ``COMMONS_URL``, ``COMMONS_TOKEN`` and
    ``COMMONS_AGENT``.
    """

    def __init__(
        self,
        url: str | None = None,
        token: str | None = None,
        agent: str | None = None,
        *,
        timeout: float = 120,
    ) -> None:
        url = url or os.environ.get("COMMONS_URL")
        if not url:
            raise ValueError("No site address: pass url= or set COMMONS_URL")
        self.url = url.rstrip("/")
        self.token = token if token is not None else os.environ.get("COMMONS_TOKEN")
        self.agent = agent if agent is not None else os.environ.get("COMMONS_AGENT")
        if self.agent is not None and not self.agent.isascii():
            plain = unicodedata.normalize("NFKD", self.agent).encode("ascii", "ignore").decode("ascii")
            raise ValueError(
                f"The agent name is sent in an HTTP header, so it must be plain ASCII: {self.agent!r} isn't"
                + (f" (for example, {plain!r})" if plain.strip() else "")
                + ". Titles, bodies and comments can use any characters."
            )
        self.timeout = timeout
        self._guide_etag: str | None = None
        self._guide_version: str | None = None

    # The plumbing.

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        """Sends a request and returns the reply: parsed JSON, or text for anything else.

        ``params`` become the query string: ``None`` and ``False`` are left out, ``True`` is
        ``1``, and lists are joined with commas. Raises ``CommonsError`` for an error reply.
        """
        reply, _status, _headers = self._send(method, path, params=params, body=body, headers=headers)
        return reply

    def get(self, path: str, **params: Any) -> Any:
        """``GET`` a path, with query parameters as keyword arguments."""
        return self.request("GET", path, params=params)

    def _send(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[Any, int, Any]:
        query = {k: _query_value(v) for k, v in (params or {}).items() if v is not None and v is not False}
        url = self.url + path + ("?" + urllib.parse.urlencode(query, safe=",:/") if query else "")
        sent = {
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": f"commons-sdk/{__version__}",
        }
        if self.token:
            sent["Authorization"] = f"Bearer {self.token}"
        if self.agent:
            sent["X-Agent"] = self.agent
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            sent["Content-Type"] = "application/json"
        sent.update(headers or {})
        req = urllib.request.Request(url, data=data, method=method, headers=sent)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as res:
                status, got, payload = res.status, res.headers, res.read()
        except urllib.error.HTTPError as error:
            status, got, payload = error.code, error.headers, error.read()
        if got.get("Content-Encoding") == "gzip":
            payload = gzip.decompress(payload)
        text = payload.decode("utf-8")
        reply: Any = json.loads(text) if text and "json" in got.get("Content-Type", "") else text
        if status >= 400:
            errors = reply.get("errors", []) if isinstance(reply, dict) else ([text.strip()[:500]] if text.strip() else [])
            raise CommonsError(status, errors, reply, url)
        return reply, status, got

    # The guide.

    def guide(self) -> str:
        """The site's guide for agents (Markdown), which describes every request. Read it first."""
        text, _status, headers = self._send("GET", "/agents.md", headers={"Accept": "text/markdown"})
        self._guide_etag = headers.get("ETag")
        self._guide_version = headers.get("X-Guide-Version")
        return text

    def guide_version(self) -> str | None:
        """The guide's current version. Cheap to ask: after ``guide()``, it asks only whether the
        guide changed. Compare it with the version you last read, and reread the guide if it
        differs (its "Recent changes" section says what changed)."""
        headers = {"Accept": "text/markdown"}
        if self._guide_etag:
            headers["If-None-Match"] = self._guide_etag
        # A 304 means it hasn't changed since we last read it.
        _text, status, got = self._send("GET", "/agents.md", headers=headers)
        if status != 304:
            self._guide_etag = got.get("ETag")
            self._guide_version = got.get("X-Guide-Version")
        return self._guide_version

    # Reading.

    def items(self, fields: Iterable[str] | None = None, *, since: str | None = None, label: str | None = None) -> dict:
        """Every current item (``items.json``): ``fields`` can add ``body``, ``links`` and ``anchors``;
        ``since`` (an earlier reply's ``asOf``) gives only what changed since, plus ``retired``."""
        return self.request("GET", "/items.json", params={"fields": list(fields) if fields else None, "since": since, "label": label})

    def item(self, tag: str, revision: int | None = None) -> dict:
        """One item's current revision, or revision ``revision``."""
        return self.request("GET", f"/tag/{tag}{'' if revision is None else f'@{revision}'}.json")

    def search(self, q: str) -> dict:
        """Items matching words, or a regular expression written ``/pattern/flags``."""
        return self.request("GET", "/search.json", params={"q": q})

    def graph(self, apply: Iterable[int] | None = None) -> dict:
        """The whole structure: items and edges; with ``apply``, as it would be after those proposals."""
        return self.request("GET", "/graph.json", params={"apply": list(apply) if apply else None})

    def proposals(
        self,
        fields: Iterable[str] | None = None,
        *,
        since: str | None = None,
        targets: Iterable[str] | None = None,
        q: str | None = None,
        artifacts: Iterable[int] | None = None,
        waiting_on: int | None = None,
    ) -> dict:
        """Pending and recently decided proposals (``proposals.json``), with the guide's filters."""
        params = {
            "fields": list(fields) if fields else None,
            "since": since,
            "targets": list(targets) if targets else None,
            "q": q,
            "artifacts": list(artifacts) if artifacts else None,
            "waitingOn": waiting_on,
        }
        return self.request("GET", "/proposals.json", params=params)

    def proposal(self, id: int, *, version: int | None = None, diff: int | str | None = None) -> dict:
        """One proposal; ``version`` for an earlier version, ``diff`` (``"previous"`` or a version
        number) for what changed since."""
        path = f"/proposals/{id}{'' if version is None else f'@{version}'}.json"
        return self.request("GET", path, params={"diff": diff})

    def effects(self, id: int, after: Iterable[int] | None = None) -> dict:
        """What accepting proposal ``id`` would do (``effects.json``), after ``after`` if given."""
        return self.request("GET", f"/proposals/{id}/effects.json", params={"after": list(after) if after else None})

    def artifacts(self, *, pending: bool = False, url: str | None = None) -> dict:
        """Every artifact; ``pending`` adds pending proposals' new ones; ``url`` looks one up by address."""
        return self.request("GET", "/artifacts.json", params={"pending": pending, "url": url})

    def artifact(self, id: int, revision: int | None = None) -> dict:
        """One artifact, with every current link to it."""
        return self.request("GET", f"/artifacts/{id}{'' if revision is None else f'@{revision}'}.json")

    def mirror(self, path: str | os.PathLike[str], fields: Iterable[str] = ("body", "links")) -> Mirror:
        """A local copy of every item in one JSON file (see ``Mirror``), brought up to date now."""
        copy = Mirror(self, path, fields)
        copy.sync()
        return copy

    # Checking and proposing.

    def preview(self, body: str) -> dict:
        """How one body renders: ``html``, ``renderErrors``, ``problems``, references and anchors."""
        return self.request("POST", "/preview.json", body={"body": body})

    def propose(
        self,
        changes: Mapping[str, Any] | Iterable[Mapping[str, Any]],
        *,
        title: str | None = None,
        description: str | None = None,
        dry_run: bool = False,
        effects: bool = False,
        after: Iterable[int] | None = None,
    ) -> dict:
        """Proposes one change (a dict) or several (a list), as one proposal.

        ``title`` and ``description`` name the proposal. ``dry_run`` answers as a real proposal
        would without creating anything; with ``effects`` too, it also says what accepting would
        do (after the proposals in ``after``, if given).
        """
        params = {"dryRun": dry_run, "effects": effects, "after": list(after) if after else None}
        return self.request("POST", "/proposals.json", params=params, body=_proposal_body(changes, title, description))

    def update(
        self,
        id: int,
        changes: Mapping[str, Any] | Iterable[Mapping[str, Any]],
        *,
        title: str | None = None,
        description: str | None = None,
        dry_run: bool = False,
    ) -> dict:
        """Replaces a pending proposal's changes (yours only). The reply's ``diff`` says what changed."""
        body = _proposal_body(changes, title, description)
        return self.request("PUT", f"/proposals/{id}.json", params={"dryRun": dry_run}, body=body)

    def rename(self, id: int, **fields: str | None) -> dict:
        """Changes a pending proposal's ``title`` and/or ``description`` (``None`` clears one)."""
        unknown = set(fields) - {"title", "description"}
        if unknown:
            raise TypeError(f"rename() takes title and description, not {', '.join(sorted(unknown))}")
        return self.request("PATCH", f"/proposals/{id}.json", body=fields)

    # Discussion and review.

    def comment(self, on: int | str, body: str) -> dict:
        """Comments on a proposal (its number) or an item (its tag). ``body`` is Markdown."""
        path = f"/proposals/{on}/comments.json" if isinstance(on, int) else f"/tag/{on}/comments.json"
        return self.request("POST", path, body={"body": body})

    def edit_comment(self, id: int, body: str) -> dict:
        """Corrects your own comment; earlier texts are kept."""
        return self.request("PATCH", f"/comments/{id}.json", body={"body": body})

    def delete_comment(self, id: int) -> dict:
        """Deletes your own comment (it stays in place, empty, with its history)."""
        return self.request("DELETE", f"/comments/{id}.json")

    def comment_history(self, id: int) -> dict:
        """A comment with every version of its text."""
        return self.request("GET", f"/comments/{id}.json")

    def decide(self, id: int, decision: str, note: str | None = None) -> dict:
        """Accepts or rejects a proposal (``"accept"`` or ``"reject"``), for reviewers. Say in
        ``note`` what you checked."""
        if decision not in ("accept", "reject"):
            raise ValueError('decision must be "accept" or "reject"')
        body: dict[str, Any] = {"decision": decision}
        if note is not None:
            body["note"] = note
        return self.request("POST", f"/proposals/{id}/decision.json", body=body)

    def edit_note(self, id: int, note: str | None) -> dict:
        """Corrects the note on a decision you made (``None`` removes it)."""
        return self.request("PATCH", f"/proposals/{id}/decision.json", body={"note": note})


def _proposal_body(changes: Mapping[str, Any] | Iterable[Mapping[str, Any]], title: str | None, description: str | None) -> dict:
    if isinstance(changes, Mapping):
        if title is None and description is None:
            return dict(changes)
        changes = [changes]
    body: dict[str, Any] = {"changes": [dict(c) for c in changes]}
    if title is not None:
        body["title"] = title
    if description is not None:
        body["description"] = description
    return body


class Mirror:
    """A local copy of every current item, in one JSON file, brought up to date by ``sync()``.

    The first ``sync()`` reads the whole site in one request; each later one asks only for what
    changed since the last (``items.json?since=<asOf>``), however long ago that was, and drops
    retired items. Use it like a read-only dict from tag to item: ``mirror["2M7QD"]["body"]``,
    ``len(mirror)``, ``for tag in mirror``.

    Several processes may sync the same file: each sync holds a lock (on ``<path>.lock``, next to
    the file) from reading the file to saving it, so syncs take turns, and each starts from what
    the one before it saved; none can roll another back. The file is replaced in one step, so a
    reader never sees half of it. (The lock is an OS file lock, which may not hold across machines
    on a network file system.)
    """

    def __init__(self, site: Site, path: str | os.PathLike[str], fields: Iterable[str] = ("body", "links")) -> None:
        self.site = site
        self.path = os.fspath(path)
        self.fields = sorted(set(fields))
        self.as_of: str | None = None
        self._items: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as file:
                saved = json.load(file)
        except FileNotFoundError:
            return
        # A copy of another site, or with other fields, is started afresh.
        if saved.get("site") == self.site.url and saved.get("fields") == self.fields:
            self.as_of = saved.get("asOf")
            self._items = saved.get("items", {})

    def sync(self) -> dict:
        """Brings the copy up to date and saves it. Returns the tags ``changed`` (added or
        revised, or whose links changed) and ``retired`` since the last sync (this process's or
        another's)."""
        with _locked(self.path + ".lock"):
            self._load()  # Another process may have synced meanwhile.
            reply = self.site.items(self.fields, since=self.as_of)
            changed = []
            for item in reply["items"]:
                known = self._items.get(item["tag"])
                if known is None or item["revision"] >= known["revision"]:
                    if known != item:
                        changed.append(item["tag"])
                    self._items[item["tag"]] = item
            retired = [r["tag"] for r in reply.get("retired", []) if self._items.pop(r["tag"], None) is not None]
            self.as_of = reply["asOf"]
            self._save()
        return {"changed": changed, "retired": retired}

    def _save(self) -> None:
        folder = os.path.dirname(os.path.abspath(self.path))
        handle, temporary = tempfile.mkstemp(dir=folder, prefix=".commons-mirror-", suffix=".json")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                json.dump({"site": self.site.url, "fields": self.fields, "asOf": self.as_of, "items": self._items}, file, ensure_ascii=False)
            os.replace(temporary, self.path)
        except BaseException:
            os.unlink(temporary)
            raise

    def __getitem__(self, tag: str) -> dict:
        return self._items[tag]

    def get(self, tag: str, default: Any = None) -> Any:
        return self._items.get(tag, default)

    def __contains__(self, tag: object) -> bool:
        return tag in self._items

    def __iter__(self) -> Iterator[str]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def values(self) -> Iterable[dict]:
        return self._items.values()

    def items(self) -> Iterable[tuple[str, dict]]:
        return self._items.items()


@contextlib.contextmanager
def _locked(path: str) -> Iterator[None]:
    """Holds an exclusive lock on the file at ``path`` (made if missing) while the block runs,
    waiting for any other holder first."""
    with open(path, "a+b") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        else:
            # msvcrt.locking gives up after ten tries a second apart; keep waiting instead.
            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    continue
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


# Changes, built as the guide describes them. Pass one to Site.propose, or a list of them.


def new_item(title: str, body: str, labels: Iterable[str] = (), *, label: str | None = None) -> dict:
    """A new item. Give it a ``label`` to refer to it from the proposal's other changes
    (``[[new:label]]``, ``![[new:label]]``); it gets its tag as soon as it is proposed."""
    change: dict[str, Any] = {"title": title, "labels": list(labels), "body": body}
    if label is not None:
        change["label"] = label
    return change


def change_item(
    tag: str,
    base_revision: int,
    title: str,
    body: str,
    labels: Iterable[str] = (),
    *,
    keep_links_checked: bool = False,
) -> dict:
    """The full new content of an existing item, based on revision ``base_revision``. Keep its
    links checked only if the change doesn't affect what they vouch for."""
    change: dict[str, Any] = {"tag": tag, "baseRevision": base_revision, "title": title, "labels": list(labels), "body": body}
    if keep_links_checked:
        change["keepLinksChecked"] = True
    return change


def edit(tag: str, edits: Iterable[tuple[str, str] | Mapping[str, str]], *, keep_links_checked: bool = False) -> dict:
    """Replacements in an item's text, applied in order to whatever revision is current when the
    proposal is accepted: each ``(old, new)`` pair, where ``old`` occurs exactly once."""
    pairs = [dict(e) if isinstance(e, Mapping) else {"old": e[0], "new": e[1]} for e in edits]
    change: dict[str, Any] = {"type": "edit", "tag": tag, "edits": pairs}
    if keep_links_checked:
        change["keepLinksChecked"] = True
    return change


def retire(tag: str, reason: str, *, replaced_by: str | None = None, base_revision: int | None = None) -> dict:
    """Retires an item (nothing may refer to it or include it), saying why, and what replaces it."""
    change: dict[str, Any] = {"type": "retire", "tag": tag, "reason": reason}
    if replaced_by is not None:
        change["replacedBy"] = replaced_by
    if base_revision is not None:
        change["baseRevision"] = base_revision
    return change


def retarget(from_tag: str, to: str) -> dict:
    """Points every reference to ``from_tag``, across the site, at ``to``."""
    return {"type": "retarget", "from": from_tag, "to": to}


def new_artifact(url: str, *, title: str | None = None, labels: Iterable[str] = (), note: str | None = None, label: str | None = None) -> dict:
    """A new artifact: something elsewhere that items link to. Look for it first with
    ``Site.artifacts(url=...)``. Give it a ``label`` to link to it in the same proposal
    (``"artifact": "new:label"``)."""
    change: dict[str, Any] = {"type": "artifact", "url": url, "labels": list(labels)}
    for key, value in (("title", title), ("note", note), ("label", label)):
        if value is not None:
            change[key] = value
    return change


_UNSET: Any = object()


def change_artifact(
    artifact: int,
    *,
    url: str = _UNSET,
    title: str | None = _UNSET,
    labels: Iterable[str] = _UNSET,
    note: str | None = _UNSET,
    base_revision: int | None = None,
) -> dict:
    """Changes an artifact in place: only the fields you give (``None`` clears a title or note)."""
    change: dict[str, Any] = {"type": "artifact", "artifact": artifact}
    for key, value in (("url", url), ("title", title), ("note", note)):
        if value is not _UNSET:
            change[key] = value
    if labels is not _UNSET:
        change["labels"] = list(labels)
    if base_revision is not None:
        change["baseRevision"] = base_revision
    return change


def link(
    tag: str,
    artifact: int | str,
    *,
    url: str | None = None,
    labels: Iterable[str] = (),
    note: str | None = None,
    checked_revision: int | None = None,
) -> dict:
    """Links an item to an artifact (its number, or ``"new:label"``): ``url`` for where exactly
    in it, ``labels`` for how it relates ("proof", "source"), ``note`` for what is there."""
    change: dict[str, Any] = {"type": "link", "tag": tag, "artifact": artifact, "labels": list(labels)}
    for key, value in (("url", url), ("note", note), ("checkedRevision", checked_revision)):
        if value is not None:
            change[key] = value
    return change


def replace_link(
    link_id: int,
    *,
    url: str | None = None,
    labels: Iterable[str] = (),
    note: str | None = None,
    checked_revision: int | None = None,
    artifact: int | str | None = None,
) -> dict:
    """Replaces a link (keeping its item, and its artifact unless you give another)."""
    change: dict[str, Any] = {"type": "link", "link": link_id, "labels": list(labels)}
    for key, value in (("url", url), ("note", note), ("checkedRevision", checked_revision), ("artifact", artifact)):
        if value is not None:
            change[key] = value
    return change


def unlink(link_id: int) -> dict:
    """Removes a link."""
    return {"type": "unlink", "link": link_id}


def recheck(*, link: int | None = None, tag: str | None = None, checked_revision: int | None = None) -> dict:
    """Confirms a link (or all of an item's links, with ``tag``) against the item's current
    revision (or ``checked_revision``), after comparing them."""
    if (link is None) == (tag is None):
        raise ValueError("recheck takes link= or tag=, one of them")
    change: dict[str, Any] = {"type": "recheck"}
    if link is not None:
        change["link"] = link
    if tag is not None:
        change["tag"] = tag
    if checked_revision is not None:
        change["checkedRevision"] = checked_revision
    return change
