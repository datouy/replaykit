"""bisect —— 把 cassette 当成 `git bisect run` 的判定器。

这是平台型产品（Langfuse / Braintrust / LangWatch）靠统计阈值永远给不出的能力：
「**哪一个 commit 让第 3 步开始乱改文件**」，一个 SHA，不是一堆分数。

做法：
  1. 把仓库 `git clone --shared` 到临时目录（不碰你正在干活的 worktree）；
  2. 在克隆里 `git bisect start <head> <base>`；
  3. `git bisect run <python> judge.py` —— judge 会：
       用 cassette 离线回放 agent 命令 → 判定 exit/unmatched/断言/基线分歧
       → exit 0 = good，exit 1 = bad；
  4. 解析 `first bad commit`，把每一步的判定也带回来（--json 可看）。

安全边界：默认隔离克隆 + `git bisect reset` 兜底；`--in-place` 才会在你的仓库里跑，
且要求工作区干净。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

SHA_RE = re.compile(r"\b([0-9a-f]{7,40})\b")
# 不同 git 版本/分支的两种说法都要认：
#   * `<sha> is the first bad commit`              —— `git bisect run` 的总结
#   * `# first bad commit: [<sha>] <subject>`      —— 交互式 bisect 的输出（新版会把 bad 加引号）
FIRST_BAD_RE = re.compile(
    r"(?:#\s*first\s+'?bad'?\s+commit:\s*\[(?P<quoted>[0-9a-f]{7,40})\]"
    r"|(?P<plain>[0-9a-f]{7,40})\s+is the first bad commit)"
)
STEP_RE = re.compile(r"Bisecting:\s+(\d+)\s+revisions? left")


def parse_first_bad(log: str) -> "str | None":
    """从 bisect 输出里抠出 first bad commit（兼容两种 git 输出格式）。"""
    match = FIRST_BAD_RE.search(log or "")
    if not match:
        return None
    return match.group("quoted") or match.group("plain")

JUDGE_SOURCE = r'''"""replaykit bisect 判定器（自动生成）。exit 0=good / 1=bad / 125=skip。"""
import json
import os
import subprocess
import sys

# 判定器会打中文；Windows 的 CI 控制台是 cp1252，直接 print 会 UnicodeEncodeError
# 把判定器打成"未知退出码"，bisect 就报 "cannot continue"。
# 本地是中文控制台（GBK/936）时看不出来，只有英文机器上才炸。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

sys.path.insert(0, os.environ["REPLAYKIT_SRC"])

from pathlib import Path
from replaykit.cassette import load_cassette
from replaykit.gate import evaluate, load_assertions
from replaykit.runner import run_agent


def _clean(repo):
    """agent 会改工作区；下一次 checkout 之前必须还原，否则 git bisect 会拒绝切换。"""
    for args in (["git", "checkout", "--", "."], ["git", "clean", "-fdq"]):
        try:
            subprocess.run(args, cwd=repo, capture_output=True, timeout=120)
        except Exception:
            pass


def main() -> int:
    cfg = json.loads(os.environ["REPLAYKIT_BISECT_CFG"])
    cassette = load_cassette(cfg["cassette"])
    argv = cfg["command"]
    assertions = load_assertions(cfg.get("assertions") or None)
    cwd = cfg.get("cwd") or os.getcwd()
    run_dir = Path(cfg["run_root"]) / ("step-%d" % os.getpid())
    try:
        result = run_agent(
            cassette,
            argv,
            cwd=cwd,
            strict=bool(cfg.get("strict", True)),
            timeout=float(cfg.get("timeout", 900)),
            run_dir=run_dir,
        )
        gate = evaluate(result, cassette, assertions)
        ok = gate.passed and not result.unmatched
        print("[judge] exit=%s served=%s unmatched=%s -> %s"
              % (result.exit_code, result.served, len(result.unmatched),
                 "GOOD" if ok else "BAD"))
        for check in gate.failed:
            print("[judge]   %-20s %s" % (check.code, check.message))
        return 0 if ok else 1
    except Exception as exc:  # noqa: BLE001
        print("[judge] 无法运行: %r" % (exc,), file=sys.stderr)
        return 125
    finally:
        if cfg.get("clean", True):
            _clean(cwd)


if __name__ == "__main__":
    raise SystemExit(main())
'''


@dataclass
class BisectResult:
    base: str
    head: str
    first_bad: str = ""
    subject: str = ""
    steps: int = 0
    candidates: int = 0
    log: str = ""
    command: Sequence[str] = ()
    isolated: bool = True
    run_dir: str = ""

    @property
    def found(self) -> bool:
        return bool(self.first_bad)

    def to_dict(self) -> dict[str, Any]:
        return {
            "base": self.base,
            "head": self.head,
            "first_bad": self.first_bad,
            "subject": self.subject,
            "steps": self.steps,
            "candidates": self.candidates,
            "isolated": self.isolated,
            "command": list(self.command),
            "found": self.found,
        }

    def render_text(self) -> str:
        if not self.found:
            return (
                "[bisect] 未定位到 bad commit\n"
                "        可能：区间内每个 commit 都 good（回归不在这个范围），"
                "或某些 commit 无法运行（judge 返回 125）\n"
                + _tail(self.log)
            )
        return (
            f"[bisect] first bad commit: {self.first_bad}\n"
            f"[bisect] subject: {self.subject}\n"
            f"[bisect] 二分 {self.steps} 步（区间内 {self.candidates} 个 commit）\n"
            f"[bisect] 判定器: cassette 离线回放 {self.command}\n"
            f"[bisect] 下一步: git show {self.first_bad}"
        )


def _tail(text: str, lines: int = 12) -> str:
    rows = [r for r in text.strip().splitlines() if r.strip()]
    return "\n".join("        " + r for r in rows[-lines:])


def _git(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def is_clean(repo: Path) -> bool:
    out = _git(["status", "--porcelain"], repo)
    return out.returncode == 0 and not out.stdout.strip()


def rev_count(repo: Path, base: str, head: str) -> int:
    out = _git(["rev-list", "--count", f"{base}..{head}"], repo)
    try:
        return int(out.stdout.strip())
    except ValueError:
        return 0


def write_judge(path: Path, config: dict[str, Any], src_dir: Path) -> Path:
    path.write_text(JUDGE_SOURCE, encoding="utf-8", newline="\n")
    return path


def run_bisect(
    cassette_path: str | Path,
    command: Sequence[str],
    *,
    base: str,
    head: str = "HEAD",
    repo: str | Path = ".",
    assertions: str | Path | None = None,
    strict: bool = True,
    timeout: float = 900.0,
    isolated: bool = True,
    keep_clone: bool = False,
    run_root: str | Path | None = None,
) -> BisectResult:
    """二分出引入回归的 commit。返回结构与终端/JSON 两种呈现。"""
    if not command:
        raise ValueError("bisect 需要一个 agent 命令，例如 -- python agent.py")
    repo_path = Path(repo).resolve()
    cassette_path = Path(cassette_path).resolve()
    if not cassette_path.exists():
        raise FileNotFoundError(f"cassette 不存在: {cassette_path}")

    src_dir = Path(__file__).resolve().parents[1]  # .../src
    work_root = Path(run_root) if run_root else Path(tempfile.mkdtemp(prefix="replaykit-bisect-"))
    work_root.mkdir(parents=True, exist_ok=True)

    target = repo_path
    if isolated:
        clone = work_root / "repo"
        if clone.exists():
            shutil.rmtree(clone, ignore_errors=True)
        out = _git(["clone", "--shared", "--no-hardlinks", str(repo_path), str(clone)],
                   work_root)
        if out.returncode != 0:
            raise RuntimeError(f"git clone 失败:\n{out.stderr.strip()}")
        target = clone
        # 被 clone 出来的仓库工作区必然是干净的
    elif not is_clean(repo_path):
        raise RuntimeError(
            "工作区有未提交改动，bisect 会覆盖它们；先 commit/stash，或用默认的隔离克隆模式"
        )

    candidates = rev_count(target, base, head)
    judge = write_judge(work_root / "judge.py", {}, src_dir)
    cfg = {
        "cassette": str(cassette_path),
        "command": list(command),
        "assertions": str(Path(assertions).resolve()) if assertions else "",
        "strict": strict,
        "timeout": timeout,
        "cwd": str(target),
        "run_root": str(work_root / "runs"),
    }

    env = dict(os.environ)
    env["REPLAYKIT_SRC"] = str(src_dir)
    env["REPLAYKIT_BISECT_CFG"] = json.dumps(cfg)
    env["PYTHONPATH"] = str(src_dir) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    env["PYTHONHASHSEED"] = "0"
    # 判定器在 cp1252 控制台（英文 Windows / GitHub Actions）里也要能打中文
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    result = BisectResult(
        base=base, head=head, command=list(command), isolated=isolated, candidates=candidates
    )
    original_head = _git(["rev-parse", "--abbrev-ref", "HEAD"], target).stdout.strip()

    try:
        start = _git(["bisect", "start", head, base], target)
        if start.returncode != 0:
            raise RuntimeError(
                f"git bisect start 失败（base={base} head={head}）:\n{start.stderr.strip()}"
            )
        proc = subprocess.run(
            ["git", "bisect", "run", sys.executable, str(judge)],
            cwd=str(target),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        log = (proc.stdout or "") + (proc.stderr or "")
        result.log = log
        steps = STEP_RE.findall(log)
        judged = log.count("[judge] exit=")
        result.steps = judged or len(steps)
        sha = parse_first_bad(log)
        if not sha:
            # 有的 git 版本只在 bisect log 里写
            blog = _git(["bisect", "log"], target).stdout
            result.log += "\n" + blog
            sha = parse_first_bad(blog)
        if sha:
            result.first_bad = sha
            subject = _git(["log", "-1", "--format=%h %s", sha], target)
            result.subject = subject.stdout.strip()
        result.run_dir = str(work_root)
        return result
    finally:
        _git(["bisect", "reset"], target)
        if original_head and not original_head.startswith("("):
            _git(["checkout", original_head], target)
        if not keep_clone:
            if isolated:
                shutil.rmtree(work_root / "repo", ignore_errors=True)
            shutil.rmtree(work_root / "runs", ignore_errors=True)


def list_candidates(repo: str | Path, base: str, head: str) -> list[str]:
    out = _git(["rev-list", "--reverse", f"{base}..{head}"], Path(repo))
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]
