import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gozcu  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
TOPICS = [
    {"id": "scope-design", "title": "Scope", "keywords": ["spec-driven"]},
    {"id": "build-review-test", "title": "Build", "keywords": ["pipeline"]},
    {"id": "mobile", "title": "Mobile", "keywords": ["android"]},
]
CLAIM_UBER = {"id": "c-11111111", "topic": "build-review-test", "company": "Uber",
              "claim": "uReview rates 75% useful.", "figure": "75% useful",
              "url": "https://example.com/uber-review", "label": "company",
              "published": "2025-08-12", "found": "2026-11-01", "status": "active",
              "supersedes": None, "run": "seed"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.defaults = self.tmp / "defaults"
        self.defaults.mkdir()
        (self.defaults / "config.json").write_text(json.dumps(gozcu.DEFAULT_CONFIG))
        (self.defaults / "topics.json").write_text(json.dumps(TOPICS))
        (self.defaults / "sources.json").write_text("[]")
        (self.defaults / "profile.example.md").write_text("# Profile\nprivate: Acme Corp\nrole: dev\n")
        self.home = self.tmp / "home"
        env = {"GOZCU_HOME": str(self.home), "GOZCU_TODAY": "2026-12-19",
               "GOZCU_ALLOW_FILE_URLS": "1"}
        patcher = unittest.mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        p2 = unittest.mock.patch.object(gozcu, "DEFAULTS_DIR", self.defaults)
        p2.start()
        self.addCleanup(p2.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = gozcu.main(list(argv))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def ok(self, *argv):
        code, out, err = self.run_cli(*argv)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def set_ledger(self, *claims):
        (self.home / "ledger.jsonl").write_text("".join(json.dumps(c) + "\n" for c in claims))

    def ledger(self):
        return [json.loads(l) for l in (self.home / "ledger.jsonl").read_text().splitlines() if l]


import unittest.mock  # noqa: E402


class InitConfigTests(Base):
    def test_init_idempotent(self):
        first = self.ok("init")
        self.assertIn("config.json", first["created"])
        self.assertEqual(first["missing_defaults"], [])
        (self.home / "config.json").write_text(json.dumps({**gozcu.DEFAULT_CONFIG, "language": "tr"}))
        second = self.ok("init")
        self.assertEqual(second["created"], [])
        self.assertEqual(json.loads((self.home / "config.json").read_text())["language"], "tr")
        self.assertTrue((self.home / "profile.md").exists())

    def test_init_missing_defaults(self):
        (self.defaults / "topics.json").unlink()
        out = self.ok("init")
        self.assertEqual(out["missing_defaults"], ["topics.json"])
        self.assertFalse((self.home / "topics.json").exists())

    def test_config_validation(self):
        self.ok("init")
        self.assertEqual(self.ok("config", "get", "language"), "en")
        self.assertEqual(self.ok("config", "set", "language", "tr")["language"], "tr")
        self.assertEqual(self.run_cli("config", "set", "language", "de")[0], 1)
        self.assertEqual(self.run_cli("config", "set", "max_researchers", "abc")[0], 1)
        self.assertEqual(self.run_cli("config", "set", "max_researchers", "0")[0], 1)
        self.assertEqual(self.run_cli("config", "set", "nope", "1")[0], 1)
        self.assertEqual(self.ok("config", "set", "max_researchers", "3")["max_researchers"], 3)
        self.assertEqual(self.ok("config", "get")["language"], "tr")

    def test_requires_init(self):
        self.assertEqual(self.run_cli("config", "get")[0], 2)


class RunOpenTests(Base):
    def setUp(self):
        super().setUp()
        self.ok("init")

    def test_first_scan_uses_default_lookback(self):
        out = self.ok("run-open", "--mode", "scan")
        self.assertEqual(out["run_id"], "2026-12-19-scan")
        self.assertEqual((out["since"], out["until"]), ("2026-11-19", "2026-12-19"))
        self.assertEqual(out["language"], "en")
        self.assertEqual(out["home"], str(self.home.resolve()))
        for k in ("run_dir", "notes_dir", "claims_dir", "context_dir", "report_path"):
            self.assertTrue(os.path.isabs(out[k]))
        self.assertTrue((Path(out["context_dir"]) / "mobile.md").exists())

    def test_later_scan_uses_last_scan_and_days_override(self):
        (self.home / "state.json").write_text(json.dumps({"last_scan": "2026-12-01", "runs": []}))
        self.assertEqual(self.ok("run-open", "--mode", "scan")["since"], "2026-12-01")
        out = self.ok("run-open", "--mode", "scan", "--days", "7")
        self.assertEqual(out["since"], "2026-12-12")
        self.assertEqual(out["run_id"], "2026-12-19-scan-2")

    def test_topic_selection_and_context(self):
        self.set_ledger(CLAIM_UBER)
        out = self.ok("run-open", "--mode", "scan", "--topic", "build-review-test")
        self.assertEqual(out["topics"], ["build-review-test"])
        ctx = (Path(out["context_dir"]) / "build-review-test.md").read_text()
        self.assertIn("- [company] Uber: uReview rates 75% useful. (https://example.com/uber-review, 2025-08-12) c-11111111", ctx)
        self.assertEqual(self.run_cli("run-open", "--mode", "scan", "--topic", "zzz")[0], 2)

    def test_deep_slug_and_collision(self):
        a = self.ok("run-open", "--mode", "deep", "--question", "How do teams use AI code review?!")
        self.assertEqual(a["run_id"], "2026-12-19-deep-how-do-teams-use-ai-code-review")
        b = self.ok("run-open", "--mode", "deep", "--question", "How do teams use AI code review?!")
        self.assertEqual(b["run_id"], a["run_id"] + "-2")
        c = self.ok("run-open", "--mode", "deep", "--question", "x", "--days", "10")
        self.assertEqual(c["since"], "2026-12-09")
        self.assertEqual(self.run_cli("run-open", "--mode", "deep")[0], 2)


class RunOpenExtraTests(Base):
    def setUp(self):
        super().setUp()
        self.ok("init")

    def test_question_file(self):
        qf = self.tmp / "q.txt"
        qf.write_text("  How is AI review gated in Zürich?\n\n", encoding="utf-8")
        out = self.ok("run-open", "--mode", "deep", "--question-file", str(qf))
        self.assertEqual(out["question"], "How is AI review gated in Zürich?")
        self.assertTrue(out["candidates_dir"].endswith("candidates"))
        self.assertEqual(self.run_cli("run-open", "--mode", "deep", "--question", "a",
                                      "--question-file", str(qf))[0], 2)
        self.assertEqual(self.run_cli("run-open", "--mode", "deep", "--question-file",
                                      str(self.tmp / "none.txt"))[0], 2)
        qf.write_text("  \n")
        self.assertEqual(self.run_cli("run-open", "--mode", "deep", "--question-file", str(qf))[0], 2)

    def test_invalid_topic_id(self):
        for bad in ("../x", "Mobile", "-a", "a b"):
            code, _, err = self.run_cli("run-open", "--mode", "scan", f"--topic={bad}")
            self.assertEqual(code, 2, bad)
            self.assertIn("invalid topic id", err)

    def test_run_id_validation(self):
        for cmd in (("feeds",), ("check",), ("run-close",), ("ledger", "merge"), ("ledger", "show")):
            for bad in ("../x", "A", "-a", "a/b"):
                self.assertEqual(self.run_cli(*cmd, "--run", bad)[0], 2, (cmd, bad))
        f = self.tmp / "s.jsonl"
        f.write_text("")
        self.assertEqual(self.run_cli("ledger", "import", "--file", str(f), "--run", "../x")[0], 2)

    def test_partial_window_uses_topic_last_scan(self):
        (self.home / "state.json").write_text(json.dumps({
            "last_scan": "2026-12-01", "runs": [],
            "topic_last_scan": {"mobile": "2026-12-15", "scope-design": "2026-11-20"}}))
        # earliest over selected topics; a per-topic date older than last_scan loses to last_scan
        self.assertEqual(self.ok("run-open", "--mode", "scan", "--topic", "mobile")["since"], "2026-12-15")
        out = self.ok("run-open", "--mode", "scan", "--topic", "mobile", "--topic", "build-review-test")
        self.assertEqual(out["since"], "2026-12-01")
        self.assertTrue(out["partial"])
        self.assertEqual(self.ok("run-open", "--mode", "scan", "--topic", "scope-design")["since"], "2026-12-01")

    def test_partial_window_without_any_scan(self):
        out = self.ok("run-open", "--mode", "scan", "--topic", "mobile")
        self.assertEqual(out["since"], "2026-11-19")

    def test_context_default_limit(self):
        claims = [{**CLAIM_UBER, "id": f"c-{i:08x}", "published": f"2025-01-{i % 28 + 1:02d}"}
                  for i in range(60)]
        self.set_ledger(*claims)
        out = self.ok("run-open", "--mode", "scan", "--topic", "build-review-test")
        ctx = (Path(out["context_dir"]) / "build-review-test.md").read_text().splitlines()
        self.assertEqual(len(ctx), 50)
        code, text, _ = self.run_cli("ledger", "context", "--topic", "build-review-test")
        self.assertEqual(len(text.strip().splitlines()), 50)


class FeedsTests(Base):
    def setUp(self):
        super().setUp()
        self.ok("init")
        self.write_sources()

    def write_sources(self):
        sources = [
            {"id": "rss", "feed_url": (FIX / "rss.xml").as_uri(), "topics": ["mobile"]},
            {"id": "atom", "feed_url": (FIX / "atom.xml").as_uri(), "topics": []},
            {"id": "broken", "feed_url": (self.tmp / "missing.xml").as_uri(), "topics": []},
            {"id": "nofeed", "feed_url": None, "topics": []},
        ]
        (self.home / "sources.json").write_text(json.dumps(sources))

    def feed_file(self, name, entries, encoding="utf-8", doctype=""):
        items = "".join(
            f"<item><title>{t}</title><link>{u}</link><pubDate>{d}</pubDate>"
            f"<description>{x}</description></item>" for t, u, d, x in entries)
        xml = (f'<?xml version="1.0" encoding="{encoding}"?>{doctype}'
               f'<rss version="2.0"><channel><title>t</title>{items}</channel></rss>')
        path = self.tmp / name
        path.write_bytes(xml.encode(encoding))
        return path

    def set_sources(self, *sources):
        (self.home / "sources.json").write_text(json.dumps(list(sources)))

    def feeds(self, *run_args):
        run = self.ok("run-open", "--mode", "scan", *run_args)
        out = self.ok("feeds", "--run", run["run_id"])
        return run, out, Path(run["run_dir"])

    def test_feeds(self):
        run = self.ok("run-open", "--mode", "scan")
        out = self.ok("feeds", "--run", run["run_id"])
        self.assertEqual((out["items"], out["matched"], out["unmatched"], out["undated"], out["failed"]),
                         (2, 2, 0, 1, 1))
        self.assertEqual(out["sources_fetched"], 2)
        self.assertEqual(out["per_topic"], {"scope-design": 1, "build-review-test": 1, "mobile": 0})
        self.assertTrue(out["candidates_dir"].endswith("candidates"))
        cand = json.loads((Path(run["run_dir"]) / "candidates.json").read_text())
        by_url = {i["url"]: i for i in cand["items"]}
        self.assertEqual(set(by_url), {"https://example.com/rss-a", "https://example.com/atom-1"})
        # source topics (mobile) do not leak into non-topical sources' items
        self.assertEqual(by_url["https://example.com/rss-a"]["topics"], ["scope-design"])
        self.assertEqual(by_url["https://example.com/rss-a"]["published"], "2026-12-14")
        self.assertEqual(by_url["https://example.com/atom-1"]["topics"], ["build-review-test"])
        self.assertEqual(cand["unmatched"], [])
        self.assertEqual(cand["failed"][0]["source"], "broken")

    def test_unmatched_and_hint(self):
        f = self.feed_file("a.xml", [("Nothing relevant", "https://e.com/u1", "Mon, 14 Dec 2026 10:00:00 GMT", "plain")])
        g = self.feed_file("b.xml", [("Also nothing", "https://e.com/u2", "Tue, 15 Dec 2026 10:00:00 GMT", "x")])
        self.set_sources({"id": "a", "feed_url": f.as_uri(), "topics": ["mobile"]},
                         {"id": "b", "feed_url": g.as_uri(), "topics": ["scope-design", "mobile"]})
        run, out, d = self.feeds()
        self.assertEqual((out["matched"], out["unmatched"]), (0, 2))
        cand = json.loads((d / "candidates.json").read_text())
        hints = {i["url"]: i["hint_topics"] for i in cand["unmatched"]}
        self.assertEqual(hints, {"https://e.com/u1": ["mobile"], "https://e.com/u2": ["scope-design", "mobile"]})
        lines = (d / "candidates" / "unmatched.md").read_text().splitlines()
        self.assertEqual(lines[0], "# unmatched \u2014 2 items (showing 2)")
        self.assertEqual(lines[1], "- 2026-12-15 | b | Also nothing | https://e.com/u2 | hint: scope-design,mobile")

    def test_topical_source_contributes_topics(self):
        f = self.feed_file("a.xml", [("Release notes", "https://e.com/t1", "Mon, 14 Dec 2026 10:00:00 GMT", "x")])
        self.set_sources({"id": "a", "feed_url": f.as_uri(), "topics": ["mobile", "build-review-test"],
                          "topical": True})
        run, out, d = self.feeds()
        self.assertEqual((out["matched"], out["unmatched"]), (1, 0))
        item = json.loads((d / "candidates.json").read_text())["items"][0]
        self.assertEqual(item["topics"], ["mobile", "build-review-test"])

    def test_word_boundary_matching(self):
        topics = [{"id": "scope-design", "title": "S", "keywords": ["prd", "spec-driven"]},
                  {"id": "mobile", "title": "M", "keywords": ["android"]}]
        (self.home / "topics.json").write_text(json.dumps(topics))
        e = [("The prdx tool", "https://e.com/w1", "Mon, 14 Dec 2026 10:00:00 GMT", "subprd and androids"),
             ("Writing a PRD.", "https://e.com/w2", "Mon, 14 Dec 2026 10:00:00 GMT", "x"),
             ("Spec-Driven, really", "https://e.com/w3", "Mon, 14 Dec 2026 10:00:00 GMT", "x"),
             ("(Android) news", "https://e.com/w4", "Mon, 14 Dec 2026 10:00:00 GMT", "x")]
        f = self.feed_file("a.xml", e)
        self.set_sources({"id": "a", "feed_url": f.as_uri(), "topics": ["mobile"]})
        run, out, d = self.feeds()
        cand = json.loads((d / "candidates.json").read_text())
        self.assertEqual({i["url"]: i["topics"] for i in cand["items"]},
                         {"https://e.com/w2": ["scope-design"], "https://e.com/w3": ["scope-design"],
                          "https://e.com/w4": ["mobile"]})
        self.assertEqual([i["url"] for i in cand["unmatched"]], ["https://e.com/w1"])

    def test_dedupe_merges_topics_across_sources(self):
        f = self.feed_file("a.xml", [("Pipeline news", "https://e.com/d", "Mon, 14 Dec 2026 10:00:00 GMT", "x")])
        g = self.feed_file("b.xml", [("Pipeline news", "https://e.com/d", "Mon, 14 Dec 2026 10:00:00 GMT", "x")])
        self.set_sources({"id": "a", "feed_url": f.as_uri(), "topics": ["mobile"], "topical": True},
                         {"id": "b", "feed_url": g.as_uri(), "topics": ["scope-design"], "topical": True})
        run, out, d = self.feeds()
        items = json.loads((d / "candidates.json").read_text())["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(sorted(items[0]["topics"]), ["build-review-test", "mobile", "scope-design"])

    def test_per_topic_files_format_and_cap(self):
        self.ok("config", "set", "max_candidates_per_topic", "2")
        e = [(f"Android | item\n{i}", f"https://e.com/p{i}", f"Mon, {10 + i} Dec 2026 10:00:00 GMT", "x")
             for i in range(4)]
        f = self.feed_file("a.xml", e)
        self.set_sources({"id": "a", "feed_url": f.as_uri(), "topics": []})
        run, out, d = self.feeds()
        mobile = (d / "candidates" / "mobile.md").read_text().splitlines()
        self.assertEqual(mobile[0], "# mobile \u2014 4 items (showing 2)")
        self.assertEqual(mobile[1], "- 2026-12-13 | a | Android item 3 | https://e.com/p3")
        self.assertEqual(len(mobile), 3)
        self.assertEqual(out["per_topic"]["mobile"], 4)
        # empty topics still get a file
        self.assertEqual((d / "candidates" / "scope-design.md").read_text().strip(),
                         "# scope-design \u2014 0 items (showing 0)")
        self.assertTrue((d / "candidates" / "unmatched.md").is_file())
        cand = json.loads((d / "candidates.json").read_text())
        self.assertEqual(len(cand["items"]), 4)

    def test_unmatched_cap_and_deep_files(self):
        e = [(f"Nothing {i}", f"https://e.com/n{i}", "Mon, 14 Dec 2026 10:00:00 GMT", "x") for i in range(70)]
        f = self.feed_file("a.xml", e)
        self.set_sources({"id": "a", "feed_url": f.as_uri(), "topics": ["mobile"]})
        run = self.ok("run-open", "--mode", "deep", "--question", "q", "--days", "10")
        self.ok("feeds", "--run", run["run_id"])
        cdir = Path(run["run_dir"]) / "candidates"
        self.assertEqual(sorted(p.name for p in cdir.iterdir()), ["all.md", "unmatched.md"])
        for name in ("all.md", "unmatched.md"):
            lines = (cdir / name).read_text().splitlines()
            self.assertEqual(lines[0], lines[0].split(" \u2014")[0] + " \u2014 70 items (showing 60)")
            self.assertEqual(len(lines), 61)

    def test_doctype_refused(self):
        dt_ = '<!DOCTYPE rss [<!ENTITY x "y">]>'
        e = [("Spec-driven", "https://e.com/x", "Mon, 14 Dec 2026 10:00:00 GMT", "x")]
        srcs = []
        for name, enc in (("u8.xml", "utf-8"), ("u16.xml", "utf-16"), ("u16le.xml", "utf-16-le")):
            xml = (f'<?xml version="1.0" encoding="UTF-16"?>{dt_}<rss version="2.0"><channel>'
                   f'<item><title>Spec-driven</title><link>https://e.com/x</link>'
                   f'<pubDate>Mon, 14 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>')
            path = self.tmp / name
            path.write_bytes(xml.encode(enc))
            srcs.append({"id": name, "feed_url": path.as_uri(), "topics": []})
        srcs.append({"id": "plain", "feed_url": self.feed_file("p.xml", e, doctype="<!doctype html>").as_uri(),
                     "topics": []})
        self.set_sources(*srcs)
        run, out, d = self.feeds()
        self.assertEqual((out["items"], out["failed"]), (0, 4))
        cand = json.loads((d / "candidates.json").read_text())
        self.assertTrue(all("DOCTYPE" in f["error"] for f in cand["failed"]))

    def test_file_scheme_needs_env_flag(self):
        f = self.feed_file("a.xml", [("Spec-driven", "https://e.com/f", "Mon, 14 Dec 2026 10:00:00 GMT", "x")])
        self.set_sources({"id": "a", "feed_url": f.as_uri(), "topics": []},
                         {"id": "ftp", "feed_url": "ftp://example.com/feed", "topics": []})
        with unittest.mock.patch.dict(os.environ, {"GOZCU_ALLOW_FILE_URLS": ""}):
            run, out, d = self.feeds()
        self.assertEqual((out["items"], out["failed"]), (0, 2))
        errs = [f["error"] for f in json.loads((d / "candidates.json").read_text())["failed"]]
        self.assertTrue(all("scheme" in e for e in errs))

    def test_too_large(self):
        class R:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def read(s, n): return b"x" * n
        self.set_sources({"id": "big", "feed_url": "https://example.com/big", "topics": []})
        with unittest.mock.patch.object(gozcu.urllib.request, "urlopen", lambda req, timeout: R()):
            run, out, d = self.feeds()
        self.assertEqual(json.loads((d / "candidates.json").read_text())["failed"],
                         [{"source": "big", "error": "too large"}])

    def test_deadline(self):
        import threading
        release = threading.Event()
        self.addCleanup(release.set)
        real = gozcu.fetch

        def slow(url, timeout):
            if "slow" in url:
                release.wait(10)
            return real(url, timeout)
        f = self.feed_file("fast.xml", [("Spec-driven", "https://e.com/q", "Mon, 14 Dec 2026 10:00:00 GMT", "x")])
        self.set_sources({"id": "fast", "feed_url": f.as_uri(), "topics": []},
                         {"id": "slow", "feed_url": "https://example.com/slow", "topics": []})
        with unittest.mock.patch.object(gozcu, "fetch", slow), \
                unittest.mock.patch.object(gozcu, "FEED_DEADLINE", 0.3):
            run, out, d = self.feeds()
        self.assertEqual(out["items"], 1)
        self.assertEqual(json.loads((d / "candidates.json").read_text())["failed"],
                         [{"source": "slow", "error": "deadline"}])

    def test_window_narrows_with_days(self):
        run = self.ok("run-open", "--mode", "scan", "--days", "7")
        out = self.ok("feeds", "--run", run["run_id"])
        self.assertEqual(out["items"], 1)

    def test_user_agent_sent(self):
        seen = {}

        class R:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def read(s, n): return (FIX / "rss.xml").read_bytes()

        def fake(req, timeout):
            seen["ua"] = req.get_header("User-agent")
            return R()
        with unittest.mock.patch.object(gozcu.urllib.request, "urlopen", fake):
            gozcu.fetch("https://example.com/feed", 5)
        self.assertTrue(seen["ua"].startswith("gozcu/"))


class LedgerTests(Base):
    def setUp(self):
        super().setUp()
        self.ok("init")
        self.run = self.ok("run-open", "--mode", "scan")

    def claims_file(self, text):
        p = Path(self.run["claims_dir"]) / "mobile.jsonl"
        p.write_text(text)
        return p

    def test_merge_valid_and_duplicate(self):
        self.claims_file((FIX / "claims_valid.jsonl").read_text())
        out = self.ok("ledger", "merge", "--run", self.run["run_id"])
        self.assertEqual((out["added"], out["duplicates"]), (2, 0))
        self.assertEqual(len(out["added_ids"]), 2)
        entry = self.ledger()[0]
        self.assertTrue(entry["id"].startswith("c-") and len(entry["id"]) == 10)
        self.assertEqual((entry["found"], entry["status"], entry["run"]),
                         ("2026-12-19", "active", self.run["run_id"]))
        again = self.ok("ledger", "merge", "--run", self.run["run_id"])
        self.assertEqual((again["added"], again["duplicates"]), (0, 2))
        self.assertEqual(len(self.ledger()), 2)

    def test_invalid_lines_report_file_line(self):
        p = self.claims_file((FIX / "claims_invalid.jsonl").read_text())
        code, out, err = self.run_cli("ledger", "merge", "--run", self.run["run_id"])
        self.assertEqual(code, 1)
        res = json.loads(out)
        self.assertEqual(res["added"], 1)
        self.assertEqual([(i["file"], i["line"]) for i in res["invalid"]],
                         [(str(p), 2), (str(p), 3), (str(p), 5), (str(p), 6)])
        self.assertIn("label", res["invalid"][1]["error"])
        self.assertIn("http", res["invalid"][2]["error"])
        self.assertIn("published", res["invalid"][3]["error"])

    def base_claim(self, **kw):
        c = {"topic": "mobile", "company": "Google", "claim": "Old claim", "figure": "10%",
             "url": "https://example.com/old", "label": "company", "published": "2026-01-01"}
        c.update(kw)
        return json.dumps(c) + "\n"

    def test_supersedes(self):
        self.claims_file(self.base_claim())
        old_id = self.ok("ledger", "merge", "--run", self.run["run_id"])["added_ids"][0]
        self.claims_file(self.base_claim(claim="New claim", figure="20%", url="https://example.com/new",
                                         supersedes=old_id, relation="updates"))
        out = self.ok("ledger", "merge", "--run", self.run["run_id"])
        self.assertEqual((out["added"], out["superseded"], out["disputed"]), (1, 1, 0))
        self.assertEqual(out["superseded_ids"], [old_id])
        led = {c["id"]: c for c in self.ledger()}
        self.assertEqual(led[old_id]["status"], "superseded")
        new = led[out["added_ids"][0]]
        self.assertEqual((new["status"], new["supersedes"]), ("active", old_id))
        self.assertNotIn("relation", new)

    def test_disputes(self):
        self.claims_file(self.base_claim())
        old_id = self.ok("ledger", "merge", "--run", self.run["run_id"])["added_ids"][0]
        self.claims_file(self.base_claim(claim="Counter", figure="2%", url="https://example.com/c",
                                         supersedes=old_id, relation="disputes"))
        out = self.ok("ledger", "merge", "--run", self.run["run_id"])
        self.assertEqual((out["disputed"], out["superseded"], out["disputed_ids"]), (1, 0, [old_id]))
        self.assertEqual({c["id"]: c for c in self.ledger()}[old_id]["status"], "disputed")

    def test_supersedes_errors(self):
        self.claims_file(self.base_claim(supersedes="c-deadbeef") +
                         self.base_claim(url="https://example.com/z", relation="disputes"))
        code, out, _ = self.run_cli("ledger", "merge", "--run", self.run["run_id"])
        self.assertEqual(code, 1)
        self.assertEqual(len(json.loads(out)["invalid"]), 2)

    def test_context_and_import(self):
        f = self.tmp / "seed.jsonl"
        f.write_text(self.base_claim() + self.base_claim(claim="Newer", figure="5%", url="https://example.com/n",
                                                          published="2026-06-01"))
        res = self.ok("ledger", "import", "--file", str(f), "--run", "2026-12-19-baseline")
        self.assertEqual(res["added"], 2)
        self.assertEqual(self.ledger()[0]["run"], "2026-12-19-baseline")
        code, out, _ = self.run_cli("ledger", "context", "--topic", "mobile", "--limit", "1")
        self.assertEqual(code, 0)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], r"^- \[company\] Google: Newer \(https://example.com/n, 2026-06-01\) c-[0-9a-f]{8}$")
        self.assertEqual(self.run_cli("ledger", "import", "--file", str(self.tmp / "no"), "--run", "x")[0], 2)


class LedgerExtraTests(Base):
    def setUp(self):
        super().setUp()
        self.ok("init")
        self.run = self.ok("run-open", "--mode", "scan")

    def test_non_utf8_claims_file(self):
        good = json.dumps({"topic": "mobile", "company": "Google", "claim": "ok", "url": "https://e.com/a",
                           "label": "company"}).encode()
        bad = b'{"topic": "mobile", "company": "G\xff\xfe", "claim": "x", "url": "https://e.com/b", "label": "company"}'
        (Path(self.run["claims_dir"]) / "m.jsonl").write_bytes(good + b"\n" + bad + b"\n\xff\xfe not json\n")
        code, out, _ = self.run_cli("ledger", "merge", "--run", self.run["run_id"])
        res = json.loads(out)
        self.assertEqual(res["added"], 2)   # the bad bytes are replaced, the line stays valid JSON
        self.assertEqual([i["line"] for i in res["invalid"]], [3])
        self.assertEqual(code, 1)
        self.assertEqual(self.run_cli("check", "--run", self.run["run_id"])[0], 1)  # no traceback

    def test_show(self):
        old = {**CLAIM_UBER}
        new = {**CLAIM_UBER, "id": "c-22222222", "claim": "uReview now 80% useful.", "figure": "80% useful",
               "url": "https://example.com/uber-2", "published": None, "found": "2026-12-19",
               "supersedes": "c-11111111", "run": self.run["run_id"]}
        other = {**CLAIM_UBER, "id": "c-33333333", "figure": None, "run": "other"}
        old["status"] = "superseded"
        self.set_ledger(old, new, other)
        code, out, _ = self.run_cli("ledger", "show", "--run", self.run["run_id"])
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(lines[1], "- c-22222222 [company] Uber: uReview now 80% useful. (80% useful) \u2014 "
                                   "https://example.com/uber-2 (n/a) {active}")
        self.assertIn("- c-11111111 [company] Uber: uReview rates 75% useful. (75% useful) \u2014 "
                      "https://example.com/uber-review (2025-08-12) {superseded}", lines)
        self.assertNotIn("c-33333333", out)
        empty = self.run_cli("ledger", "show", "--run", "nothing-here")[1]
        self.assertEqual(empty.count("- (none)"), 2)


class CheckTests(Base):
    def setUp(self):
        super().setUp()
        self.ok("init")
        self.set_ledger(CLAIM_UBER)

    def open(self, mode, lang):
        self.ok("config", "set", "language", lang)
        if mode == "scan":
            run = self.ok("run-open", "--mode", "scan")
        else:
            run = self.ok("run-open", "--mode", "deep", "--question", "agent review")
        self.run = run
        return run

    def report(self, name, edit=None):
        text = (FIX / name).read_text()
        if edit:
            text = edit(text)
        Path(self.run["report_path"]).write_text(text)

    def check(self):
        code, out, _ = self.run_cli("check", "--run", self.run["run_id"])
        res = json.loads(out)
        self.assertEqual(code, 0 if res["ok"] else 1)
        return res

    def rules(self):
        return sorted({p["rule"] for p in self.check()["problems"]})

    def test_passing_reports(self):
        for mode, lang in (("scan", "en"), ("scan", "tr"), ("deep", "en"), ("deep", "tr")):
            with self.subTest(mode=mode, lang=lang):
                self.open(mode, lang)
                self.report(f"good_{mode}_{lang}.md")
                self.assertEqual(self.check(), {"ok": True, "problems": []})

    def test_rule1(self):
        for lang, heading in (("en", "## Watch list"), ("tr", "## İzlenecekler")):
            self.open("scan", lang)
            self.report(f"good_scan_{lang}.md", lambda t: t.replace(heading + "\n", "## Other\n"))
            res = self.check()
            self.assertEqual(self.rules(), [1])
            self.assertIn(heading, res["problems"][0]["message"])
        self.open("scan", "en")
        self.report("good_scan_en.md", lambda t: t.replace("# gozcu scan 2026-12-19\n", "", 1))
        self.assertEqual(self.rules(), [1])
        self.report("good_scan_en.md", lambda t: t.replace("## Summary", "## Sources_x").replace("## Sources\n", "## Summary\n"))
        self.assertIn(1, self.rules())

    def test_rule1_wrong_language_headings(self):
        self.open("scan", "en")
        self.report("good_scan_tr.md")
        self.assertIn(1, self.rules())

    def test_rule2_figure_needs_link_and_label(self):
        self.open("scan", "en")
        self.report("good_scan_en.md", lambda t: t.replace("Nothing numeric here.", "Adoption is up 40% this year."))
        res = self.check()
        self.assertEqual(self.rules(), [2])
        self.assertEqual({p["line"] for p in res["problems"]}, {14})
        self.assertEqual(len(res["problems"]), 2)
        self.report("good_scan_en.md", lambda t: t.replace(" [company claim] ([Uber blog](https://example.com/uber-review))", " ([Uber blog](https://example.com/uber-review))"))
        res = self.check()
        self.assertEqual([p["rule"] for p in res["problems"]], [2])
        self.assertIn("label", res["problems"][0]["message"])
        self.report("good_scan_en.md", lambda t: t.replace("[company claim] ([Uber blog](https://example.com/uber-review))", "[company claim]"))
        self.assertIn("link", self.check()["problems"][0]["message"])

    def test_rule2_tr_needs_tr_tags(self):
        self.open("scan", "tr")
        self.report("good_scan_tr.md", lambda t: t.replace("[şirket beyanı]", "[company claim]"))
        self.assertEqual(self.rules(), [2])

    def test_rule2_ignores_years_dates_versions(self):
        self.open("scan", "en")
        self.report("good_scan_en.md", lambda t: t.replace(
            "Nothing numeric here.",
            "In 2026 on 2026-12-01 version 1.2.3 and Claude 3.5 shipped; see c-11111111 and v2."))
        self.assertEqual(self.check()["ok"], True)
        self.report("good_scan_en.md", lambda t: t.replace("Nothing numeric here.", "Builds got 3x faster."))
        self.assertEqual(self.rules(), [2])
        self.report("good_scan_en.md", lambda t: t.replace("Nothing numeric here.", "About 120 engineers joined."))
        self.assertEqual(self.rules(), [2])

    def test_rule2_sources_section_exempt(self):
        self.open("scan", "en")
        self.report("good_scan_en.md", lambda t: t + "- Article from 2026 with 99% claims [Blog](https://example.com/uber-review)\n")
        self.assertTrue(self.check()["ok"])

    def test_rule3_unknown_link(self):
        self.open("scan", "en")
        self.report("good_scan_en.md", lambda t: t.replace("Nothing numeric here.", "See [thing](https://evil.example.org/x)."))
        res = self.check()
        self.assertEqual(self.rules(), [3])
        self.assertEqual(res["problems"][0]["line"], 14)

    def test_rule3_allowed_via_candidates_and_claims_and_sources(self):
        self.open("scan", "en")
        run_dir = Path(self.run["run_dir"])
        (run_dir / "candidates.json").write_text(json.dumps({"items": [{"url": "https://example.com/cand/"}], "failed": []}))
        (run_dir / "claims" / "a.jsonl").write_text(json.dumps({"url": "https://example.com/from-claims"}) + "\n")
        self.report("good_scan_en.md", lambda t: t.replace(
            "Nothing numeric here.",
            "See [a](https://example.com/cand), [b](https://example.com/from-claims) and [c](https://example.com/feed-item)."))
        self.assertTrue(self.check()["ok"])

    def test_rule4(self):
        self.open("scan", "en")
        sec = "## Changed or invalidated claims\n- c-11111111 was refined by a newer post.\n"
        self.report("good_scan_en.md", lambda t: t.replace(sec, "## Changed or invalidated claims\nNone.\n"))
        self.assertTrue(self.check()["ok"])
        self.report("good_scan_en.md", lambda t: t.replace(sec, "## Changed or invalidated claims\nSomething changed.\n"))
        self.assertEqual(self.rules(), [4])
        self.report("good_scan_en.md", lambda t: t.replace(sec, "## Changed or invalidated claims\n"))
        self.assertEqual(self.rules(), [4])
        self.report("good_scan_en.md", lambda t: t.replace("c-11111111", "c-22222222"))
        self.assertEqual(self.rules(), [4])
        self.open("scan", "tr")
        self.report("good_scan_tr.md", lambda t: t.replace("Yok.", "None."))
        self.assertEqual(self.rules(), [4])

    def test_rule4_superseded_ids_required(self):
        self.open("scan", "en")
        new = {**CLAIM_UBER, "id": "c-22222222", "url": "https://example.com/u2",
               "supersedes": "c-11111111", "run": self.run["run_id"]}
        self.set_ledger({**CLAIM_UBER, "status": "superseded"}, new)
        sec = "## Changed or invalidated claims\n- c-11111111 was refined by a newer post.\n"
        self.report("good_scan_en.md")
        self.assertTrue(self.check()["ok"])
        self.report("good_scan_en.md", lambda t: t.replace(sec, "## Changed or invalidated claims\nNone.\n"))
        res = self.check()
        self.assertEqual(self.rules(), [4])
        self.assertIn("c-11111111", res["problems"][0]["message"])
        self.report("good_scan_en.md", lambda t: t.replace("c-11111111", "c-22222222"))
        res = self.check()
        self.assertEqual(self.rules(), [4])
        self.assertIn("c-11111111", res["problems"][0]["message"])
        self.assertIn("missing", res["problems"][0]["message"])

    def test_rule5_bulleted_private_line(self):
        (self.home / "profile.md").write_text("# P\n- Private: Globex Inc\n* private:   Initech\n")
        self.open("scan", "en")
        self.report("good_scan_en.md", lambda t: t.replace("Nothing numeric here.", "About globex inc."))
        self.assertEqual(self.rules(), [5])
        self.report("good_scan_en.md", lambda t: t.replace("Nothing numeric here.", "About initech."))
        self.assertEqual(self.rules(), [5])

    def test_rule4_not_applied_to_deep(self):
        self.open("deep", "en")
        self.report("good_deep_en.md")
        self.assertTrue(self.check()["ok"])

    def test_rule5_private_profile_lines(self):
        self.open("scan", "en")
        self.report("good_scan_en.md", lambda t: t.replace("Nothing numeric here.", "Relevant to acme corp teams."))
        res = self.check()
        self.assertEqual(self.rules(), [5])
        self.assertEqual(res["problems"][0]["line"], 14)
        self.assertNotIn("Acme", json.dumps(res))
        self.report("good_scan_en.md", lambda t: t.replace("Nothing numeric here.", "Relevant to a dev."))
        self.assertTrue(self.check()["ok"])  # only `private:` lines are protected

    def test_missing_report(self):
        self.open("scan", "en")
        self.assertEqual(self.rules(), [1])


class RunCloseTests(Base):
    def setUp(self):
        super().setUp()
        self.ok("init")
        self.set_ledger(CLAIM_UBER)

    def test_requires_passing_check(self):
        run = self.ok("run-open", "--mode", "scan")
        Path(run["report_path"]).write_text("no title\n")
        code, out, err = self.run_cli("run-close", "--run", run["run_id"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])
        self.assertFalse((self.home / "reports" / f"{run['run_id']}.md").exists())
        self.assertIsNone(json.loads((self.home / "state.json").read_text())["last_scan"])

    def test_scan_updates_state(self):
        run = self.ok("run-open", "--mode", "scan")
        shutil.copyfile(FIX / "good_scan_en.md", run["report_path"])
        out = self.ok("run-close", "--run", run["run_id"])
        self.assertEqual(out["last_scan"], "2026-12-19")
        state = json.loads((self.home / "state.json").read_text())
        self.assertEqual(state, {"last_scan": "2026-12-19", "runs": [run["run_id"]]})
        self.assertTrue((self.home / "reports" / f"{run['run_id']}.md").is_file())

    def test_partial_scan_sets_topic_last_scan(self):
        (self.home / "state.json").write_text(json.dumps({"last_scan": "2026-12-01", "runs": []}))
        run = self.ok("run-open", "--mode", "scan", "--topic", "mobile")
        self.assertTrue(run["partial"])
        shutil.copyfile(FIX / "good_scan_en.md", run["report_path"])
        out = self.ok("run-close", "--run", run["run_id"])
        state = json.loads((self.home / "state.json").read_text())
        self.assertEqual(state["last_scan"], "2026-12-01")
        self.assertEqual(state["topic_last_scan"], {"mobile": "2026-12-19"})
        self.assertEqual(out["last_scan"], "2026-12-01")

    def test_days_override_changes_no_state(self):
        for extra in ((), ("--topic", "mobile")):
            run = self.ok("run-open", "--mode", "scan", "--days", "7", *extra)
            self.assertTrue(run["days_override"])
            shutil.copyfile(FIX / "good_scan_en.md", run["report_path"])
            self.ok("run-close", "--run", run["run_id"])
        state = json.loads((self.home / "state.json").read_text())
        self.assertIsNone(state["last_scan"])
        self.assertNotIn("topic_last_scan", state)

    def test_all_topics_listed_explicitly_is_full(self):
        run = self.ok("run-open", "--mode", "scan", *sum((["--topic", t["id"]] for t in TOPICS), []))
        self.assertFalse(run["partial"])

    def test_deep_keeps_last_scan(self):
        (self.home / "state.json").write_text(json.dumps({"last_scan": "2026-12-01", "runs": []}))
        run = self.ok("run-open", "--mode", "deep", "--question", "agent review")
        shutil.copyfile(FIX / "good_deep_en.md", run["report_path"])
        self.ok("run-close", "--run", run["run_id"])
        state = json.loads((self.home / "state.json").read_text())
        self.assertEqual(state["last_scan"], "2026-12-01")
        self.assertEqual(state["runs"], [run["run_id"]])


if __name__ == "__main__":
    unittest.main()


GOOD_PAGE = {
    "language": "tr",
    "brief": "Uber, inceleme aracının yorumlarının %75'ini yararlı bulduğunu söylüyor.",
    "lead": {
        "kicker": "Build, review ve release · Uber",
        "headline": "Uber review agent yorumlarının çoğunu yararlı buluyor",
        "dek": "Şirketin kendi ölçümü.",
        "paragraphs": ["Uber yararlı yorum oranını 75% olarak bildiriyor."],
        "stats": [{"value": "%75", "caption": "yararlı yorum"}],
        "source": {"title": "Uber blog", "url": "https://example.com/uber-review", "date": "2025-08-12"},
        "label": "company",
    },
    "stories": [],
    "implications": {"items": [{"text": "Review agent'ı önce shadow mode'da dene."}]},
    "corrections": [],
    "watch": [{"title": "Android", "text": "Release notlarını izle."}],
    "quiet": [{"title": "Mobil", "text": "Pencerede yeni bir şey yok."}],
    "sources": [{"title": "Uber blog", "url": "https://example.com/uber-review",
                 "label": "company", "date": None}],
}


class PublishTests(Base):
    def setUp(self):
        super().setUp()
        self.ok("init")
        self.set_ledger(CLAIM_UBER)
        self.ok("config", "set", "language", "tr")
        self.run = self.ok("run-open", "--mode", "scan")
        shutil.copyfile(FIX / "good_scan_tr.md", self.run["report_path"])
        self.ok("run-close", "--run", self.run["run_id"])
        self.page_json = Path(self.run["run_dir"]) / "page.tr.json"

    def publish(self, page, *extra):
        self.page_json.write_text(json.dumps(page, ensure_ascii=False))
        code, out, _ = self.run_cli("publish", "--run", self.run["run_id"], *extra)
        return code, json.loads(out)

    def messages(self, page):
        code, res = self.publish(page)
        self.assertEqual(code, 1)
        return [f"{p['path']}: {p['message']}" for p in res["problems"]]

    def test_plan_defaults_to_last_run_and_config_language(self):
        plan = self.ok("publish", "--plan")
        self.assertEqual(plan["run_id"], self.run["run_id"])
        self.assertEqual(plan["language"], "tr")
        self.assertTrue(plan["page_json"].endswith("page.tr.json"))
        self.assertTrue(plan["published"].endswith(f"{self.run['run_id']}.html"))
        en = self.ok("publish", "--plan", "--lang", "en")
        self.assertTrue(en["published"].endswith(f"{self.run['run_id']}.en.html"))

    def test_renders_escaped_page(self):
        page = json.loads(json.dumps(GOOD_PAGE))
        page["lead"]["dek"] = "Şirket & ölçüm \"tırnak\""
        code, res = self.publish(page)
        self.assertEqual(code, 0, res)
        html_text = Path(res["published"]).read_text()
        self.assertIn('<html lang="tr">', html_text)
        self.assertIn("Şirket &amp; ölçüm &quot;tırnak&quot;", html_text)
        self.assertIn("şirket beyanı", html_text)
        self.assertIn("12 Ağustos 2025", html_text)
        self.assertIn("Sakin masalar", html_text)
        self.assertIn('href="https://example.com/uber-review"', html_text)
        self.assertEqual(Path(res["page_html"]).read_text(), html_text)

    def test_figure_must_come_from_report(self):
        page = json.loads(json.dumps(GOOD_PAGE))
        page["lead"]["paragraphs"].append("Oran sonra 82% oldu.")
        self.assertTrue(any("figure '82'" in m for m in self.messages(page)))

    def test_number_format_and_rounding_allowed(self):
        report = Path(self.run["report_path"])
        report.write_text(report.read_text().replace(
            "- 2026 eğilimleri hakkında sayısız bir madde.",
            "- Spec Kit 156.3k star gösteriyor [şirket beyanı] ([repo](https://example.com/uber-review))."))
        page = json.loads(json.dumps(GOOD_PAGE))
        page["lead"]["paragraphs"].append("Spec Kit 156,3 bin star, yani 156 bin üstü.")
        code, res = self.publish(page)
        self.assertEqual(code, 0, res)

    def test_url_must_come_from_report(self):
        page = json.loads(json.dumps(GOOD_PAGE))
        page["lead"]["source"]["url"] = "https://evil.example.com/x"
        self.assertTrue(any("does not appear in report.md" in m for m in self.messages(page)))

    def test_html_label_and_quiet_rules(self):
        page = json.loads(json.dumps(GOOD_PAGE))
        page["lead"]["headline"] = "<script>alert(1)</script>"
        page["lead"]["label"] = "rumor"
        page["quiet"][0]["text"] = "En yeni yazı 75 gün önce."
        page["implications"]["items"][0]["text"] = "Oran %75."
        msgs = self.messages(page)
        self.assertTrue(any("no HTML" in m for m in msgs))
        self.assertTrue(any(m.startswith("lead.label") for m in msgs))
        self.assertTrue(any("quiet desks must not contain figures" in m for m in msgs))
        self.assertTrue(any("item has no label" in m for m in msgs))

    def test_corrections_required_for_superseded(self):
        newer = dict(CLAIM_UBER, id="c-22222222", supersedes="c-11111111", run=self.run["run_id"],
                     claim="uReview rates 80% useful.", figure="80% useful")
        old = dict(CLAIM_UBER, status="superseded")
        self.set_ledger(old, newer)
        report = Path(self.run["report_path"])
        report.write_text(report.read_text().replace(
            "## Değişen ya da geçersizleşen iddialar\nYok.",
            "## Değişen ya da geçersizleşen iddialar\n- c-11111111 yerini c-22222222'ye bıraktı."))
        msgs = self.messages(GOOD_PAGE)
        self.assertTrue(any("missing superseded or disputed ids: c-11111111" in m for m in msgs))

    def test_private_profile_text_refused(self):
        page = json.loads(json.dumps(GOOD_PAGE))
        page["brief"] = "Acme Corp için önemli."
        self.assertTrue(any("private" in m for m in self.messages(page)))

    def test_requires_page_file_and_passing_report(self):
        code, _, err = self.run_cli("publish", "--run", self.run["run_id"])
        self.assertEqual(code, 2)
        self.assertIn("page file not found", err)
        Path(self.run["report_path"]).write_text("no title\n")
        code, res = self.publish(GOOD_PAGE)
        self.assertEqual(code, 1)
        self.assertIn("rule", res["problems"][0])

    def test_nothing_new_page(self):
        page = json.loads(json.dumps(GOOD_PAGE))
        page["lead"] = None
        code, res = self.publish(page)
        self.assertEqual(code, 0, res)
        self.assertIn("Bu pencerede yeni bir şey yok.", Path(res["published"]).read_text())

    def test_archive_sidebar_lists_earlier_editions(self):
        code, first = self.publish(GOOD_PAGE)
        self.assertEqual(code, 0, first)
        first_html = Path(first["published"]).read_text()
        self.assertIn("Önceki sayılar", first_html)
        self.assertIn("Henüz önceki sayı yok.", first_html)
        self.assertIn('<script src="archive.js"></script>', first_html)

        second_run = self.ok("run-open", "--mode", "scan", "--days", "3")
        shutil.copyfile(FIX / "good_scan_tr.md", second_run["report_path"])
        self.ok("run-close", "--run", second_run["run_id"])
        page = json.loads(json.dumps(GOOD_PAGE))
        page["lead"]["headline"] = "İkinci sayının manşeti"
        (Path(second_run["run_dir"]) / "page.tr.json").write_text(json.dumps(page, ensure_ascii=False))
        code, out, err = self.run_cli("publish", "--run", second_run["run_id"])
        self.assertEqual(code, 0, err)
        second_html = Path(json.loads(out)["published"]).read_text()
        self.assertIn(f'href="{self.run["run_id"]}.html"', second_html)
        self.assertNotIn("Henüz önceki sayı yok.", second_html)
        self.assertIn('<li class="current"><a href="' + second_run["run_id"] + '.html"', second_html)

        js = (self.home / "reports" / "archive.js").read_text()
        self.assertTrue(js.startswith("window.GOZCU_ARCHIVE = "))
        data = json.loads(js[len("window.GOZCU_ARCHIVE = "):].rstrip().rstrip(";"))
        ids = [e["run_id"] for e in data["entries"]["tr"]]
        self.assertEqual(ids, [second_run["run_id"], self.run["run_id"]])
        self.assertEqual(data["entries"]["tr"][0]["headline"], "İkinci sayının manşeti")
        # The English list falls back to the Turkish pages.
        self.assertEqual([e["lang"] for e in data["entries"]["en"]], ["tr", "tr"])


class NotesCheckTests(Base):
    SOURCES = [
        {"id": "uber-eng", "name": "Uber Engineering", "url": "https://uber.com/blog", "feed_url": None,
         "topics": ["build-review-test", "mobile"]},
        {"id": "gh-changelog", "name": "GitHub changelog", "url": "https://github.blog/changelog",
         "feed_url": "https://github.blog/changelog/feed", "topics": ["build-review-test"]},
    ]

    def setUp(self):
        super().setUp()
        self.ok("init")
        (self.home / "sources.json").write_text(json.dumps(self.SOURCES))
        topics = [dict(t) for t in TOPICS]
        topics[1]["companies"] = ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L"]
        (self.home / "topics.json").write_text(json.dumps(topics))
        self.run = self.ok("run-open", "--mode", "scan")
        self.notes = Path(self.run["notes_dir"])

    def notes_check(self):
        code, out, _ = self.run_cli("notes-check", "--run", self.run["run_id"])
        res = json.loads(out)
        self.assertEqual(code, 0 if res["ok"] else 1)
        return [p["message"] for p in res["problems"]]

    def test_run_open_writes_hand_check_lists(self):
        ctx = Path(self.run["context_dir"])
        build = (ctx / "build-review-test.sources.md").read_text()
        self.assertIn("- uber-eng — Uber Engineering — https://uber.com/blog", build)
        self.assertNotIn("gh-changelog", build)
        self.assertIn("(none:", (ctx / "scope-design.sources.md").read_text())

    def test_missing_section_sources_and_searches(self):
        (self.notes / "mobile.md").write_text("# mobile\n\n## Takeaway\nNothing.\n")
        (self.notes / "build-review-test.md").write_text(
            "# build\n\n## Checked\n- search: a b c — in window: none\n- search: d e f — in window: none\n\n## Gaps\n- x\n")
        msgs = self.notes_check()
        self.assertTrue(any("missing '## Checked'" in m for m in msgs))
        self.assertTrue(any("2 search line(s)" in m and "at least 4" in m for m in msgs))
        self.assertTrue(any("hand-check sources not listed" in m and "uber-eng" in m for m in msgs))

    def test_complete_notes_pass(self):
        searches = "".join(f"- search: q{i} — in window: none\n" for i in range(4))
        (self.notes / "build-review-test.md").write_text(
            "# build\n\n## Checked\n- source: uber-eng — newest: 2026-12-18\n" + searches)
        (self.notes / "scope-design.md").write_text(
            "# scope\n\n## Checked\n" + "".join(f"* Search: s{i} — none\n" for i in range(3)))
        self.assertEqual(self.notes_check(), [])

    def test_empty_notes_dir(self):
        self.assertEqual(self.notes_check(), ["no notes files"])
