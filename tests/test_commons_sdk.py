"""Tests for commons_sdk, against a small fake site served on localhost. Run with
``python -m unittest`` from the repository's root."""

import gzip
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import commons_sdk as cs  # noqa: E402


class FakeSite:
    """Records requests and answers each with the next reply queued for its method and path."""

    def __init__(self):
        self.requests = []
        self.replies = {}
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_one(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                path, _, query = self.path.partition("?")
                site.requests.append(
                    {"method": self.command, "path": path, "query": query, "headers": dict(self.headers), "body": json.loads(body) if body else None}
                )
                queue = site.replies.get((self.command, path)) or [(200, {}, {})]
                status, payload, headers = queue.pop(0) if len(queue) > 1 else queue[0]
                if isinstance(payload, (dict, list)):
                    data, ctype = json.dumps(payload).encode(), "application/json; charset=UTF-8"
                else:
                    data, ctype = str(payload).encode(), headers.pop("Content-Type", "text/plain; charset=UTF-8")
                if headers.pop("gzip", False):
                    data = gzip.compress(data)
                    headers["Content-Encoding"] = "gzip"
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_one

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def reply(self, method, path, *replies):
        """Queues replies, each (status, payload) or (status, payload, headers)."""
        self.replies[(method, path)] = [r if len(r) == 3 else (*r, {}) for r in replies]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class SiteTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeSite()
        self.addCleanup(self.fake.close)
        self.site = cs.Site(self.fake.url + "/", "ce_secret", "Tester (model)")

    def last(self):
        return self.fake.requests[-1]

    def test_sends_the_token_agent_and_compression_and_reads_gzip(self):
        self.fake.reply("GET", "/items.json", (200, {"asOf": "t", "items": []}, {"gzip": True}))
        self.assertEqual(self.site.items(["body", "links"], since="2026-12-01T00:00:00Z"), {"asOf": "t", "items": []})
        request = self.last()
        self.assertEqual(request["query"], "fields=body,links&since=2026-12-01T00:00:00Z")
        self.assertEqual(request["headers"]["Authorization"], "Bearer ce_secret")
        self.assertEqual(request["headers"]["X-Agent"], "Tester (model)")
        self.assertEqual(request["headers"]["Accept-Encoding"], "gzip")
        self.assertTrue(request["headers"]["User-Agent"].startswith("commons-sdk/"))

    def test_reads_its_settings_from_the_environment(self):
        env = {"COMMONS_URL": "https://example.org/", "COMMONS_TOKEN": "ce_env", "COMMONS_AGENT": "Env agent"}
        with mock.patch.dict(os.environ, env):
            site = cs.Site()
        self.assertEqual((site.url, site.token, site.agent), ("https://example.org", "ce_env", "Env agent"))
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
            cs.Site()

    def test_refuses_an_agent_name_a_header_cant_carry_and_suggests_one(self):
        with self.assertRaises(ValueError) as caught:
            cs.Site("https://example.org", "t", "Čech descent writer (model)")
        self.assertIn("must be plain ASCII", str(caught.exception))
        self.assertIn("'Cech descent writer (model)'", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            cs.Site("https://example.org", "t", "Ω")
        self.assertNotIn("for example", str(caught.exception), "no suggestion when nothing ASCII is left")
        self.assertEqual(cs.Site("https://example.org", "t", "Cech descent writer (model)").agent, "Cech descent writer (model)")

    def test_query_parameters(self):
        self.fake.reply("GET", "/proposals.json", (200, {}))
        self.site.proposals(["status", "ready"], targets=["2M7QD", "8HT4K"], waiting_on=12)
        self.assertEqual(self.last()["query"], "fields=status,ready&targets=2M7QD,8HT4K&waitingOn=12")
        self.fake.reply("GET", "/artifacts.json", (200, {}))
        self.site.artifacts()
        self.assertEqual(self.last()["query"], "", "False and None are left out")
        self.site.artifacts(pending=True, url="https://example.org/A.lean")
        self.assertEqual(self.last()["query"], "pending=1&url=https://example.org/A.lean")

    def test_paths(self):
        for call, method, path in [
            (lambda: self.site.item("2M7QD"), "GET", "/tag/2M7QD.json"),
            (lambda: self.site.item("2M7QD", 3), "GET", "/tag/2M7QD@3.json"),
            (lambda: self.site.proposal(7, version=2), "GET", "/proposals/7@2.json"),
            (lambda: self.site.effects(7, after=[5, 6]), "GET", "/proposals/7/effects.json"),
            (lambda: self.site.artifact(4, 2), "GET", "/artifacts/4@2.json"),
            (lambda: self.site.graph(), "GET", "/graph.json"),
            (lambda: self.site.search("pair"), "GET", "/search.json"),
            (lambda: self.site.comment(7, "On the proposal."), "POST", "/proposals/7/comments.json"),
            (lambda: self.site.comment("2M7QD", "On the item."), "POST", "/tag/2M7QD/comments.json"),
            (lambda: self.site.edit_comment(9, "Fixed."), "PATCH", "/comments/9.json"),
            (lambda: self.site.delete_comment(9), "DELETE", "/comments/9.json"),
            (lambda: self.site.comment_history(9), "GET", "/comments/9.json"),
            (lambda: self.site.decide(7, "accept", "Checked."), "POST", "/proposals/7/decision.json"),
            (lambda: self.site.edit_note(7, None), "PATCH", "/proposals/7/decision.json"),
            (lambda: self.site.rename(7, title="New"), "PATCH", "/proposals/7.json"),
            (lambda: self.site.preview("Text."), "POST", "/preview.json"),
        ]:
            self.fake.reply(method, path, (200, {}))
            call()
            self.assertEqual((self.last()["method"], self.last()["path"]), (method, path))
        self.assertEqual(self.fake.requests[2]["query"], "")
        self.assertEqual(self.fake.requests[3]["query"], "after=5,6")
        self.assertEqual(self.fake.requests[12]["body"], {"decision": "accept", "note": "Checked."})
        self.assertEqual(self.fake.requests[13]["body"], {"note": None})

    def test_errors_carry_the_status_and_the_sites_messages(self):
        self.fake.reply("POST", "/proposals.json", (409, {"errors": ["2M7QD has changed since revision 1."]}))
        with self.assertRaises(cs.CommonsError) as caught:
            self.site.propose(cs.change_item("2M7QD", 1, "T", "B"))
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.errors, ["2M7QD has changed since revision 1."])
        self.assertIn("409: 2M7QD has changed", str(caught.exception))
        self.fake.reply("GET", "/tag/ABCDE.json", (404, {"errors": ["Not found"], "proposed": {"proposal": 3}}))
        with self.assertRaises(cs.CommonsError) as caught:
            self.site.item("ABCDE")
        self.assertEqual(caught.exception.body["proposed"], {"proposal": 3})
        self.fake.reply("GET", "/graph.json", (502, "Bad gateway"))
        with self.assertRaises(cs.CommonsError) as caught:
            self.site.graph()
        self.assertEqual(caught.exception.errors, ["Bad gateway"])

    def test_proposing_one_change_or_several(self):
        self.fake.reply("POST", "/proposals.json", (201, {"id": 1}))
        one = cs.new_item("Title", "Body.", ["algebra"])
        self.site.propose(one)
        self.assertEqual(self.last()["body"], {"title": "Title", "labels": ["algebra"], "body": "Body."})
        self.assertEqual(self.last()["query"], "")
        self.site.propose(one, title="A proposal", dry_run=True)
        self.assertEqual(self.last()["body"], {"changes": [one], "title": "A proposal"})
        self.assertEqual(self.last()["query"], "dryRun=1")
        self.site.propose([one, cs.retarget("8HT4K", "new:x")], description="Why.", dry_run=True, effects=True, after=[4])
        self.assertEqual(self.last()["body"], {"changes": [one, {"type": "retarget", "from": "8HT4K", "to": "new:x"}], "description": "Why."})
        self.assertEqual(self.last()["query"], "dryRun=1&effects=1&after=4")
        self.fake.reply("PUT", "/proposals/1.json", (200, {"id": 1}))
        self.site.update(1, [one], title="Revised")
        self.assertEqual((self.last()["method"], self.last()["body"]), ("PUT", {"changes": [one], "title": "Revised"}))
        with self.assertRaises(TypeError):
            self.site.rename(1, name="x")
        with self.assertRaises(ValueError):
            self.site.decide(1, "approve")

    def test_guide_and_its_version(self):
        guide = (200, "# Guide", {"Content-Type": "text/markdown; charset=utf-8", "ETag": '"abc"', "X-Guide-Version": "0123456789"})
        self.fake.reply("GET", "/agents.md", guide, (304, "", {"ETag": '"abc"'}))
        self.assertEqual(self.site.guide(), "# Guide")
        self.assertEqual(self.site.guide_version(), "0123456789")
        self.assertEqual(self.last()["headers"]["If-None-Match"], '"abc"', "after reading it, only asks whether it changed")
        self.fake.reply("GET", "/agents.md", (200, "# Guide 2", {"Content-Type": "text/markdown", "ETag": '"def"', "X-Guide-Version": "9876543210"}))
        self.assertEqual(self.site.guide_version(), "9876543210")


class MirrorTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeSite()
        self.addCleanup(self.fake.close)
        self.site = cs.Site(self.fake.url, "t", "a")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "site.json")

    def test_first_sync_reads_everything_then_only_what_changed(self):
        a1, b1 = {"tag": "AAAAA", "revision": 1, "body": "A", "links": []}, {"tag": "BBBBB", "revision": 2, "body": "B", "links": []}
        self.fake.reply("GET", "/items.json", (200, {"asOf": "t1", "items": [a1, b1]}))
        mirror = self.site.mirror(self.path)
        self.assertEqual(self.last_query(), "fields=body,links")
        self.assertEqual((len(mirror), mirror["AAAAA"]["body"], sorted(mirror)), (2, "A", ["AAAAA", "BBBBB"]))

        # Since then: A revised, B's links changed (same revision), an older copy of A repeated, C added, B retired.
        a2 = {**a1, "revision": 2, "body": "A2"}
        b1_linked = {**b1, "links": [{"id": 1}]}
        c1 = {"tag": "CCCCC", "revision": 1, "body": "C", "links": []}
        self.fake.reply("GET", "/items.json", (200, {"asOf": "t2", "items": [a2, b1_linked, c1, a1], "retired": []}))
        self.assertEqual(mirror.sync(), {"changed": ["AAAAA", "BBBBB", "CCCCC"], "retired": []})
        self.assertEqual(self.last_query(), "fields=body,links&since=t1")
        self.assertEqual(mirror["AAAAA"]["body"], "A2", "an older revision coming back doesn't replace a newer one")
        self.assertEqual(mirror["BBBBB"]["links"], [{"id": 1}])

        self.fake.reply("GET", "/items.json", (200, {"asOf": "t3", "items": [], "retired": [{"tag": "BBBBB"}, {"tag": "ZZZZZ"}]}))
        self.assertEqual(mirror.sync(), {"changed": [], "retired": ["BBBBB"]})
        self.assertNotIn("BBBBB", mirror)

        # Saved: another copy picks up where this one left off.
        again = cs.Mirror(self.site, self.path)
        self.assertEqual((again.as_of, sorted(again)), ("t3", ["AAAAA", "CCCCC"]))

    def test_a_copy_of_another_site_or_other_fields_starts_afresh(self):
        self.fake.reply("GET", "/items.json", (200, {"asOf": "t1", "items": [{"tag": "AAAAA", "revision": 1}]}))
        self.site.mirror(self.path)
        self.assertEqual(cs.Mirror(self.site, self.path, ["body"]).as_of, None)
        self.assertEqual(cs.Mirror(cs.Site("https://example.org", "t", "a"), self.path).as_of, None)
        self.assertEqual(cs.Mirror(self.site, self.path, ["links", "body"]).as_of, "t1", "the order of fields doesn't matter")

    def test_syncs_of_one_file_take_turns_so_none_rolls_another_back(self):
        class StubSite:
            def __init__(self, replies, before=None):
                self.url, self.replies, self.before, self.sinces = "https://example.org", replies, before, []

            def items(self, fields, since=None):
                self.sinces.append(since)
                if self.before:
                    self.before()
                return self.replies.pop(0)

        cs.Mirror(StubSite([{"asOf": "t0", "items": [{"tag": "AAAAA", "revision": 1}]}]), self.path).sync()
        # A starts first, and its reply is slow; B starts while A waits for it.
        fetching, release = threading.Event(), threading.Event()

        def slow():
            fetching.set()
            release.wait(5)

        a = cs.Mirror(StubSite([{"asOf": "t1", "items": [{"tag": "AAAAA", "revision": 2}]}], before=slow), self.path)
        b_site = StubSite([{"asOf": "t2", "items": [{"tag": "AAAAA", "revision": 3}], "retired": []}])
        b = cs.Mirror(b_site, self.path)
        first = threading.Thread(target=a.sync)
        first.start()
        self.assertTrue(fetching.wait(5))
        second = threading.Thread(target=b.sync)
        second.start()
        second.join(0.5)
        self.assertTrue(second.is_alive(), "the second sync waits for the first to save")
        release.set()
        first.join(5)
        second.join(5)
        with open(self.path, encoding="utf-8") as file:
            saved = json.load(file)
        self.assertEqual((saved["asOf"], saved["items"]["AAAAA"]["revision"]), ("t2", 3), "the newest sync is what stays")
        self.assertEqual(b_site.sinces, ["t1"], "the second started from what the first saved")

    def last_query(self):
        return self.fake.requests[-1]["query"]


class ChangesTest(unittest.TestCase):
    def test_changes_are_built_as_the_guide_describes_them(self):
        self.assertEqual(cs.new_item("T", "B", ["x"], label="t"), {"title": "T", "labels": ["x"], "body": "B", "label": "t"})
        self.assertEqual(
            cs.change_item("2M7QD", 3, "T", "B", keep_links_checked=True),
            {"tag": "2M7QD", "baseRevision": 3, "title": "T", "labels": [], "body": "B", "keepLinksChecked": True},
        )
        self.assertEqual(
            cs.edit("2M7QD", [("old", "new"), {"old": "a", "new": ""}]),
            {"type": "edit", "tag": "2M7QD", "edits": [{"old": "old", "new": "new"}, {"old": "a", "new": ""}]},
        )
        self.assertEqual(cs.retire("8HT4K", "A duplicate.", replaced_by="2M7QD"), {"type": "retire", "tag": "8HT4K", "reason": "A duplicate.", "replacedBy": "2M7QD"})
        self.assertEqual(
            cs.new_artifact("https://example.org/A.lean", title="A", labels=["Lean 4"], label="a"),
            {"type": "artifact", "url": "https://example.org/A.lean", "labels": ["Lean 4"], "title": "A", "label": "a"},
        )
        self.assertEqual(cs.change_artifact(4, title=None, base_revision=2), {"type": "artifact", "artifact": 4, "title": None, "baseRevision": 2})
        self.assertEqual(
            cs.link("2M7QD", "new:a", url="https://example.org/A.lean#L1-L9", labels=["proof"], note="`x`"),
            {"type": "link", "tag": "2M7QD", "artifact": "new:a", "labels": ["proof"], "url": "https://example.org/A.lean#L1-L9", "note": "`x`"},
        )
        self.assertEqual(cs.replace_link(5, labels=["proof"], checked_revision=2), {"type": "link", "link": 5, "labels": ["proof"], "checkedRevision": 2})
        self.assertEqual(cs.unlink(5), {"type": "unlink", "link": 5})
        self.assertEqual(cs.recheck(tag="2M7QD"), {"type": "recheck", "tag": "2M7QD"})
        with self.assertRaises(ValueError):
            cs.recheck()


if __name__ == "__main__":
    unittest.main()
