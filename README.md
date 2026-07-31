# MemoryGate — Recall Relevance Gate for Hermes + Hindsight

[中文文档](README-CN.md)

A local patch for [Hermes Agent](https://github.com/NousResearch/hermes-agent)'s
Hindsight memory provider that decides **whether a turn actually needs memory
recall** — before the recall fires.

## Why

Hermes's built-in Hindsight provider has `auto_recall: true`, which injects
recalled memories into the context of **every** user turn. In practice:

- ~40% of turns (weather, clock, "write me X", translations, pure
  acknowledgements) don't need long-term memory at all
- every injection costs embedding calls, tokens, and context noise
- irrelevant memories can actively degrade answers

MemoryGate sits in front of `queue_prefetch` and emits a 3-state decision:

| Decision | Behavior |
|---|---|
| `PASS` | Fire recall with full budget |
| `UNCERTAIN` | Fire recall with low budget |
| `SKIP` | No recall; invalidate any stale cached result slot |

## Design

- **Rule-based, zero LLM cost** — intent composition beats keyword hits:
  - Rule 1: NO_MEMORY short-circuit (weather/clock/translate/create) → SKIP,
    unless a history-reference word overrides it
  - Rule 2: corrective / back-reference ("不是这个", "上次那个") → PASS
  - Rule 3: history-reference words (之前/上次/老规矩/继续/…) → PASS
  - Rule 4: known entity + operation/status intent → PASS
  - Rule 5: question shape → UNCERTAIN
  - Rule 6: turn inheritance — decisions are keyed per `(bank, session)` and
    inherited across turns; pure acknowledgements don't reset state
  - Write-intent words (记住/别忘了) never trigger the read gate
- **Shadow mode first** — decisions and a redacted JSONL log
  (`~/.hermes/hindsight/gate-log.jsonl`) are produced, but the caller ignores
  them. Observe before you enforce.
- **Fail-open everywhere** — dynamic import, init failure, or context-mode
  mismatch all degrade to "no gate" instead of breaking memory.

### Shadow data (first deployment, 211 decisions)

| Decision | Share |
|---|---|
| SKIP | 41% |
| UNCERTAIN | 32% |
| PASS | 27% |

i.e. ~4 out of 10 turns would skip recall entirely with no loss.

## Files

- `memory_gate.py` — the gate engine (self-contained, no Hermes imports)
- `hermes-hindsight-integration.patch` — 6 insertion points into
  `plugins/memory/hindsight/__init__.py` (gate init, prefetch evaluation,
  gen-bound async result slots, session binding, SKIP invalidation,
  UNCERTAIN low budget)
- `test_memory_gate.py` — 36 unit tests
- `shadow_report.py` — daily shadow-mode report (decision distribution,
  FNR-proxy, latency comparison; silent when no data — designed for cron)

## Configuration

Add to `~/.hermes/hindsight/config.json`:

```json
{
  "gate": {
    "enabled": true,
    "mode": "shadow"
  }
}
```

Set `"mode": "enforce"` to actually gate recalls after reviewing shadow logs.

The entity list in `memory_gate.py::_DEFAULT_ENTITIES` is deliberately a
generic example — replace it with the service/device/people names of your
own deployment.

## Status

Maintained as a local patch against Hermes Agent upstream. The upstream
project removed its own gating experiment, so this repo tracks our continued
maintenance: re-based onto each Hermes release we deploy.

## License

MIT
