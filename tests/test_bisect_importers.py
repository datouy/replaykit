"""git bisect 端到端 + 各平台 trace 导入。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from support import make_cassette

from replaykit.bisect import list_candidates, parse_first_bad, run_bisect
from replaykit.importers import detect, import_langfuse, import_native, import_otel
from replaykit.importers import import_openinference, import_trace
from replaykit.schema import E_LLM, E_TOOL


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True,
                         encoding="utf-8", errors="replace", check=False)
    if out.returncode != 0:
        raise RuntimeError(out.stderr)
    return out.stdout.strip()


def build_repo(root: Path, good_until: int, total: int = 4) -> tuple[Path, str, str]:
    """造一个线性历史：前 good_until 个 commit 正常，第 good_until+1 个开始 exit 3。"""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    base = ""
    bad = ""
    for index in range(1, total + 1):
        breaking = index > good_until
        (root / "prog.py").write_text(
            "import sys\n"
            f"BREAKING = {breaking!r}\n"
            "if BREAKING:\n"
            "    sys.exit(3)\n"
            "print('ok')\n",
            encoding="utf-8",
        )
        (root / f"note{index}.md").write_text(f"commit {index}\n", encoding="utf-8")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", f"c{index}{' (breaks the build)' if breaking else ''}")
        sha = _git(root, "rev-parse", "HEAD")
        if index == good_until:
            base = sha
        if breaking and not bad:
            bad = sha
    return root, base, bad


class BisectTest(unittest.TestCase):
    def test_parse_first_bad_accepts_both_git_formats(self) -> None:
        """git 的两种说法都要认：新版交互式输出会把 bad 加引号。"""
        self.assertEqual(
            parse_first_bad("# first bad commit: [a869d254743c] c3 (breaks the build)"),
            "a869d254743c",
        )
        self.assertEqual(
            parse_first_bad("# first 'bad' commit: [a869d254743c] c3 (breaks the build)"),
            "a869d254743c",
        )
        self.assertEqual(parse_first_bad("a869d254743c is the first bad commit"), "a869d254743c")
        self.assertIsNone(parse_first_bad("nothing to see here"))
        self.assertIsNone(parse_first_bad(""))

    def test_finds_first_bad_commit(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="replaykit-bisect-test-"))
        repo, base, expected = build_repo(tmp / "repo", good_until=2, total=4)
        cassette = make_cassette()
        import tempfile as _tf

        cassette_path = Path(_tf.mkdtemp()) / "c.cassette.json"
        from replaykit.cassette import save_cassette

        save_cassette(cassette, cassette_path)
        assertions = Path(tmp) / "a.json"
        assertions.write_text(json.dumps({"allow_exit_codes": [0]}), encoding="utf-8")

        result = run_bisect(
            cassette_path,
            [sys.executable, "prog.py"],
            base=base,
            head="HEAD",
            repo=repo,
            assertions=assertions,
            timeout=120,
            run_root=tmp / "bisect",
        )
        self.assertTrue(result.found, result.log[-2000:])
        self.assertEqual(result.first_bad, expected)
        self.assertGreaterEqual(result.steps, 1)
        self.assertEqual(result.candidates, 2)  # base 之后还有 c3、c4

    def test_list_candidates_ordered(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="replaykit-bisect-list-"))
        repo, base, expected = build_repo(tmp / "repo", good_until=3, total=4)
        candidates = list_candidates(repo, base, "HEAD")
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0], expected)
        self.assertEqual(expected, _git(repo, "rev-parse", "HEAD"))

    def test_dirty_tree_refused_in_place(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="replaykit-bisect-dirty-"))
        repo, base, _ = build_repo(tmp / "repo", good_until=2, total=3)
        (repo / "dirty.txt").write_text("x", encoding="utf-8")
        cassette = make_cassette()
        from replaykit.cassette import save_cassette

        cassette_path = tmp / "c.json"
        save_cassette(cassette, cassette_path)
        with self.assertRaises(RuntimeError):
            run_bisect(cassette_path, [sys.executable, "prog.py"], base=base, head="HEAD",
                       repo=repo, isolated=False, timeout=60, run_root=tmp / "b")


OTEL_PAYLOAD = {
    "resourceSpans": [
        {
            "scopeSpans": [
                {
                    "spans": [
                        {
                            "name": "chat gpt-4o",
                            "spanId": "abc",
                            "attributes": [
                                {"key": "gen_ai.system", "value": {"stringValue": "openai"}},
                                {"key": "gen_ai.request.model",
                                 "value": {"stringValue": "gpt-4o"}},
                                {"key": "gen_ai.prompt.0.role",
                                 "value": {"stringValue": "user"}},
                                {"key": "gen_ai.prompt.0.content",
                                 "value": {"stringValue": "帮我看下测试"}},
                                {"key": "gen_ai.completion.0.content",
                                 "value": {"stringValue": "好的"}},
                                {"key": "gen_ai.usage.input_tokens", "value": {"intValue": "9"}},
                            ],
                        },
                        {
                            "name": "tool.write_file",
                            "spanId": "def",
                            "attributes": [
                                {"key": "tool.name", "value": {"stringValue": "write_file"}},
                                {"key": "tool.arguments",
                                 "value": {"stringValue": "src/a.py"}},
                            ],
                        },
                    ]
                }
            ]
        }
    ]
}


class ImporterTest(unittest.TestCase):
    def test_otel_genai(self) -> None:
        events = import_otel(json.dumps(OTEL_PAYLOAD))
        kinds = [e["event"] for e in events]
        self.assertIn(E_LLM, kinds)
        self.assertIn(E_TOOL, kinds)
        llm = next(e for e in events if e["event"] == E_LLM)
        self.assertEqual(llm["request"]["model"], "gpt-4o")
        self.assertEqual(llm["response"]["body"]["choices"][0]["message"]["content"], "好的")

    def test_langfuse_export(self) -> None:
        text = json.dumps({
            "type": "GENERATION",
            "model": "claude-3-5-sonnet",
            "input": {"messages": [{"role": "user", "content": "hi"}]},
            "output": {"content": "hello"},
        }) + "\n"
        events = import_langfuse(text)
        self.assertEqual(events[0]["provider"], "anthropic")
        self.assertEqual(events[0]["response"]["body"]["choices"][0]["message"]["content"],
                         "hello")

    def test_openinference(self) -> None:
        payload = {
            "spans": [
                {
                    "name": "llm",
                    "attributes": [
                        {"key": "llm.model_name", "value": {"stringValue": "gpt-4o-mini"}},
                        {"key": "llm.input_messages.0.message.role",
                         "value": {"stringValue": "user"}},
                        {"key": "llm.input_messages.0.message.content",
                         "value": {"stringValue": "hi"}},
                        {"key": "llm.output_messages.0.message.content",
                         "value": {"stringValue": "yo"}},
                    ],
                }
            ]
        }
        events = import_openinference(json.dumps(payload))
        self.assertEqual(events[0]["request"]["messages"][0]["content"], "hi")
        self.assertEqual(events[0]["response"]["body"]["choices"][0]["message"]["content"], "yo")

    def test_native_jsonl(self) -> None:
        text = json.dumps({"event": E_TOOL, "name": "read_file",
                           "arguments": {"path": "a"}}) + "\n"
        events = import_native(text)
        self.assertEqual(events[0]["name"], "read_file")

    def test_detect(self) -> None:
        self.assertEqual(detect(json.dumps(OTEL_PAYLOAD)), "otel")
        self.assertEqual(detect('{"event": "llm.call"}\n'), "native")
        self.assertEqual(detect('{"run_type": "llm"}\n'), "langsmith")

    def test_import_trace_inserts_session_start(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "t.jsonl"
        path.write_text(json.dumps({"event": E_LLM, "provider": "openai",
                                    "request": {"model": "m", "messages": []},
                                    "response": {"status": 200, "body": {}}}) + "\n",
                        encoding="utf-8")
        events, importer = import_trace(path)
        self.assertEqual(importer, "native")
        self.assertEqual(events[0]["event"], "session.start")


if __name__ == "__main__":
    unittest.main()
