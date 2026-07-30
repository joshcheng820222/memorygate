#!/usr/bin/env python3
"""MemoryGate 影子期日报。

统计昨日 gate-log.jsonl：判定分布、FNR-proxy（SKIP/UNCERTAIN 但召回非空）、
召回延迟对照、注入字符估算。no_agent 脚本：无数据时静默（空 stdout）。
"""
import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOG = Path.home() / ".hermes" / "hindsight" / "gate-log.jsonl"
CST = timezone(timedelta(hours=8))

if not LOG.exists():
    sys.exit(0)

# 昨日 CST 日期
yesterday = (datetime.now(CST) - timedelta(days=1)).date()
rows = []
for line in LOG.read_text(encoding="utf-8").splitlines():
    try:
        r = json.loads(line)
        ts = datetime.fromisoformat(r["ts"].replace("Z", "+00:00")).astimezone(CST)
        if ts.date() == yesterday:
            rows.append(r)
    except Exception:
        continue

if not rows:
    sys.exit(0)

# 每个 (bank, session) 的最终记录（annotate 会覆盖 evaluate 的初始行）
final = {}
for r in rows:
    final[(r.get("bank"), r.get("session"), r.get("q_hash"))] = r
recs = list(final.values())

dist = Counter(r["decision"] for r in recs)
total = len(recs)

# FNR-proxy: SKIP/UNCERTAIN 判定但实际召回了非空结果（影子期召回照跑）
proxy_hits, proxy_base = 0, 0
for r in recs:
    if r["decision"] in ("skip", "uncertain") and r.get("recall_ms") is not None:
        proxy_base += 1
        if (r.get("num_results") or 0) > 0 and (r.get("result_chars") or 0) > 0:
            proxy_hits += 1
fnr_proxy = proxy_hits / proxy_base * 100 if proxy_base else 0.0

# 延迟
lat = [r["recall_ms"] for r in recs if r.get("recall_ms") is not None]
avg_lat = sum(lat) / len(lat) if lat else 0

# 若 enforce：SKIP 可省下的注入字符与召回次数
saved_chars = sum((r.get("result_chars") or 0) for r in recs if r["decision"] == "skip")
saved_calls = sum(1 for r in recs if r["decision"] == "skip")

verdict = "✅ 达标（≤5%，可考虑 enforce）" if fnr_proxy <= 5 and proxy_base >= 20 else (
    "⚠️ 超阈值" if proxy_base >= 20 else "ℹ️ 样本不足 20 条，继续观察")

print(f"""📊 MemoryGate 影子日报 · {yesterday}

判定分布（共 {total} 条）：
  PASS {dist.get('pass', 0)} · UNCERTAIN {dist.get('uncertain', 0)} · SKIP {dist.get('skip', 0)}
  SKIP 率 {dist.get('skip', 0)/total*100:.0f}%

FNR-proxy（误杀代理指标）：
  SKIP/UNCERTAIN 且召回非空 {proxy_hits}/{proxy_base} = {fnr_proxy:.1f}%  {verdict}

若当日 enforce 的效果估算：
  省召回调用 {saved_calls} 次 · 省注入 {saved_chars:,} 字符
  平均召回延迟 {avg_lat:.0f}ms（{len(lat)} 次实测）""".strip())
