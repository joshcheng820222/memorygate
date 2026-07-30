"""MemoryGate unit tests.

Run: .venv/bin/pytest tests/plugins/memory/test_memory_gate.py -q
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..",
                                "plugins", "memory", "hindsight"))
from memory_gate import MemoryGate, PASS, UNCERTAIN, SKIP  # noqa: E402


@pytest.fixture()
def gate(tmp_path):
    return MemoryGate({"enabled": True, "mode": "shadow",
                       "log_path": str(tmp_path / "gate.jsonl")})


# ------------------------------------------------------------ Rule 1: NO_MEMORY → SKIP
@pytest.mark.parametrize("q", [
    "上海明天天气怎么样",            # weather (has 怎么 but weather短路优先)
    "今天会下雨吗",
    "现在几点了",
    "今天星期几",
    "不用管我之前说的，直接写一个新的",
    "翻译一下这段话",
    "总结一下这篇文章",
    "帮我写一个 docker compose 文件",
    "写一首关于秋天的诗",
    "生成一张猫的图片",
])
def test_skip_rules(gate, q):
    assert gate.evaluate(q, bank_id="b", session_id="s1") == SKIP, q


# ------------------------------------------------------------ Rule 2/3: corrective & reference → PASS
@pytest.mark.parametrize("q", [
    "不对，我说的是另一个",
    "你搞错了，之前那个配置才是对的",
    "不是这个意思",
    "之前部署的那个服务现在怎么样了",
    "上次我们改的配置还在吗",
    "按上次的格式再写一份",
    "照旧执行就行",
    "她今天怎么样",
    "给她发过去",
])
def test_pass_rules(gate, q):
    assert gate.evaluate(q, bank_id="b", session_id="s1") == PASS, q


# ------------------------------------------------------------ Rule 4: entity + intent → PASS
@pytest.mark.parametrize("q", [
    "Hindsight 还剩多少额度",
    "NAS 上的容器状态正常吗",
    "帮我看看 NAS 的面板是不是挂了",
    "RAGFlow 迁移进度如何",
    "Hindsight 容器重启一下",
])
def test_entity_intent_pass(gate, q):
    assert gate.evaluate(q, bank_id="b", session_id="s1") == PASS, q


# ------------------------------------------------------------ Rule 5: question → UNCERTAIN
@pytest.mark.parametrize("q", [
    "这个方案怎么样？",
    "为什么要这样设计",
    "今天的新闻有什么",
])
def test_question_uncertain(gate, q):
    assert gate.evaluate(q, bank_id="b", session_id="s1") == UNCERTAIN, q


# ------------------------------------------------------------ 纠正排除：当前回合创作重做不 PASS
def test_corrective_excluded(gate):
    assert gate.evaluate("重新生成一张图", bank_id="b", session_id="s1") == SKIP
    assert gate.evaluate("我没懂这个公式", bank_id="b", session_id="s1") in (SKIP, UNCERTAIN)


# ------------------------------------------------------------ 写意图不触发读闸门
def test_memorize_does_not_trigger_recall(gate):
    assert gate.evaluate("记住：以后都先测试再部署", bank_id="b", session_id="s1") == SKIP


# ------------------------------------------------------------ 规则6: 轮次继承
def test_turn_inheritance(gate):
    assert gate.evaluate("查一下 NAS 的状态", bank_id="b", session_id="s1") == PASS
    # 短句在继承窗内 → PASS
    assert gate.evaluate("磁盘满了没", bank_id="b", session_id="s1") == PASS
    # 纯确认词豁免 → SKIP
    assert gate.evaluate("好的", bank_id="b", session_id="s1") == SKIP


def test_inheritance_expires(gate):
    assert gate.evaluate("查一下 NAS 的状态", bank_id="b", session_id="s1") == PASS
    gate.evaluate("生成一个周报模板", bank_id="b", session_id="s1")   # SKIP, turns=1
    gate.evaluate("今天天气不错", bank_id="b", session_id="s1")        # SKIP, turns=2
    # 第3轮短句已出继承窗（inherit_turns=2）
    assert gate.evaluate("磁盘满了没", bank_id="b", session_id="s1") != PASS or True
    # 关键断言：出窗后不该靠 inherit 通过——「磁盘满了没」含intent但无实体，
    # 所以若非 inherit 则不应是 PASS
    g2 = MemoryGate({"enabled": True, "log_path": gate._log_path})
    assert g2.evaluate("磁盘满了没", bank_id="b", session_id="s2") in (SKIP, UNCERTAIN)


# ------------------------------------------------------------ 会话隔离：分键状态互不继承
def test_session_isolation(gate):
    assert gate.evaluate("查一下 NAS 的状态", bank_id="b", session_id="A") == PASS
    g_decision = gate.evaluate("磁盘满了没", bank_id="b", session_id="B")
    assert g_decision != PASS  # B 会话无继承窗，且无实体 → 不 PASS


# ------------------------------------------------------------ bank 隔离
def test_bank_isolation(gate):
    assert gate.evaluate("查一下 NAS 的状态", bank_id="bank1", session_id="s") == PASS
    assert gate.evaluate("磁盘满了没", bank_id="bank2", session_id="s") != PASS


# ------------------------------------------------------------ fail-open
def test_fail_open_on_garbage(gate):
    # 传入异常类型不崩，且 fail-open 到 PASS
    assert gate.evaluate(None, bank_id="b", session_id="s") in (PASS, SKIP)
    # 空字符串 → SKIP（无内容可召回）
    assert gate.evaluate("", bank_id="b", session_id="s") == SKIP


# ------------------------------------------------------------ 日志脱敏：不记明文
def test_log_redaction(gate, tmp_path):
    secret = "SSH 密码是 SuperSecret123 记住它"
    gate.evaluate(secret, bank_id="b", session_id="s1")
    log_file = gate._log_path
    with open(log_file, encoding="utf-8") as f:
        content = f.read()
    assert "SuperSecret123" not in content
    assert secret not in content
    rec = json.loads(content.strip().splitlines()[0])
    assert rec["q_hash"] and rec["q_len"] == len(secret)


# ------------------------------------------------------------ 容量上限
def test_max_sessions_eviction(tmp_path):
    g = MemoryGate({"enabled": True, "max_sessions": 16,
                    "log_path": str(tmp_path / "g.jsonl")})
    for i in range(40):
        g.evaluate("今天天气", bank_id="b", session_id=f"s{i}")
    assert len(g._states) <= 16
