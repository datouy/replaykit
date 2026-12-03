"""本地可视化查看器（`replaykit view`）：端点契约、模式优先级、起停与前端自包含。"""
from __future__ import annotations

import io
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock
from urllib.parse import urlparse

from support import make_cassette

from replaykit import view
from replaykit.diff import diff_events
from replaykit.schema import load_jsonl, write_jsonl

ROOT = Path(__file__).resolve().parents[1]
DEMO_CASSETTE = ROOT / "examples" / "demo" / "demo.cassette.json"
# fixture 必须进仓库：之前它躺在 examples/demo/.replaykit/（被 .gitignore 掉），
# 于是干净 clone 上这几个测试必红 —— 只有作者本机能过。
DEMO_EGRESS = ROOT / "tests" / "fixtures" / "capture-verify" / "egress.jsonl"

#: 本机回环不经过任何代理：环境里带 http_proxy 时也能稳定测
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def get_json(url: str) -> Any:
    with OPENER.open(url, timeout=10) as response:
        return json.load(response)


class ViewServerCase(unittest.TestCase):
    """每个用例起一个真实服务（后台线程），用 stop_event 收摊。"""

    def start(self, **kwargs: Any) -> str:
        url, stop = view.serve(**kwargs)
        self.addCleanup(stop.set)
        return url


# --------------------------------------------------------------------------- #
# 前端资源
# --------------------------------------------------------------------------- #
class HtmlTest(ViewServerCase):
    def test_index_html_is_self_contained(self) -> None:
        """单文件前端：不许有任何外部资源引用（CDN / 外部字体 / 外链脚本）。"""
        html = view.index_html()
        self.assertTrue(html.startswith("<!doctype html>"))
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertNotIn("cdn.", html)
        self.assertNotIn("fonts.googleapis", html)
        self.assertNotIn("<script src=", html)
        self.assertNotIn("<link ", html)

    def test_index_html_has_required_ui_bits(self) -> None:
        html = view.index_html()
        for token in (
            "离线查看器 · 零第三方依赖",
            "请求",
            "响应",
            "原始 JSON",
            "replaykit view --cassette",
            "<details",
            "pre-wrap",
            "b-llm",
            "b-tool",
            "b-file",
            "b-http",
            "首个分歧",
        ):
            self.assertIn(token, html, f"前端缺少关键标记: {token}")

    def test_root_serves_html_with_utf8(self) -> None:
        url = self.start(cassette=str(DEMO_CASSETTE))
        with OPENER.open(url, timeout=10) as response:
            self.assertEqual(response.status, 200)
            self.assertIn("text/html; charset=utf-8", response.headers["Content-Type"])
            body = response.read().decode("utf-8")
        self.assertIn("<!doctype html>", body)


# --------------------------------------------------------------------------- #
# cassette 模式
# --------------------------------------------------------------------------- #
class CassetteModeTest(ViewServerCase):
    def test_summary_shape(self) -> None:
        url = self.start(cassette=str(DEMO_CASSETTE))
        summary = get_json(url + "api/summary")
        self.assertEqual(summary["mode"], "cassette")
        for key in ("mode", "source", "goal", "id", "digest", "metrics", "counts",
                    "first_divergence"):
            self.assertIn(key, summary)
        self.assertTrue(summary["id"].startswith("cass_"))
        self.assertTrue(summary["digest"].startswith("sha256:"))
        self.assertEqual(summary["counts"], {"llm": 5, "tool": 0, "http": 0, "file": 0})
        self.assertGreater(summary["metrics"]["kb"], 0)
        self.assertEqual(summary["metrics"]["interactions"], 5)
        self.assertIsNone(summary["first_divergence"])
        self.assertIn("upload", summary["goal"])

    def test_events_are_five_and_expanded(self) -> None:
        url = self.start(cassette=str(DEMO_CASSETTE))
        events = get_json(url + "api/events")
        self.assertEqual(len(events), 5)
        for position, entry in enumerate(events, 1):
            self.assertEqual(entry["index"], position)
            self.assertEqual(entry["kind"], "llm.call")
            self.assertIn("label", entry)
            self.assertIn("raw", entry)
            self.assertIsInstance(entry["label"], str)
            self.assertTrue(entry["label"])
            self.assertIn("semantic", entry)
        # 压缩引用（$prefix_of）必须在服务端展开，前端永远看不到引用形式
        blob = json.dumps(events, ensure_ascii=False)
        self.assertNotIn("$prefix_of", blob)
        # demo 里第 2 条是新事件，messages 的前缀被折叠过；还原后应当是完整列表
        messages = events[1]["raw"]["request"]["messages"]
        self.assertIsInstance(messages, list)
        self.assertEqual(len(messages), 4)
        self.assertIsInstance(events[1]["raw"]["request"]["raw"]["messages"], list)
        # 标签要能一眼看出「谁调了什么」
        self.assertIn("openai:gpt-4o-mini", events[1]["label"])
        self.assertIn("tool_calls[write_file]", events[1]["label"])

    def test_raw_endpoint(self) -> None:
        url = self.start(cassette=str(DEMO_CASSETTE))
        event = get_json(url + "api/raw?index=1")
        self.assertEqual(event["event"], "llm.call")
        self.assertEqual(event["seq"], 1)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            get_json(url + "api/raw?index=999")
        self.assertEqual(caught.exception.code, 404)
        self.assertIn("999", json.loads(caught.exception.read().decode("utf-8"))["error"])

    def test_raw_endpoint_rejects_bad_query(self) -> None:
        url = self.start(cassette=str(DEMO_CASSETTE))
        for query in ("api/raw", "api/raw?index=abc", "api/raw?index=0"):
            with self.subTest(query=query):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    get_json(url + query)
                self.assertIn(caught.exception.code, (400, 404))

    def test_unknown_path_is_json_404(self) -> None:
        url = self.start(cassette=str(DEMO_CASSETTE))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            get_json(url + "api/nope")
        self.assertEqual(caught.exception.code, 404)
        self.assertEqual(caught.exception.headers["Content-Type"],
                         "application/json; charset=utf-8")
        payload = json.loads(caught.exception.read().decode("utf-8"))
        self.assertIn("未知路径", payload["error"])

    def test_diff_endpoint_is_neutral_without_diff_mode(self) -> None:
        url = self.start(cassette=str(DEMO_CASSETTE))
        payload = get_json(url + "api/diff")
        self.assertTrue(payload["identical"])
        self.assertFalse(payload["available"])

    def test_in_memory_cassette(self) -> None:
        """`serve()` 也可以直接吃一个 Cassette 对象（不落盘）。"""
        url = self.start(cassette=make_cassette("hi from memory"))
        summary = get_json(url + "api/summary")
        self.assertEqual(summary["mode"], "cassette")
        self.assertEqual(summary["counts"]["llm"], 1)
        events = get_json(url + "api/events")
        self.assertEqual(len(events), 1)
        self.assertIn("hi from memory", json.dumps(events[0]["raw"], ensure_ascii=False))


# --------------------------------------------------------------------------- #
# egress 模式
# --------------------------------------------------------------------------- #
class EgressModeTest(ViewServerCase):
    def test_egress_mode_counts(self) -> None:
        url = self.start(egress=str(DEMO_EGRESS))
        summary = get_json(url + "api/summary")
        self.assertEqual(summary["mode"], "egress")
        self.assertEqual(summary["counts"], {"llm": 5, "tool": 4, "http": 0, "file": 2})
        self.assertIn("upload", summary["goal"])
        events = get_json(url + "api/events")
        self.assertEqual(len(events), 11)  # session.start / session.end 不进时间线
        self.assertIn("file.write", {entry["kind"] for entry in events})
        self.assertIn("tool.call", {entry["kind"] for entry in events})

    def test_egress_empty_file_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty.jsonl"
            empty.write_text("", encoding="utf-8")
            with self.assertRaises(ValueError):
                view.build_state(egress=str(empty))


# --------------------------------------------------------------------------- #
# diff 模式
# --------------------------------------------------------------------------- #
class DiffModeTest(ViewServerCase):
    def _two_egress(self, directory: Path) -> tuple[Path, Path]:
        """用 demo egress 造一对：b 侧把 write_file 的 path 改掉。"""
        baseline = load_jsonl(DEMO_EGRESS)
        candidate = json.loads(json.dumps(baseline))
        for event in candidate:
            if event.get("event") == "tool.call" and event.get("name") == "write_file":
                event["arguments"] = dict(event.get("arguments") or {}, path="src/uploader.py")
                break
        path_a, path_b = directory / "a.egress.jsonl", directory / "b.egress.jsonl"
        write_jsonl(baseline, path_a)
        write_jsonl(candidate, path_b)
        return path_a, path_b

    def test_diff_mode_reports_first_divergence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path_a, path_b = self._two_egress(Path(tmp))
            expected = diff_events(load_jsonl(path_a), load_jsonl(path_b))
            self.assertFalse(expected.identical)

            url = self.start(a=str(path_a), b=str(path_b))
            payload = get_json(url + "api/diff")
            self.assertFalse(payload["identical"])
            self.assertEqual(payload["first_divergence"]["index"], expected.first.index)
            self.assertEqual(payload["first_divergence"]["kind"], expected.first.kind)
            self.assertEqual(payload["first_divergence"]["reason"], expected.first.reason)
            self.assertTrue(payload["first_divergence"]["deltas"])

            summary = get_json(url + "api/summary")
            self.assertEqual(summary["mode"], "diff")
            self.assertEqual(summary["first_divergence"]["index"], expected.first.index)
            self.assertEqual(summary["first_divergence"]["llm_step"], expected.first.llm_step)
            # goal 要在过滤成外部事件之前从 session.start 里捞到
            self.assertIn("upload", summary["goal"])

    def test_diff_mode_lists_both_sides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path_a, path_b = self._two_egress(Path(tmp))
            expected = diff_events(load_jsonl(path_a), load_jsonl(path_b))
            url = self.start(a=str(path_a), b=str(path_b))
            events = get_json(url + "api/events")
            self.assertEqual(len(events), expected.a_len + expected.b_len)
            self.assertEqual({entry["side"] for entry in events}, {"a", "b"})
            self.assertEqual([entry["index"] for entry in events],
                             list(range(1, len(events) + 1)))
            side_indices = [entry["side_index"] for entry in events]
            self.assertEqual(max(side_indices), expected.a_len)

    def test_identical_diff_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path_a, _ = self._two_egress(Path(tmp))
            url = self.start(a=str(path_a), b=str(path_a))
            payload = get_json(url + "api/diff")
            self.assertTrue(payload["identical"])
            self.assertIsNone(payload["first_divergence"])
            summary = get_json(url + "api/summary")
            self.assertIsNone(summary["first_divergence"])


# --------------------------------------------------------------------------- #
# 生命周期 / 用法错误
# --------------------------------------------------------------------------- #
class LifecycleTest(unittest.TestCase):
    def test_no_input_raises_value_error(self) -> None:
        with self.assertRaises(ValueError) as caught:
            view.build_state()
        self.assertIn("--cassette", str(caught.exception))
        with self.assertRaises(ValueError):
            view.serve()

    def test_half_diff_input_raises(self) -> None:
        with self.assertRaises(ValueError):
            view.build_state(a=str(DEMO_EGRESS))

    def test_stop_event_shuts_server_down(self) -> None:
        url, stop = view.serve(cassette=str(DEMO_CASSETTE))
        self.assertEqual(get_json(url + "api/summary")["mode"], "cassette")
        port = urlparse(url).port
        stop.set()
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    pass
            except OSError:
                return
            time.sleep(0.05)
        self.fail("stop_event 设置后端口仍在监听")

    def test_cmd_view_stops_via_stop_event(self) -> None:
        """cmd_view 的阻塞循环必须能被 stop_event 打断（否则测试会挂死）。"""
        args = SimpleNamespace(cassette=str(DEMO_CASSETTE), egress="", a="", b="",
                               host="127.0.0.1", port=0, open=False)
        holder: dict[str, Any] = {}
        real_serve = view.serve

        def fake_serve(**kwargs: Any):
            url, stop = real_serve(**kwargs)
            holder["url"], holder["stop"] = url, stop
            return url, stop

        result: dict[str, Any] = {}
        output = io.StringIO()
        with mock.patch.object(view, "serve", fake_serve), redirect_stdout(output):
            thread = threading.Thread(
                target=lambda: result.setdefault("rc", view.cmd_view(args)), daemon=True
            )
            thread.start()
            deadline = time.time() + 10
            while "url" not in holder and time.time() < deadline:
                time.sleep(0.02)
            self.assertIn("url", holder, "cmd_view 没有把服务起起来")
            self.assertEqual(get_json(holder["url"] + "api/summary")["mode"], "cassette")
            holder["stop"].set()
            thread.join(10)
            self.assertFalse(thread.is_alive(), "cmd_view 没有在 stop_event 后退出")
        self.assertEqual(result.get("rc"), 0)
        self.assertIn("127.0.0.1", output.getvalue())

    def test_cmd_view_usage_errors_return_2(self) -> None:
        empty = SimpleNamespace(cassette="", egress="", a="", b="",
                                host="127.0.0.1", port=0, open=False)
        bad_port = SimpleNamespace(cassette=str(DEMO_CASSETTE), egress="", a="", b="",
                                   host="127.0.0.1", port=70000, open=False)
        usage_output, port_output = io.StringIO(), io.StringIO()
        with redirect_stdout(usage_output):
            self.assertEqual(view.cmd_view(empty), 2)
        with redirect_stdout(port_output):
            self.assertEqual(view.cmd_view(bad_port), 2)
        self.assertIn("--cassette", usage_output.getvalue())
        self.assertIn("无法在", port_output.getvalue())


if __name__ == "__main__":
    unittest.main()
