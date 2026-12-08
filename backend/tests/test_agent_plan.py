"""DAG 计划与执行的单元测试：白名单、依赖、并行、缓存、重试、预算降级。"""

from __future__ import annotations

import asyncio

import pytest

from app.rag import dag, planner
from app.rag.planner import Plan, PlanRejected, PlanStep, parallel_groups, validate_plan


def _plan(*steps: tuple[str, str, dict, list[str]]) -> Plan:
    return Plan(steps=[PlanStep(id=s[0], tool=s[1], args=s[2], depends_on=s[3]) for s in steps])


# ── 1. 计划校验（模型输出当不可信输入）─────────────────────────────
def test_validate_accepts_well_formed_plan() -> None:
    plan = validate_plan({
        "steps": [
            {"id": "s1", "tool": "search_docs", "args": {"query": "运价"}, "depends_on": []},
            {"id": "s2", "tool": "query_rate_table", "args": {"action": "aggregate", "box": "40HQ"},
             "depends_on": ["s1"]},
        ]
    })
    assert [s.id for s in plan.steps] == ["s1", "s2"]
    assert plan.steps[1].depends_on == ["s1"]


@pytest.mark.parametrize("payload, needle", [
    ({}, "计划为空"),
    ({"steps": [{"tool": "rm_rf", "args": {}}]}, "白名单"),
    ({"steps": [{"tool": "search_docs", "args": {}}]}, "缺少必填"),
    ({"steps": [{"id": "s1", "tool": "search_docs", "args": {"query": "a"}},
                {"id": "s1", "tool": "search_docs", "args": {"query": "b"}}]}, "重复"),
    ({"steps": [{"id": "s1", "tool": "search_docs", "args": {"query": "a"}, "depends_on": ["s9"]}]}, "不存在"),
])
def test_validate_rejects_bad_plans(payload: dict, needle: str) -> None:
    with pytest.raises(PlanRejected) as exc:
        validate_plan(payload)
    assert needle in str(exc.value)


def test_validate_rejects_cycle() -> None:
    with pytest.raises(PlanRejected) as exc:
        validate_plan({"steps": [
            {"id": "s1", "tool": "search_docs", "args": {"query": "a"}, "depends_on": ["s2"]},
            {"id": "s2", "tool": "search_docs", "args": {"query": "b"}, "depends_on": ["s1"]},
        ]})
    assert "成环" in str(exc.value)


def test_validate_drops_unknown_args() -> None:
    plan = validate_plan({"steps": [
        {"id": "s1", "tool": "run_compute", "args": {"code": "1+1", "__evil__": "x"}},
    ]})
    assert "__evil__" not in plan.steps[0].args


def test_parallel_groups_layers() -> None:
    plan = _plan(
        ("s1", "search_docs", {"query": "a"}, []),
        ("s2", "query_rate_table", {"action": "list"}, []),
        ("s3", "run_compute", {"code": "1+1"}, ["s1"]),
    )
    layers = parallel_groups(plan)
    assert [[s.id for s in layer] for layer in layers] == [["s1", "s2"], ["s3"]]


def test_budget_degrades_to_single_search(monkeypatch) -> None:
    monkeypatch.setattr(planner.settings, "agent_token_budget", 100)
    big = _plan(*[(f"s{i}", "search_docs", {"query": f"q{i}"}, []) for i in range(1, 5)])
    out = planner.apply_budget("问题" * 50, big)
    assert out.degraded is True
    assert len(out.steps) == 1 and out.steps[0].tool == "search_docs"
    assert "预算" in out.reason


# ── 2. 执行器：并行 / 缓存 / 重试 / 依赖跳过 ────────────────────────
class Ctx:
    def __init__(self, search=None, rate=None, compute=None):
        self.question = "测试问题"
        self.doc_ids = []
        self.search = search or (lambda q, k: [{"id": f"c-{q}", "content": "x"}])
        self.rate_query = rate or (lambda args: {"stdout": "{}", "exit_code": 0})
        self.compute = compute or (lambda name, args: {"value": 1})
        self.cache = dag.StepCache(ttl=60)

    @property
    def scope(self) -> str:
        return "test-scope"


@pytest.mark.asyncio
async def test_independent_steps_run_in_parallel() -> None:
    starts: list[float] = []

    async def slow_search(q, k):
        starts.append(asyncio.get_running_loop().time())
        await asyncio.sleep(0.15)
        return [{"id": q, "content": "x"}]

    ctx = Ctx(search=slow_search)
    plan = _plan(("s1", "search_docs", {"query": "a"}, []), ("s2", "search_docs", {"query": "b"}, []))
    report = await dag.run_plan(plan, ctx)

    assert len(report.results) == 2 and all(r.ok for r in report.results)
    # 并行：两个步骤的开始时间几乎同时
    assert abs(starts[0] - starts[1]) < 0.05
    assert report.duration_ms < 280


@pytest.mark.asyncio
async def test_cache_hit_skips_second_execution() -> None:
    calls = {"n": 0}

    async def counting_search(q, k):
        calls["n"] += 1
        return [{"id": "c1", "content": "x"}]

    ctx = Ctx(search=counting_search)
    plan = _plan(("s1", "search_docs", {"query": "same"}, []))
    await dag.run_plan(plan, ctx)
    report = await dag.run_plan(plan, ctx)

    assert calls["n"] == 1                 # 第二次命中缓存
    assert report.cache_hits == 1


@pytest.mark.asyncio
async def test_step_retry_then_success(monkeypatch) -> None:
    monkeypatch.setattr(dag.settings, "agent_step_retry", 2)
    attempts = {"n": 0}

    async def flaky(q, k):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("上游 502")
        return [{"id": "c1", "content": "x"}]

    ctx = Ctx(search=flaky)
    report = await dag.run_plan(_plan(("s1", "search_docs", {"query": "q"}, [])), ctx)
    assert report.results[0].ok is True
    assert attempts["n"] == 2


@pytest.mark.asyncio
async def test_dependent_step_skipped_when_parent_fails(monkeypatch) -> None:
    monkeypatch.setattr(dag.settings, "agent_step_retry", 1)

    async def boom(q, k):
        raise RuntimeError("检索挂了")

    ctx = Ctx(search=boom)
    plan = _plan(
        ("s1", "search_docs", {"query": "q"}, []),
        ("s2", "run_compute", {"code": "1+1"}, ["s1"]),
    )
    report = await dag.run_plan(plan, ctx)

    assert report.results[0].ok is False
    assert report.results[1].ok is False
    assert "依赖步骤 s1 未成功" in report.results[1].error
    assert any("失败" in note for note in report.notes)


@pytest.mark.asyncio
async def test_citations_collected_from_search_steps() -> None:
    async def search(q, k):
        return [{"id": "c1", "content": "a"}, {"id": "c2", "content": "b"}]

    ctx = Ctx(search=search)
    report = await dag.run_plan(_plan(("s1", "search_docs", {"query": "q"}, [])), ctx)
    assert [c["id"] for c in report.citations] == ["c1", "c2"]


def test_summarize_keeps_sql_and_compute_values() -> None:
    report = dag.ExecutionReport(results=[
        dag.StepResult("s1", "query_rate_table", True,
                       {"stdout": '{"count": 9, "total": 20910.0}', "exit_code": 0}),
        dag.StepResult("s2", "run_compute", True, {"value": 13464.0, "stdout": ""}),
        dag.StepResult("s3", "search_docs", True, [{"id": "c1"}]),
        dag.StepResult("s4", "search_docs", False, None, error="超时"),
    ])
    text = dag.summarize_for_prompt(report)
    assert "20910" in text and "13464" in text
    assert "命中 1 段" in text and "超时" in text


def test_looks_analytic() -> None:
    from app.rag.analyst import looks_analytic

    assert looks_analytic("这些运价表 40HQ 一共多少条？合计多少？")
    assert looks_analytic("上海和宁波出发的价格分别是多少，对比一下")
    assert not looks_analytic("报销流程是什么样的？")
