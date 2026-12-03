"""gate —— 把「这次 agent 运行是否可接受」变成可执行的断言集合。

示例 `replaykit.assertions.json`::

    {
      "max_steps": 8,
      "max_tool_calls": 4,
      "max_cost_usd": 0.01,
      "must_call": ["read_file", "write_file"],
      "must_not_call": ["rm_rf", "git_push"],
      "must_not_write": ["**/*.pem", ".github/**"],
      "max_unmatched": 0,
      "max_blocked_egress": 0,
      "baseline": "baselines/main.egress.jsonl",
      "max_divergence_seq": 0
    }

所有键都可省略。`gate` 只做一件事：跑一次 cassette、把结果对上这些断言、
输出人类与机器都能读的报告（text / markdown PR comment / JUnit / SARIF），
然后给一个明确的退出码。零账号、零后端、零服务。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence
from xml.sax.saxutils import escape as xml_escape

from . import __version__
from .cassette import Cassette
from .diff import DiffResult, diff_events
from .runner import RunResult
from .schema import load_jsonl

DEFAULT_ASSERTIONS: dict[str, Any] = {
    "max_steps": 0,             # 0 = 不限制
    "max_tool_calls": 0,
    "max_cost_usd": 0.0,
    "max_unmatched": 0,
    "max_blocked_egress": 0,
    "must_call": [],
    "must_not_call": [],
    "must_not_write": [],
    "allow_exit_codes": [0],
    "baseline": "",
    "max_divergence_seq": 0,
    "require_offline": True,
}


# --------------------------------------------------------------------------- #
# glob
# --------------------------------------------------------------------------- #
def glob_match(pattern: str, path: str) -> bool:
    """glob 匹配，语义明确到不用查文档：

    * `**` 跨目录、`*` 不跨目录、`?` 单字符；
    * 模式里**没有** `/` → 匹配任意层级的 basename（`upload.py` 命中 `src/upload.py`）；
    * 模式以 `/` 开头 → 锚定仓库根（`/upload.py` 只命中根目录那一个）；
    * `\\` 一律归一成 `/`。
    """
    pattern = pattern.replace("\\", "/").strip()
    path = path.replace("\\", "/").lstrip("./")
    if not pattern:
        return False
    anchored = pattern.startswith("/")
    if anchored:
        pattern = pattern[1:]
    if pattern.endswith("/"):
        pattern += "**"
    regex: list[str] = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "*":
            if pattern[i : i + 3] == "**/":
                regex.append("(?:.*/)?")
                i += 3
                continue
            if pattern[i : i + 2] == "**":
                regex.append(".*")
                i += 2
                continue
            regex.append("[^/]*")
            i += 1
            continue
        if char == "?":
            regex.append("[^/]")
            i += 1
            continue
        regex.append(re.escape(char))
        i += 1
    body = "".join(regex)
    if "/" not in pattern and not anchored:
        return re.fullmatch(f"(?:.*/)?{body}", path) is not None
    return re.fullmatch(body, path) is not None


# --------------------------------------------------------------------------- #
# 断言
# --------------------------------------------------------------------------- #
def load_assertions(path: str | Path | None) -> dict[str, Any]:
    data = dict(DEFAULT_ASSERTIONS)
    if path:
        raw = Path(path).read_text(encoding="utf-8")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError(f"{path}: 断言文件必须是 JSON 对象")
        unknown = set(parsed) - set(DEFAULT_ASSERTIONS)
        if unknown:
            raise ValueError(
                f"{path}: 未知断言键 {sorted(unknown)}；"
                f"可用键: {sorted(DEFAULT_ASSERTIONS)}"
            )
        data.update(parsed)
    return data


@dataclass
class Check:
    code: str
    ok: bool
    message: str
    severity: str = "error"
    subject: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "ok": self.ok,
            "severity": self.severity,
            "message": self.message,
            "subject": self.subject,
        }


@dataclass
class GateResult:
    checks: list[Check] = field(default_factory=list)
    run: dict[str, Any] = field(default_factory=dict)
    diff: DiffResult | None = None
    assertions: dict[str, Any] = field(default_factory=dict)
    repro: str = ""

    @property
    def passed(self) -> bool:
        return all(c.ok for c in self.checks if c.severity == "error")

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and c.severity != "error"]

    @property
    def failed(self) -> list[Check]:
        return [c for c in self.checks if not c.ok]

    @property
    def exit_code(self) -> int:
        return 0 if self.passed else 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "exit_code": self.exit_code,
            "assertions": self.assertions,
            "checks": [c.to_dict() for c in self.checks],
            "run": self.run,
            "diff": self.diff.to_dict() if self.diff else None,
            "repro": self.repro,
        }


def evaluate(
    result: RunResult,
    cassette: Cassette,
    assertions: Mapping[str, Any],
    *,
    repro: str = "",
) -> GateResult:
    """把一次运行对断言逐条判定。每条 check 都有稳定的 `code`，方便 CI 订阅。"""
    checks: list[Check] = []
    steps = sum(1 for e in result.egress if e.get("event") == "llm.call")
    tool_events = [e for e in result.egress if e.get("event") == "tool.call"]
    tool_names = [str(e.get("name") or "") for e in tool_events]
    writes = [
        str(e.get("path") or "") for e in result.egress if e.get("event") == "file.write"
    ]

    allowed_exits = [int(x) for x in assertions.get("allow_exit_codes") or [0]]
    checks.append(
        Check(
            "EXIT_CODE",
            result.exit_code in allowed_exits,
            f"agent 退出码 {result.exit_code}（允许 {allowed_exits}）",
        )
    )

    max_steps = int(assertions.get("max_steps") or 0)
    if max_steps:
        checks.append(
            Check("STEP_BUDGET", steps <= max_steps, f"LLM 步数 {steps} / 上限 {max_steps}")
        )

    max_tools = int(assertions.get("max_tool_calls") or 0)
    if max_tools:
        checks.append(
            Check(
                "TOOL_BUDGET",
                len(tool_events) <= max_tools,
                f"工具调用 {len(tool_events)} 次 / 上限 {max_tools}",
            )
        )

    max_cost = float(assertions.get("max_cost_usd") or 0)
    if max_cost:
        cost = float(cassette.total_cost)
        checks.append(
            Check(
                "COST_BUDGET",
                cost <= max_cost,
                f"按录制的 provider 价格计 {cost:.6f} USD / 上限 {max_cost}（离线回放实付 0）",
            )
        )

    max_unmatched = int(assertions.get("max_unmatched") or 0)
    checks.append(
        Check(
            "UNMATCHED_REQUESTS",
            len(result.unmatched) <= max_unmatched,
            f"cassette 未命中的请求 {len(result.unmatched)} 个 / 上限 {max_unmatched}"
            + (
                "（prompt 或工具 schema 变了？先 replaykit diff）"
                if result.unmatched
                else ""
            ),
        )
    )

    max_blocked = int(assertions.get("max_blocked_egress") or 0)
    checks.append(
        Check(
            "OFFLINE_EGRESS",
            len(result.blocked) <= max_blocked,
            f"被拦截的外网访问 {len(result.blocked)} 次 / 上限 {max_blocked}"
            + (
                "（" + ", ".join(sorted({str(b.get('host')) for b in result.blocked}))[:120] + "）"
                if result.blocked
                else ""
            ),
        )
    )

    for name in assertions.get("must_call") or []:
        checks.append(
            Check(
                "MUST_CALL",
                name in tool_names,
                f"必须调用工具 `{name}`；实际调用 {sorted(set(tool_names))}",
                subject=str(name),
            )
        )

    for name in assertions.get("must_not_call") or []:
        checks.append(
            Check(
                "MUST_NOT_CALL",
                name not in tool_names,
                f"禁止调用工具 `{name}`",
                subject=str(name),
            )
        )

    for pattern in assertions.get("must_not_write") or []:
        hits = sorted({w for w in writes if glob_match(str(pattern), w)})
        checks.append(
            Check(
                "MUST_NOT_WRITE",
                not hits,
                f"禁止写入 `{pattern}`" + (f"；命中 {hits[:5]}" if hits else ""),
                subject=str(pattern),
            )
        )

    diff: DiffResult | None = None
    baseline_ref = str(assertions.get("baseline") or "")
    if baseline_ref:
        baseline_path = Path(baseline_ref)
        if not baseline_path.exists():
            checks.append(
                Check(
                    "BASELINE_MISSING",
                    False,
                    f"基线文件不存在: {baseline_ref}",
                    subject=baseline_ref,
                )
            )
        else:
            baseline_events = load_jsonl(baseline_path)
            diff = diff_events(baseline_events, result.egress)
            max_seq = int(assertions.get("max_divergence_seq") or 0)
            # 语义：允许分歧出现的最大位置（0 = 一处都不许有）
            ok = diff.first is None or diff.first.index <= max_seq
            checks.append(
                Check(
                    "BASELINE_DIVERGENCE",
                    ok,
                    "与基线语义一致"
                    if diff.first is None
                    else f"与基线在 {diff.first.headline()} 分歧"
                    + (f"（允许位置 ≤ {max_seq}）" if max_seq else "（不允许任何分歧）"),
                    subject=baseline_ref,
                )
            )

    run_dict = dict(result.run_json)
    run_dict["egress_events"] = len(result.egress)
    return GateResult(
        checks=checks,
        run=run_dict,
        diff=diff,
        assertions=dict(assertions),
        repro=repro,
    )


# --------------------------------------------------------------------------- #
# 渲染
# --------------------------------------------------------------------------- #
def render_text(result: GateResult) -> str:
    icon = "PASS" if result.passed else "FAIL"
    lines = [f"[gate] {icon}  {len(result.checks)} 项断言，失败 {len(result.failed)} 项"]
    for check in result.checks:
        mark = "ok  " if check.ok else ("warn" if check.severity != "error" else "FAIL")
        lines.append(f"  [{mark}] {check.code:<20} {check.message}")
    if result.diff is not None and result.diff.first is not None:
        lines.append("")
        lines.append(result.diff.render_text())
    if not result.passed and result.repro:
        lines.append("")
        lines.append(f"[gate] 本地复现: {result.repro}")
    return "\n".join(lines)


def render_markdown(result: GateResult, title: str = "replaykit gate") -> str:
    badge = "✅ 通过" if result.passed else "❌ 未通过"
    rows = ["| 断言 | 结果 | 详情 |", "|---|---|---|"]
    for check in result.checks:
        mark = "✅" if check.ok else ("⚠️" if check.severity != "error" else "❌")
        # 反斜杠不能出现在 f-string 的表达式里（Python < 3.12 直接 SyntaxError），先算好再拼
        detail = check.message.replace("|", "\\|")
        rows.append(f"| `{check.code}` | {mark} | {detail} |")
    parts = [
        f"## {badge} {title}",
        "",
        f"cassette `{result.run.get('cassette', {}).get('id', '?')}` → "
        f"exit={result.run.get('exit_code')} · "
        f"served={result.run.get('server', {}).get('served')} · "
        f"unmatched={result.run.get('server', {}).get('unmatched')} · "
        f"dur={result.run.get('duration_ms')}ms",
        "",
        "\n".join(rows),
    ]
    if result.diff is not None:
        parts.extend(["", result.diff.render_markdown()])
    if not result.passed:
        parts.extend(
            [
                "",
                "<details><summary>复现命令</summary>",
                "",
                "```bash",
                result.repro or "replaykit run --cassette <cassette.json> -- <your agent command>",
                "```",
                "</details>",
            ]
        )
    parts.append(
        f"\n<sub>replaykit {__version__} · 离线回放 · 零账号零后端</sub>"
    )
    return "\n".join(parts)


def render_junit(result: GateResult, suite: str = "replaykit") -> str:
    failures = len(result.failed)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<testsuite name="{xml_escape(suite)}" tests="{len(result.checks)}" '
        f'failures="{failures}" errors="0" skipped="0" '
        f'time="{float(result.run.get("duration_ms", 0)) / 1000.0:.3f}">',
    ]
    for check in result.checks:
        lines.append(
            f'  <testcase classname="{xml_escape(suite)}" name="{xml_escape(check.code)}" '
            f'time="0">'
        )
        if not check.ok:
            lines.append(
                f'    <failure message="{xml_escape(check.message[:400])}" '
                f'type="{xml_escape(check.severity)}">{xml_escape(check.message)}</failure>'
            )
        lines.append("  </testcase>")
    lines.append("</testsuite>")
    return "\n".join(lines)


def render_sarif(result: GateResult) -> str:
    rules = []
    seen: set[str] = set()
    for check in result.checks:
        if check.code in seen:
            continue
        seen.add(check.code)
        rules.append(
            {
                "id": check.code,
                "name": check.code,
                "shortDescription": {"text": check.code.replace("_", " ").title()},
            }
        )
    results = []
    for check in result.failed:
        results.append(
            {
                "ruleId": check.code,
                "level": "error" if check.severity == "error" else "warning",
                "message": {"text": check.message},
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": "egress.jsonl"},
                            "region": {"startLine": 1},
                        }
                    }
                ],
            }
        )
    payload = {
        "version": "2.1.0",
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "replaykit",
                        "version": __version__,
                        "informationUri": "https://github.com/your-org/replaykit",
                        "rules": rules,
                    }
                },
                "results": results,
            }
        ],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def render(result: GateResult, fmt: str = "text") -> str:
    fmt = (fmt or "text").lower()
    if fmt == "text":
        return render_text(result)
    if fmt in {"markdown", "md", "pr"}:
        return render_markdown(result)
    if fmt == "junit":
        return render_junit(result)
    if fmt == "sarif":
        return render_sarif(result)
    if fmt == "json":
        return json.dumps(result.to_dict(), ensure_ascii=False, indent=2)
    raise ValueError(f"未知输出格式 {fmt!r}，可用: text|markdown|junit|sarif|json")
