# MemoryGate — Hermes + Hindsight 召回相关性闸门

[Hermes Agent](https://github.com/NousResearch/hermes-agent) Hindsight 记忆
provider 的本地补丁：在召回触发**之前**判断这一轮对话到底需不需要长期记忆。

[English README](README.md)

## 为什么需要它

Hermes 内建的 Hindsight provider 开启 `auto_recall: true` 后，会把召回的记忆
注入**每一轮**用户消息的上下文。实际使用中：

- 约 40% 的对话（天气、时间、"帮我写个 X"、翻译、纯确认）根本不需要长期记忆
- 每次注入都要消耗 embedding 调用、token，并引入上下文噪音
- 无关记忆可能反而拉低回答质量

MemoryGate 挡在 `queue_prefetch` 前面，输出三态判定：

| 判定 | 行为 |
|---|---|
| `PASS` | 正常发起召回（完整预算） |
| `UNCERTAIN` | 发起小预算召回（budget=low） |
| `SKIP` | 不召回，并失效旧的缓存结果槽 |

## 设计

- **纯规则，零 LLM 成本**——意图组合优先于单词命中：
  - 规则 1：NO_MEMORY 短路（天气/时钟/翻译/创作）→ SKIP，
    除非被历史指代词否决
  - 规则 2：纠正/回指（"不是这个"、"上次那个"）→ PASS
  - 规则 3：历史指代词（之前/上次/老规矩/继续/…）→ PASS
  - 规则 4：已知实体 + 操作/状态意图 → PASS
  - 规则 5：问句形态 → UNCERTAIN
  - 规则 6：轮次继承——判定按 `(bank, session)` 分键、跨轮继承；
    纯确认词不重置状态
  - 写意图词（记住/别忘了）永远不触发读闸门
- **先跑影子模式**——判定和脱敏 JSONL 日志
  （`~/.hermes/hindsight/gate-log.jsonl`）照常产出，但调用方忽略判定。
  先观测，再执法。
- **处处 fail-open**——动态导入失败、初始化失败、上下文模式不匹配，
  全部降级为"无闸门"，绝不会弄坏记忆功能。

### 影子数据（首个部署，211 条判定）

| 判定 | 占比 |
|---|---|
| SKIP | 41% |
| UNCERTAIN | 32% |
| PASS | 27% |

也就是说约四成消息可以完全不召回，且无任何损失。

## 文件

- `memory_gate.py` — 闸门引擎（自包含，不依赖 Hermes）
- `hermes-hindsight-integration.patch` — 接入
  `plugins/memory/hindsight/__init__.py` 的 6 个插入点（闸门初始化、
  prefetch 判定、按 generation 绑定的异步结果槽、session 绑定、
  SKIP 失效、UNCERTAIN 低预算）
- `test_memory_gate.py` — 36 个单元测试
- `shadow_report.py` — 影子期日报（判定分布、FNR-proxy、召回延迟对照；
  无数据时静默，适合 cron）

## 配置

在 `~/.hermes/hindsight/config.json` 中加入：

```json
{
  "gate": {
    "enabled": true,
    "mode": "shadow"
  }
}
```

观察影子日志确认无误后，把 `"mode"` 改为 `"enforce"` 即可真正启用拦截。

`memory_gate.py::_DEFAULT_ENTITIES` 里的实体表是通用示例——请替换成
你自己部署中的服务名、设备名、人名。

## 状态

作为 Hermes Agent 上游的本地补丁维护。上游项目移除了其自带的闸门实验，
本仓库持续跟进我们的维护：每次部署的 Hermes 版本升级都会 rebase 并同步。

## 许可证

MIT
