import json
import sys
import unittest
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import gh_read  # noqa: E402


def answer(status=200, body="", ctype="application/json"):
    data = body.encode() if isinstance(body, str) else body
    r = mock.Mock(status_code=status, ok=status < 400, headers={"Content-Type": ctype, "Content-Length": str(len(data))})
    r.iter_content = lambda chunk_size: (data[i:i + chunk_size] for i in range(0, len(data), chunk_size))
    return r


class TestTarget(unittest.TestCase):
    def test_what_gh_read_reads(self):
        for target in ("/repos/sgl-project/sglang/pulls/1", "/repos/a/b/compare/v0.5.9...abc",
                       "/repos/a/b/contents/python/x.py?ref=abc", "/search/issues?q=repo:a/b is:pr aiter",
                       "https://api.github.com/repos/a/b/actions/jobs/1/logs"):
            self.assertTrue(gh_read.api_url(target).startswith("https://api.github.com/"), target)
        self.assertEqual(gh_read.api_url("/repos/a/b/pulls?state=all"), "https://api.github.com/repos/a/b/pulls?state=all")

    def test_what_it_refuses(self):
        for target in ("/user", "/orgs/a", "repos/a/b", "/repos/a/../../user", "/repos/a/b/./x", "/repos/a//b",
                       "/repos/a/b/%2e%2e/x", "/repos/a/b/%2F", "/repos/a\\b", "/repos/a b", "/repos/a/b/",
                       "https://github.com/repos/a/b", "https://api.github.com.evil/repos/a/b",
                       "https://t@api.github.com/repos/a/b", "http://api.github.com/repos/a/b",
                       "/repos/a/b?q=\u00e9", "/repos/a/b\n/x"):
            self.assertIsNone(gh_read.api_url(target), target)

    def test_fields_of_an_object_a_list_and_a_search(self):
        self.assertEqual(gh_read.pick({"a": 1, "b": 2}, ["a", "c"]), {"a": 1})
        self.assertEqual(gh_read.pick([{"a": 1, "b": 2}, {"b": 3}], ["a"]), [{"a": 1}, {}])
        self.assertEqual(gh_read.pick({"total_count": 2, "items": [{"number": 1, "body": "x"}]}, ["number"]),
                         {"total_count": 2, "items": [{"number": 1}]})
        self.assertEqual(gh_read.pick("text", ["a"]), "text")


class TestMain(unittest.TestCase):
    def run_main(self, argv, *answers, env=None):
        out = []
        with mock.patch.dict("os.environ", env if env is not None else {"GH_PAT": "secret-token"}, clear=True), \
                mock.patch("gh_read.requests.get", side_effect=list(answers)) as get, \
                mock.patch("gh_read.time.sleep") as sleep, \
                mock.patch("sys.stdout.write", side_effect=out.append), \
                mock.patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)) + "\n")):
            rc = gh_read.main(argv)
        return rc, "".join(out), get, sleep

    def test_a_get_with_the_token_and_only_the_fields_asked(self):
        rc, out, get, _ = self.run_main(["/repos/a/b/pulls/1", "--fields", "title, state"],
                                        answer(body='{"title": "t", "state": "open", "body": "long"}'))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), {"title": "t", "state": "open"})
        url, kwargs = get.call_args.args[0], get.call_args.kwargs
        self.assertEqual(url, "https://api.github.com/repos/a/b/pulls/1")
        self.assertEqual(kwargs["headers"]["Authorization"], "token secret-token")
        self.assertEqual(kwargs["headers"]["Accept"], "application/vnd.github+json")
        self.assertNotIn("secret-token", out)

    def test_a_diff_a_file_and_a_log_grep(self):
        _, out, get, _ = self.run_main(["/repos/a/b/pulls/1", "--diff"], answer(body="diff --git a b"))
        self.assertEqual(get.call_args.kwargs["headers"]["Accept"], "application/vnd.github.diff")
        self.assertEqual(out, "diff --git a b\n")
        _, _, get, _ = self.run_main(["/repos/a/b/contents/f.py?ref=s", "--raw"], answer(body="x"))
        self.assertEqual(get.call_args.kwargs["headers"]["Accept"], "application/vnd.github.raw")
        _, out, _, _ = self.run_main(["/repos/a/b/actions/jobs/1/logs", "--grep", "Cloning into"],
                                     answer(body="a\n10:01 Cloning into 'sglang'\nb", ctype="text/plain"))
        self.assertEqual(out, "10:01 Cloning into 'sglang'\n")
        rc, out, get, _ = self.run_main(["/repos/a/b", "--grep", "("])
        self.assertEqual(rc, 1)
        get.assert_not_called()
        with self.assertRaises(SystemExit):  # one kind at a time
            self.run_main(["/repos/a/b", "--diff", "--raw"])

    def test_a_refused_target_is_never_fetched(self):
        rc, out, get, _ = self.run_main(["/user"])
        self.assertEqual(rc, 1)
        self.assertIn("refused", out)
        get.assert_not_called()

    def test_an_error_answer_fails_and_says_why(self):
        rc, out, _, _ = self.run_main(["/repos/a/b/pulls/99999"], answer(404, '{"message": "Not Found"}'))
        self.assertEqual((rc, out), (1, "gh-read: HTTP 404: Not Found\n"))

    def test_a_server_error_is_tried_again_then_given_up(self):
        rc, out, get, sleep = self.run_main(["/repos/a/b"], answer(502, "bad gateway"), answer(200, "{}"))
        self.assertEqual((rc, get.call_count), (0, 2))
        rc, out, get, sleep = self.run_main(["/repos/a/b"], *[answer(503, "x")] * 3)
        self.assertEqual((rc, get.call_count, sleep.call_count), (1, 3, 2))
        rc, out, get, _ = self.run_main(["/repos/a/b"], *[requests.ConnectionError("x")] * 3)
        self.assertEqual(rc, 1)
        self.assertIn("no answer (ConnectionError)", out)

    def test_a_long_answer_is_cut_and_says_so(self):
        with mock.patch.object(gh_read, "MAX_BYTES", 10):
            rc, out, _, _ = self.run_main(["/repos/a/b/pulls/1", "--diff"], answer(body="é" * 20))
            self.assertEqual(rc, 0)
            # Read just past the cut: its size is not known, nor said.
            self.assertTrue(out.startswith("é" * 5 + "\ngh-read: cut at 10 bytes; narrow it"), out)
            rc, out, _, _ = self.run_main(["/repos/a/b/actions/jobs/1/logs", "--grep", "é"], answer(body="é" * 20))
            self.assertTrue(out.startswith("é" * 5 + "\ngh-read: cut at 10 of 40 bytes"), out)  # read whole

    def test_an_answer_cut_off_while_it_was_read_is_tried_again(self):
        def broken(chunk_size):
            yield b'{"title": '
            raise requests.exceptions.ChunkedEncodingError("connection reset")
        cut_off = answer(body="")
        cut_off.iter_content = broken
        rc, out, get, sleep = self.run_main(["/repos/a/b/pulls/1", "--fields", "title"], cut_off,
                                            answer(body='{"title": "t"}'))
        self.assertEqual((rc, get.call_count, sleep.call_count), (0, 2, 1))
        self.assertEqual(json.loads(out), {"title": "t"})
        cut_off.close.assert_called_once()
        rc, out, get, _ = self.run_main(["/repos/a/b/pulls/1"], *[cut_off] * 3)
        self.assertEqual((rc, out), (1, "gh-read: no answer (ChunkedEncodingError)\n"))

    def test_a_huge_answer_is_never_read_whole(self):
        read = []

        def chunks(chunk_size):
            for i in range(10_000):  # 655 MB, were it all read
                read.append(i)
                yield b"x" * chunk_size
        huge = answer(body="")
        huge.iter_content = chunks
        rc, out, _, _ = self.run_main(["/repos/a/b/tarball/main"], huge)
        self.assertEqual(rc, 0)
        self.assertLessEqual(len(read), gh_read.MAX_BYTES // 65536 + 2)
        huge.close.assert_called_once()
        self.assertIn("gh-read: cut at 200,000", out)
        # A log searched with --grep is read further, to READ_MAX_BYTES, and says so.
        read.clear()
        huge = answer(body="")
        huge.iter_content = chunks
        with mock.patch.object(gh_read, "READ_MAX_BYTES", 1_000_000):
            rc, out, _, _ = self.run_main(["/repos/a/b/actions/jobs/1/logs", "--grep", "Cloning"], huge)
        self.assertLessEqual(len(read), 1_000_000 // 65536 + 2)
        self.assertIn("searched the first 1,000,000 bytes of the answer only", out)

    def test_no_token_sends_no_authorization(self):
        _, _, get, _ = self.run_main(["/repos/a/b"], answer(body="{}"), env={})
        self.assertNotIn("Authorization", get.call_args.kwargs["headers"])


if __name__ == "__main__":
    unittest.main()
