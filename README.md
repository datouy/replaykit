# replaykit

> **VCR for coding agents.** 录一次真实的 agent 运行 → 离线、免费、逐字节可重复地重放 → 语义 diff 指向「第几步坏了」→ `git bisect` 到那个 commit。

> 分发包名是 **`agent-replaykit`**（PyPI 上的 `replaykit` 已被他人占用）；
> `import replaykit` 与命令 `replaykit` 不变。

<p align="center">
  <img alt="python" src="https://img.shields.io/badge/python-3.10%2B-3776AB?style=flat-square">
  <img alt="deps" src="https://img.shields.io/badge/dependencies-0-4c1?style=flat-square">
  <a href="https://github.com/datouy/replaykit/actions/workflows/ci.yml"><img alt="ci" src="https://github.com/datouy/replaykit/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="license" src="https://img.shields.io/badge/license-MIT-blue?style=flat-square">
</p>

```bash
# 1) 录：起一个代理，把你的 agent 指向它跑一次（任何语言都行）
replaykit capture --out cassettes/prod-fail.json -- python agent.py

# 2) 放：断网、$0、可重复
replaykit run --cassette cassettes/prod-fail.json -- python agent.py

# 3) 定位：第几步、哪个字段开始不一样
replaykit diff --a baselines/main.egress.jsonl --b out/egress.jsonl

# 4) 二分：哪个 commit 弄坏的
replaykit bisect --cassette cassettes/prod-fail.json --base v1.2 --head HEAD -- python agent.py
```

不是又一个 observability dashboard，不是又一个 eval 打分框架 —— 是**非确定性程序的调试器**。

---

## 30 秒看懂（本仓库 `examples/demo/make_demo.py`，全离线）

模型的 5 次决策在两次运行里完全相同（cassette 只回答录过的请求），变的是 harness：

```console
$ replaykit run --cassette demo.cassette.json -- python agent.py
[run] offline server 127.0.0.1 (strict=True) · 无外网 · $0
[run] exit=0 served=5 matched=5 unmatched=0 blocked_egress=0 dur=358ms

$ replaykit diff --a good.egress.jsonl --b bad.egress.jsonl
[diff] first divergence at seq=4 kind=file.write name=src\upload.py reason=replaced
[diff] changed semantic fields:
  - $.name: src\upload.py  ->  upload.py

$ replaykit bisect --cassette demo.cassette.json --base v1.2 --head HEAD -- python agent.py
[bisect] first bad commit: 4d94f25b05346e90ce36f208d552424035ea808f
[bisect] subject: 4d94f25 refactor: 简化 write_file 的路径解析（性能优化）
[bisect] 二分 2 步（区间内 4 个 commit）
```

`write_file` 把 `src/upload.py` 写到了仓库根的 `upload.py`。工具返回值里不带路径，所以**模型自己永远发现不了**——只有事件流能抓到。

---

## 为什么不是又一个 eval 平台

| 能力 | Langfuse / LangSmith / Phoenix / Braintrust | replaykit |
|---|---|---|
| 采集 trace | ✅ 强项 | 只做 importer + 录制代理 |
| trace → dataset → 打分 | ✅ 强项 | 不做 |
| 确定性重放 | ❌ 官方明文承认不保证 | ✅ 断网、冻结 clock/RNG/UUID |
| 事件级语义 diff | △ 只比分数/输出并排 | ✅ 事件对齐 + JSON-path 级 delta |
| 跨 commit 定位 | ❌ | ✅ `git bisect` 集成 |
| 本地零依赖 | ❌ 需服务端/账号 | ✅ 单包、零第三方依赖 |

证据（平台自己写的）：

- Langfuse [Compare Experiments](https://langfuse.com/docs/evaluation/experiments/compare-experiments)：*"A dataset version fixes the test data; it does not make model outputs deterministic."*
- Braintrust [Best Practices](https://docs.braintrust.dev/evaluate/best-practices.md)：*"LLM outputs are nondeterministic. A single experiment run can make a bad change look good."* —— 对策是加大 dataset（统计路线），不是固定响应重放。
- Phoenix [#3435](https://github.com/Arize-ai/phoenix/issues/3435)：所谓 replay 是「重新调用模型再记录新响应」。

---

## 安装

```bash
pip install agent-replaykit                                # 装完命令仍叫 replaykit
# 或者从源码：
git clone https://github.com/datouy/replaykit && cd replaykit && python run.py doctor

python -m unittest discover -s tests -t .                  # 116 个测试，约 42s
python examples/demo/make_demo.py                          # 全流程演示，不需要任何 API key
```

零第三方依赖，Python ≥ 3.10。

---

## 三个录制入口（按你手上的东西选）

| 你手上有什么 | 用哪个 | 说明 |
|---|---|---|
| 能跑的命令 + 真实 API key | **`capture`** | 起代理，跑一次，字节流原样转发给 provider 并录制。**零代码改动、语言无关** |
| Langfuse / LangSmith / Phoenix / OTel 的导出文件 | `record` | `--importer` 自动探测 |
| 只有一份 JSONL trace | `record --importer native` | 事件格式见 [docs/cassette-format.md](docs/cassette-format.md) |

### capture：一句话录一次真实运行

```bash
replaykit capture --out cassettes/prod-fail.json --goal "修 upload 的 flaky 测试" \
                  --verify -- python agent.py
```

- 代理监听 127.0.0.1，把 `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` / `LITELLM_API_BASE` 注入子进程；
- 请求**原样**转发给 `--upstream`（默认 `https://api.openai.com`），响应边转发边解析；
- SSE 会按 chunk 录下来，同时拼回等价的非流式 body —— 两种客户端都能回放；
- `--verify`：录完立刻离线回放一次，`matched` 必须等于 `interactions`，否则说明有请求没走代理；
- 不带命令时进入服务模式，Ctrl+C 结束并落盘（适合手工调试）。

它只认 HTTP，所以 **Node / Go / Rust / Java / curl 都能录**。

---

## 命令

| 命令 | 一句话 | 退出码 |
|---|---|---|
| `capture` | 起录制代理，跑一次真实命令并录成 cassette（语言无关） | 0 / 1 |
| `record` | 从已有 trace 导入（OTel / Langfuse / LangSmith / OpenInference / native） | 0 |
| `validate` | 校验完整性（单条 interaction + 总 digest），手改一个字节就报错 | 0 / 1 |
| `run` | 离线回放，产出 `egress.jsonl` / `run.json` / 日志 | 0 / 1 |
| `diff` | 事件级语义 diff，输出首个分歧 | 0 一致 / 1 有分歧 |
| `gate` | 断言 + 预算 + 基线；`--cassette` 可重复，或 `--suite DIR` | 0 / 1 |
| `bisect` | 二分出首个坏 commit（默认在临时 clone 里跑） | 0 找到 / 1 未找到 |
| `fork` | 反事实单变量实验（换模型 / 改 system prompt / 改某一步响应） | 0 |
| `compact` | 折叠重复的 messages 前缀，缩小已有 cassette | 0 |
| `view` | 本地可视化查看器：事件时间线 / 请求-响应 / 首个分歧高亮 / 字段级 diff 表 | 0 / 2 |
| `init` / `doctor` | 写断言模板 + Action / 环境自检 | 0 / 1 |

### gate：单条与套件

```bash
# 单条：详细报告
replaykit gate --cassette cassettes/prod-fail.json --assertions re.json -- python -m your_agent

# 套件：一次跑完整个目录，一次出报告，一个退出码
replaykit gate --suite cassettes/ --assertions re.json --format markdown --out gate.md -- python -m your_agent
```

真实输出（3 条 cassette，其中一条被 `fork --drop-step` 人为弄坏了）：

```console
$ replaykit gate --suite cassettes/ -- python agent.py
[suite] 3 cassettes · 2 passed · 1 failed
  [FAIL] demo-drifted.cassette.json           — EXIT_CODE: agent 退出码 3（允许 [0]）
  [ok  ] demo-gpt5.cassette.json
  [ok  ] demo.cassette.json
```

`--format junit` 出 `<testsuites>`（每条 cassette 一个 testsuite），`--format sarif` 出 2.1.0（每条违规带 cassette 文件名），两者都被 CI 原生消费。

断言文件：

```jsonc
{
  "max_steps": 8, "max_tool_calls": 4, "max_cost_usd": 0.01,
  "max_unmatched": 0, "max_blocked_egress": 0,
  "must_call": ["read_file", "write_file"],
  "must_not_call": ["rm_rf", "git_push"],
  "must_not_write": ["/upload.py", "**/*.pem", "**/.env"],
  "allow_exit_codes": [0],
  "baseline": "baselines/main.egress.jsonl", "max_divergence_seq": 0
}
```

glob 语义：`**` 跨目录、`*` 不跨目录；模式里没有 `/` 匹配任意层级 basename；**以 `/` 开头锚定仓库根**（`/upload.py` 不会命中 `src/upload.py`）。

---

## 语言支持

| 能力 | Python agent | Node agent | Go / Rust / Java / curl |
|---|---|---|---|
| 录制（capture） | ✅ | ✅ | ✅（只认 HTTP） |
| 回放（run） | ✅ | ✅ | ✅（`OPENAI_BASE_URL` 一类环境变量） |
| 硬断网（egress 守卫） | ✅ `sitecustomize` 钩 socket | ✅ `NODE_OPTIONS=--import guard.mjs` 钩 net/dns/fetch | ⚠️ 需容器级隔离 |
| 工具事件（tool.call / file.write） | ✅ `replaykit.local` | ✅ `replaykit.local.mjs` → `POST /__replaykit/events` | ⚠️ 需自己 POST 同一个端点 |

Node 的守卫用 `--import=<file-url>` 注入：file URL 会把空格百分号编码，所以项目路径带
空格也不会炸，而且不占环境变量体积。`run.json` 里的 `guards` 字段会如实写出武装了什么
（`["python:sitecustomize", "node:guard.mjs"]`），CI 可以直接断言。

跨语言验证（本仓库自带，`tests/test_node_agent.py` + `tests/test_node_guard.py` 守护）：

```console
$ replaykit run --cassette demo.cassette.json --cwd examples/demo/workspace -- node examples/node-agent/agent.mjs
[run] exit=0 served=2 matched=2 unmatched=0
  [node-agent] 第 1 步 read_file({"path":"tests/test_upload.py"})
  [node-agent] 第 2 步 write_file({"path": "src/upload.py", ...})
  [node-agent] 同一份 cassette，Node 侧回放命中
```

同一次运行里，Node 上报的 `tool.call` / `file.write` 与 Python 侧一样落在**同一条**
`egress.jsonl` 上，所以 diff / gate / bisect 对两种语言一视同仁。

## 看得见：`replaykit view`

不想在终端里读 JSON 的时候：

```bash
replaykit view --cassette cassettes/prod-fail.json          # 看录制内容
replaykit view --egress out/egress.jsonl                    # 看一次运行
replaykit view --a baselines/main.egress.jsonl --b out/egress.jsonl   # 看分歧
```

zero-dependency 本地服务（只监听 127.0.0.1、只读、一次性进程）：

- 左侧事件时间线，标出 kind / 模型 / 工具调用与文件写入；可过滤
- 右侧 `请求 / 响应 / 原始 JSON` 三个 tab，JSON 树可折叠
- diff 模式：顶部横幅直接写「首个分歧：第 N 个事件（模型第 M 步之后）」，横向并排列出两侧事件与字段级 delta
- 端点是一组 JSON（`/api/summary`、`/api/events`、`/api/diff`、`/api/raw?index=N`），所以也能喂给别的 IDE 插件

细节见 [docs/view.md](docs/view.md)。

## 用真 SDK 验证（不是手写 urllib）

`examples/real-sdk/agent.py` 用**官方 `openai` SDK**（流式 + tools），先 capture 再离线回放：

```console
$ replaykit capture --out sdk.cassette.json --verify -- python examples/real-sdk/agent.py
[capture] interactions=1 request=... response=...
[capture] 验证：立刻用这份 cassette 离线回放一次
[capture] matched=1 unmatched=0 blocked_egress=0
```

`tests/test_openai_sdk.py` 会断言：回放时**上游只被打了 1 次请求**（那次是录制），
之后所有流量都来自 cassette —— 也就是真 SDK 的连接池/重试/SSE 解析器都被伺候住了。

---

## cassette 体积

长任务里 messages 是 **O(n²)** 增长的，不处理的话 cassette 根本进不了 git。默认开启前缀折叠：

```jsonc
"interactions": [
  { "seq": 1, "request": {"messages": [ /* 完整 */ ]} },
  { "seq": 2, "request": {"messages": {"$prefix_of": 1, "tail": [ /* 只存新增 */ ], "count": 4}} }
]
```

30 步、每步 ~2.4KB 上下文实测：**1382 KB → 115 KB**（12×）。`expanded_messages()` / `raw_body()` 负责还原，`fork` 与指纹计算都走还原后的完整请求体。

```bash
replaykit compact --in old.cassette.json --out new.cassette.json
```

---

## CI：GitHub Action

```yaml
- uses: datouy/replaykit@v1
  with:
    suite: cassettes/
    assertions: replaykit.assertions.json
    command: python -m your_agent
    format: markdown
```

Action 会把报告打到 Job Summary，并以 gate 的退出码收尾（`0` 通过 / `1` 有违规）。仓库根目录的 [action.yml](action.yml) 是 composite action，零第三方依赖。

---

## cassette 是什么

纯 JSON，人类可读，能 code review：

```jsonc
{
  "schema": "replaykit/cassette@2",
  "id": "cass_569806e3c9be",
  "goal": "修复 upload() 的空文件处理",
  "match": {"mode": "fingerprint", "relax": []},
  "redactions": [{"rule": "email", "hits": 1}],
  "interactions": [
    {"seq": 1, "kind": "llm", "provider": "openai", "stream": true,
     "request": {"fingerprint": "sha256:...", "model": "gpt-4o-mini", "messages": [...],
                 "tools": [...], "raw": {...}},
     "response": {"status": 200, "body": {...}, "chunks": [...]},
     "meta": {"tokens": {"in": 213, "out": 48}, "cost_usd": 0.00012},
     "integrity": "sha256:..."}
  ],
  "digest": "sha256:..."
}
```

- **匹配靠指纹**（provider + model + messages + tools），不是顺序 —— 并发/重试/跳步都不会串味；
- **`tool_call_id` 刻意不进指纹**：它是 provider 生成的指针，不是语义，带上它「换 SDK 重生成 id」就会被误判成行为变化；
- **完整性靠双哈希**（单条 `integrity` + 总 `digest`）：手改任何一个字节都会在 `load` 阶段被抓出来并指出第几条；
- 脱敏是结构感知的：改值不改结构，同一明文 → 同一占位符，所以脱敏之后回放仍然命中。

详细 schema：[docs/cassette-format.md](docs/cassette-format.md)。

---

## 把工具调用也接进事件流

```python
from replaykit.local import emit, tool_call, record_file_op

emit("session.start", goal="修 upload 测试")
with tool_call("write_file", {"path": "src/a.py"}) as call:
    Path("src/a.py").write_text(code)
    call.result = {"bytes": len(code)}
record_file_op("src/a.py")     # 让 must_not_write 这类策略有据可依
```

未设置 `REPLAYKIT_EVENT_LOG` 时全部是 no-op，可以永远留在业务代码里。

---

## 架构

```
trace / 真实流量
   │  capture.py（录制代理）· importers.py（OTel/Langfuse/LangSmith/OpenInference）
   ▼
cassette.py   脱敏 + 指纹 + 前缀折叠 + 双哈希封签
   │
   ├── server.py    离线 /v1（OpenAI + Anthropic，SSE 逐 chunk 回放）
   ├── sandbox.py   egress 守卫 + 时钟/RNG/UUID 冻结 + 环境净化
   ├── runner.py    子进程 + egress 合并 + run.json
   ├── diff.py      语义对齐 → 首个分歧 + JSON-path delta + state_hash
   ├── gate.py      断言 → text/markdown/JUnit/SARIF
   ├── suite.py     整套 cassette → 一个退出码
   ├── bisect.py    git bisect 判定器
   └── fork.py      反事实单变量重跑
```

详见 [docs/architecture.md](docs/architecture.md)。

---

## 诚实的限制

- **只会回答录过的请求。** prompt / 工具 schema 一改就 miss —— 这是设计不是 bug：miss 就是在告诉你「行为变了」。
- **进程内守卫不是内核沙箱**，拦的是 Python 的 socket 层 / Node 的 net+dns 层；原生二进制直接发 raw packet 就绕过了。要强隔离请配真沙箱（容器 / firejail / E2B）。
- **Go / Rust / Java 没有等价的注入点**：只靠 HTTP 层录制与回放，硬断网要用容器。
- **时间冻结是「可重复」而非「时间旅行」**：`datetime.now()` 不受影响（刻意不做全局 monkeypatch）。
- **成本是录制的估计值**，离线回放实付 $0。

## 还不是产品的地方（明确列出来，别自己踩）

| 缺口 | 影响 | 现在怎么办 |
|---|---|---|
| **PyPI 上的 `replaykit` 不是这个项目** | 同名包是别人的鼠标键盘录制库 | 装 `agent-replaykit`（命令与 import 仍是 `replaykit`）。`release.yml`（Trusted Publishing）与 [RELEASING.md](RELEASING.md) 已按新名改好；缺的只有「你的账号 + 一次 tag」 |
| Go / Rust / Java 无硬断网 | 这些语言的 agent 回放时不阻断真实出网 | 用容器跑 `replaykit run`，或等 `--guard proxy` 之外的方案 |
| cassette 版本迁移器缺失 | `schema` 升版后旧文件要重录 | 目前只有 `@2` |
| 并发/重试请求未显式建模 | 并行 agent 的 egress 顺序按到达顺序记 | 指纹匹配仍能对上，但 diff 的顺序可能抖 |
| 没在大型真实仓库验证过 | 只有 examples + 一个真实项目的 CLAUDE.md 回归 | 欢迎拿你的 trace 打脸 |

> 打包这一条踩过的坑值得记下来：第一版 wheel 漏了 `node_guard/guard.cjs`，
> `pip install` 之后 `replaykit run` 直接崩。现在 `release.yml` 会断言 wheel 里必须
> 有该文件，且代码里降级成「没有 Node 守卫」而不是整条命令失败。

---

## Roadmap

- [ ] `POST /__replaykit/events`：让非 Python agent 也能上报 tool.call
- [ ] `serve`：把 cassette 当常驻 mock 服务（手工调试用）
- [ ] MCP `tools/call` 事件级回放
- [ ] `diff --three-way`（基线 / 候选 / 线上真实 trace）
- [ ] cassette schema 迁移器 + PyPI 发布 + VS Code 扩展

## 贡献

最适合新贡献者的位置：**importer**（每个平台一个文件）、**录制协议适配**（新的 `/v1/*` 端点）、**断言码**（新 check code + 测试）。

```bash
python -m unittest discover -s tests -t .
python examples/demo/make_demo.py
```

MIT License.
