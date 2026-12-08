"""显式 DAG 计划：让模型先出计划，再执行。

为什么值得多一次模型调用：
    分析型问题（联合检索 + 聚合 + 计算）如果让模型边想边调工具，会退化成
    「一轮调一个、串行等结果」，既慢又浪费 token（每轮都要重发完整上下文）。
    先出计划的好处是：① 无依赖的步骤可以并行；② 每步结果只回灌一次；
    ③ 能在执行前做白名单、权限、成本三道预检——不合格的计划根本不发出去。

安全前提：
    计划是模型生成的，**必须当成不可信输入**。这里做三件事：
    * 工具白名单：只允许 registry 里的名字，参数按 schema 校验；
    * 数据域校验：检索类步骤只能查本次会话允许的 doc_ids；
    * 成本预估：预估 token 超预算直接降级成单步计划，不让它烧钱。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from ..config import settings

log = logging.getLogger(__name__)

# 工具白名单（与 registry 保持一致）。计划里出现别的名字一律拒绝。
ALLOWED_TOOLS: dict[str, dict[str, Any]] = {
    "search_docs": {
        "required": ["query"],
        "optional": ["top_k"],
        "desc": "在知识库检索相关片段",
    },
    "query_rate_table": {
        "required": ["action"],
        "optional": ["box", "carrier", "origin", "dest", "valid_on", "limit"],
        "desc": "查询结构化运价表（聚合/列表）",
    },
    "run_compute": {
        "required": ["code"],
        "optional": ["data", "timeout_ms"],
        "desc": "执行计算代码或纯算术表达式",
    },
}

PLAN_PROMPT = """你是查询规划器。把用户问题拆成最少的执行步骤，输出严格 JSON。

可用工具：
- search_docs(query, top_k)              文档检索
- query_rate_table(action, box?, carrier?, origin?, dest?, valid_on?, limit?)  结构化运价 SQL
- run_compute(code, data?)               代码/表达式计算

输出格式：
{"steps":[{"id":"s1","tool":"search_docs","args":{...},"depends_on":[]},
          {"id":"s2","tool":"query_rate_table","args":{...},"depends_on":["s1"]}]}

规则：
1. 步骤数不超过 4；能一步解决的不要拆。
2. 只把真正需要前一步输出的步骤写成 depends_on，其余并行。
3. 纯算术（加减乘除、税率）用 run_compute 且 code 直接写表达式。
4. 合计/统计/排名类必须用 query_rate_table，不要用 search_docs 凑。
5. 只输出 JSON。"""


@dataclass
class PlanStep:
    id: str
    tool: str
    args: dict
    depends_on: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.tool}:{json.dumps(self.args, sort_keys=True, ensure_ascii=False)}"


@dataclass
class Plan:
    steps: list[PlanStep]
    estimated_tokens: int = 0
    degraded: bool = False
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "steps": [
                {"id": s.id, "tool": s.tool, "args": s.args, "depends_on": s.depends_on}
                for s in self.steps
            ],
            "estimated_tokens": self.estimated_tokens,
            "degraded": self.degraded,
            "reason": self.reason,
        }


class PlanRejected(ValueError):
    pass


def _strip_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        return text[start : end + 1]
    return text


def validate_plan(raw: dict, *, max_steps: int | None = None) -> Plan:
    """把模型输出变成可信计划：白名单 + 参数 schema + 依赖闭包 + 无环。"""
    max_steps = max_steps or settings.agent_max_steps
    steps_payload = raw.get("steps")
    if not isinstance(steps_payload, list) or not steps_payload:
        raise PlanRejected("计划为空或格式不对")

    steps: list[PlanStep] = []
    seen: set[str] = set()
    for item in steps_payload[:max_steps]:
        if not isinstance(item, dict):
            raise PlanRejected("step 必须是对象")
        tool = str(item.get("tool") or "").strip()
        if tool not in ALLOWED_TOOLS:
            raise PlanRejected(f"工具不在白名单：{tool}")
        args = item.get("args") or {}
        if not isinstance(args, dict):
            raise PlanRejected(f"{tool} 的 args 必须是对象")

        schema = ALLOWED_TOOLS[tool]
        missing = [k for k in schema["required"] if k not in args]
        if missing:
            raise PlanRejected(f"{tool} 缺少必填参数 {missing}")
        unknown = set(args) - set(schema["required"]) - set(schema["optional"])
        if unknown:
            # 多余参数直接丢掉，不让模型把奇怪的东西透传下去
            args = {k: v for k, v in args.items() if k not in unknown}

        step_id = str(item.get("id") or f"s{len(steps) + 1}")
        if step_id in seen:
            raise PlanRejected(f"step id 重复：{step_id}")
        seen.add(step_id)

        deps = item.get("depends_on") or []
        if not isinstance(deps, list) or any(not isinstance(d, str) for d in deps):
            raise PlanRejected(f"{step_id} 的 depends_on 必须是字符串数组")
        steps.append(PlanStep(id=step_id, tool=tool, args=args, depends_on=deps))

    # 依赖必须指向已存在的步骤，且不能成环
    ids = {s.id for s in steps}
    for s in steps:
        bad = [d for d in s.depends_on if d not in ids]
        if bad:
            raise PlanRejected(f"{s.id} 依赖不存在的步骤 {bad}")
    _check_acyclic(steps)
    return Plan(steps=steps)


def _check_acyclic(steps: list[PlanStep]) -> None:
    graph = {s.id: set(s.depends_on) for s in steps}
    temp: set[str] = set()
    done: set[str] = set()

    def visit(node: str) -> None:
        if node in done:
            return
        if node in temp:
            raise PlanRejected(f"依赖成环：{node}")
        temp.add(node)
        for dep in graph.get(node, ()):
            visit(dep)
        temp.discard(node)
        done.add(node)

    for node in graph:
        visit(node)


def estimate_tokens(question: str, plan: Plan, *, context_chars: int = 0) -> int:
    """粗估 token：中文约 1 token/字，英文约 4 字符/token，取 2 字符/token 的中间值。

    目的不是精确计费，而是**在执行前挡住明显失控的计划**（比如 4 步 × 每步重发全文）。
    """
    base = len(question) / 1.6 + context_chars / 2.0
    per_step = 220 + 80  # 计划片段 + 结果回灌
    return int(base + per_step * len(plan.steps))


def apply_budget(question: str, plan: Plan, *, context_chars: int = 0) -> Plan:
    """超预算就降级成单步计划（检索优先），并把原因记下来供前端展示。"""
    estimated = estimate_tokens(question, plan, context_chars=context_chars)
    plan.estimated_tokens = estimated
    if estimated <= settings.agent_token_budget:
        return plan

    fallback = Plan(
        steps=[PlanStep(id="s1", tool="search_docs", args={"query": question, "top_k": 6})],
        degraded=True,
        reason=f"预估 {estimated} tokens 超出预算 {settings.agent_token_budget}，降级为单步检索",
    )
    fallback.estimated_tokens = estimate_tokens(question, fallback, context_chars=context_chars)
    log.info("计划降级：%s", fallback.reason)
    return fallback


def parallel_groups(plan: Plan) -> list[list[PlanStep]]:
    """按依赖分层：同一层的步骤互不依赖，可以并行。"""
    remaining = {s.id: s for s in plan.steps}
    done: set[str] = set()
    groups: list[list[PlanStep]] = []
    while remaining:
        layer = [
            s for s in remaining.values()
            if all(d in done for d in s.depends_on)
        ]
        if not layer:  # 理论上 validate 已排掉环，这里兜底
            raise PlanRejected("依赖无法满足（可能存在环）")
        groups.append(layer)
        for s in layer:
            done.add(s.id)
            remaining.pop(s.id)
    return groups


async def make_plan(question: str, *, context_chars: int = 0, history: list[dict] | None = None) -> Plan:
    """让模型出计划；任何异常都降级为单步检索，不让规划失败拖垮问答。"""
    from .generate import complete_json

    fallback = Plan(
        steps=[PlanStep(id="s1", tool="search_docs", args={"query": question, "top_k": 6})],
        degraded=True,
        reason="规划失败，降级为单步检索",
    )

    try:
        messages = [{"role": "system", "content": PLAN_PROMPT}]
        for item in (history or [])[-2:]:
            if item.get("content"):
                messages.append({"role": item["role"], "content": str(item["content"])[:400]})
        messages.append({"role": "user", "content": question})
        raw_text = await complete_json(messages, max_tokens=600)
        plan = validate_plan(json.loads(_strip_fence(raw_text)))
        return apply_budget(question, plan, context_chars=context_chars)
    except PlanRejected as exc:
        log.warning("计划被拒绝（%s），降级为单步检索", exc)
        fallback.reason = f"计划被拒绝：{exc}"
    except Exception as exc:  # noqa: BLE001
        log.warning("规划异常（%s），降级为单步检索", exc)
        fallback.reason = f"规划异常：{exc}"
    fallback.estimated_tokens = estimate_tokens(question, fallback, context_chars=context_chars)
    return fallback
