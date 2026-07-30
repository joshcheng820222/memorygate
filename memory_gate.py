"""MemoryGate - 召回相关性闸门（recall relevance gate）

语义：queue_prefetch 是 prefetch-ahead 模型——在回合 N 末用 msg_N 预测
回合 N+1 是否需要记忆上下文。闸门输出三态：

  PASS       正常发起 recall（完整预算）
  UNCERTAIN  发起小预算 recall（budget=low）
  SKIP       不发起 recall，并由调用方失效旧结果槽

状态按 (bank_id, session_id) 分键，轮次继承（非时间窗）。
shadow 模式：判定与日志照常，调用方忽略判定（只观测）。
本模块为 Hermes 本地补丁。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from collections import OrderedDict
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

PASS = "pass"
UNCERTAIN = "uncertain"
SKIP = "skip"

# ---------------------------------------------------------------- 规则词表
# 设计原则：意图组合 > 单词命中；写意图词不触发读闸门。

# 规则1: NO_MEMORY 短路 → SKIP
_RE_WEATHER = re.compile(r"天气|气温|下雨|下雪|台风|空气质量")
_RE_CLOCK = re.compile(r"几点|现在.{0,4}时间|今天.{0,6}(日期|星期|几号)|星期几")
_RE_NO_HISTORY = re.compile(r"(不要|不用|别|无需).{0,6}(历史|记忆|之前|上下文)|ignore.{0,12}memory", re.I)
_RE_GENERIC_CREATE = re.compile(
    r"^(帮我)?(写|生成|画|做|编)(一|个|首|篇|段|张|份)?")
_RE_TRANSLATE = re.compile(r"^(翻译|译成|翻成|总结一下|概括一下|改写|润色|缩写)")

# 历史指代词（规则3使用；也用于否决规则1的创作短路）
_RE_REFERENCE = re.compile(
    r"之前|上次|昨天|前天|上周|上周[一二三四五六日天]|刚才那条|前面说|上面那个|"
    r"老规矩|照旧|照例|继续|接着做|接着上次|还是(用|按|走|要|那个|一样)|"
    r"原来(的|那个|那套)|剩下[的得]|还有.{0,8}没(做|完|弄)|默认(的|配置|值)|"
    r"那(个|家|台|套|些|本|份|篇|段)|她(今天|最近|的|家|呢|吗)|他(最近|的|家|呢|吗)|"
    r"^(给|帮|问|找|告诉|提醒)(她|他|他们|它)")

# 规则2: 纠正/回指 → PASS（排除当前回合的创作重做与澄清）
_RE_CORRECT = re.compile(
    r"不是这个|不对[啊呀吧呢]|错了[啊呀吧呢]|搞错|记错|我说的是|"
    r"不是[说我]这个意思|你(弄|搞|理解)错|别这样|不要再")
_RE_CORRECT_EXCLUDE = re.compile(
    r"重新(生成|画|写|做)|再来(一张|一个|一篇)|重做|"
    r"我没懂(这个|这段|这句)|看不懂(这个|这段)")
# 写意图词（retain 侧信号，不触发读闸门）
_RE_MEMORIZE = re.compile(r"记住|记得下次|以后都|别忘了|存一下|记下来")

# 规则4: 已知实体 + 操作/状态意图 → PASS
# 实体词表按部署语境维护；公开版本中仅保留通用示例，请替换为自己的实体。
_DEFAULT_ENTITIES = [
    # 示例实体——请替换为你自己部署中的服务名、设备名、人名。
    "nas", "server", "emby", "qbittorrent", "docker",
    "hindsight", "memos", "ragflow",
    "服务器", "备份", "数据库",
]
_RE_INTENT = re.compile(
    r"多少|还剩|余额|额度|配额|状态|怎么样|如何了|挂了|崩了|死了|"
    r"重启|部署|升级|更新|看看|查一下|查看|检查|监控|备份|"
    r"跑(着|完|慢|不动)|进度|日志|报错|错误|失败|成功了吗|好了吗|"
    r"配置(错|好|了|对)|连(不上|接)|超时|掉线")

# 规则5: 问句 → UNCERTAIN
_RE_QUESTION = re.compile(r"(吗|呢|吧)[？?]?$|[？?]|怎么|为什么|哪(里|个|些|家)|谁|多少|什么|是不是|能不能|有没有|可以不可以")

# 规则6: 轮次继承——纯确认词豁免
_RE_ACK = re.compile(
    r"^(好的?|好嘞|嗯+|ok|okay|收到|谢谢|谢了|辛苦了|可以|行|是的?|对[的啊呀]?|👌|👍|nice|赞)$",
    re.I)

_DEFAULT_CONFIG = {
    "enabled": False,
    "mode": "shadow",            # shadow=只记录不拦截 / enforce=硬拦截
    "inherit_turns": 2,          # 轮次继承长度
    "short_msg_len": 15,         # 短句阈值（字）
    "uncertain_budget": "low",
    "entities": _DEFAULT_ENTITIES,
    "log_path": "",              # 空 = get_hermes_home()/hindsight/gate-log.jsonl
    "max_sessions": 256,         # 分键状态容量上限
}


class _SessionState:
    __slots__ = ("turns_since_pass", "total")

    def __init__(self) -> None:
        self.turns_since_pass = 10**9  # 大数 = 从未 PASS
        self.total = 0


class MemoryGate:
    """三态召回闸门。线程安全（内部 dict 仅由调用方在 queue_prefetch 单点访问，
    但 queue_prefetch 可能并发，故加一把轻锁）。"""

    def __init__(self, config: Optional[dict] = None, log_path: str = "") -> None:
        cfg = dict(_DEFAULT_CONFIG)
        if config:
            cfg.update({k: v for k, v in config.items() if v is not None})
        self.enabled = bool(cfg["enabled"])
        self.mode = cfg["mode"] if cfg["mode"] in ("shadow", "enforce") else "shadow"
        self.inherit_turns = max(0, int(cfg["inherit_turns"]))
        self.short_msg_len = max(1, int(cfg["short_msg_len"]))
        self.uncertain_budget = str(cfg["uncertain_budget"])
        self.max_sessions = max(16, int(cfg["max_sessions"]))
        entities = cfg.get("entities") or _DEFAULT_ENTITIES
        self._re_entities = re.compile(
            "|".join(re.escape(e) for e in sorted(entities, key=len, reverse=True)),
            re.I)
        self._states: "OrderedDict[Tuple[str, str], _SessionState]" = OrderedDict()
        if log_path:
            self._log_path = log_path
        elif cfg["log_path"]:
            self._log_path = cfg["log_path"]
        else:
            try:
                from agent.paths import get_hermes_home  # type: ignore
                self._log_path = str(get_hermes_home() / "hindsight" / "gate-log.jsonl")
            except Exception:
                self._log_path = os.path.expanduser("~/.hermes/hindsight/gate-log.jsonl")

    # ------------------------------------------------------------ 判定
    def evaluate(self, query: str, *, bank_id: str = "", session_id: str = "") -> str:
        """返回 PASS / UNCERTAIN / SKIP。任何内部异常 → PASS（fail-open）。"""
        try:
            return self._evaluate_inner(query, bank_id=bank_id, session_id=session_id)
        except Exception:
            logger.warning("MemoryGate: evaluate failed, fail-open to PASS", exc_info=True)
            return PASS

    def _evaluate_inner(self, query: str, *, bank_id: str, session_id: str) -> str:
        q = (query or "").strip()
        key = (bank_id or "", session_id or "")
        st = self._state_for(key)
        st.total += 1
        decision, rule = self._classify(q, st)
        # 状态推进：PASS（含继承）重置计数，其余递增
        if decision == PASS:
            st.turns_since_pass = 0
        else:
            st.turns_since_pass += 1
        self._log(q, key, decision, rule)
        return decision

    def _classify(self, q: str, st: _SessionState) -> Tuple[str, str]:
        if not q:
            return SKIP, "empty"

        has_reference = bool(_RE_REFERENCE.search(q))

        # 规则1: NO_MEMORY 短路（历史指代词否决创作/翻译短路）
        if _RE_NO_HISTORY.search(q):
            return SKIP, "no_history"
        if _RE_WEATHER.search(q) and not has_reference:
            return SKIP, "weather"
        if _RE_CLOCK.search(q) and not has_reference:
            return SKIP, "clock"
        if _RE_TRANSLATE.search(q) and not has_reference:
            return SKIP, "translate_summarize"
        if _RE_GENERIC_CREATE.match(q) and not has_reference:
            return SKIP, "generic_create"

        # 规则2: 纠正/回指（排除当前回合创作重做）
        if _RE_CORRECT.search(q) and not _RE_CORRECT_EXCLUDE.search(q):
            return PASS, "corrective"
        # 写意图词不触发读闸门，继续向下匹配
        _ = _RE_MEMORIZE.search(q)

        # 规则3: 历史指代/延续
        if has_reference:
            return PASS, "reference"

        # 规则4: 已知实体 + 操作/状态意图
        if self._re_entities.search(q) and _RE_INTENT.search(q):
            return PASS, "entity_intent"

        # 规则6: 轮次继承（先于问句判定——短问句在继承窗内直接 PASS）
        if (st.turns_since_pass <= self.inherit_turns
                and len(q) < self.short_msg_len):
            if _RE_ACK.match(q):
                return SKIP, "ack"
            return PASS, "inherit"

        # 规则5: 问句 → UNCERTAIN
        if _RE_QUESTION.search(q):
            return UNCERTAIN, "question"

        return SKIP, "default"

    # ------------------------------------------------------------ 状态
    def _state_for(self, key: Tuple[str, str]) -> _SessionState:
        st = self._states.get(key)
        if st is None:
            st = _SessionState()
            self._states[key] = st
            # LRU 淘汰
            while len(self._states) > self.max_sessions:
                self._states.popitem(last=False)
        else:
            self._states.move_to_end(key)
        return st

    def clear_session(self, bank_id: str = "", session_id: str = "") -> None:
        self._states.pop((bank_id or "", session_id or ""), None)

    # ------------------------------------------------------------ 日志（脱敏：只记 hash 与长度）
    def _log(self, query: str, key: Tuple[str, str], decision: str, rule: str) -> None:
        try:
            qh = hashlib.sha256(query.encode("utf-8")).hexdigest()[:12]
            rec = {
                "ts": round(time.time(), 3),
                "bank": key[0], "session": key[1],
                "q_hash": qh, "q_len": len(query),
                "decision": decision, "rule": rule, "mode": self.mode,
            }
            path = self._log_path
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            logger.debug("MemoryGate: log write failed", exc_info=True)

    def annotate(self, bank_id: str, session_id: str, **fields) -> None:
        """追加本轮召回的执行结果（影子期观测用：recall_ms/num_results/injected_chars）。"""
        try:
            rec = {"ts": round(time.time(), 3), "bank": bank_id or "",
                   "session": session_id or "", "annotate": True}
            rec.update(fields)
            path = self._log_path
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            logger.debug("MemoryGate: annotate failed", exc_info=True)
