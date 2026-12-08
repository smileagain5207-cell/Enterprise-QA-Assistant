"""运价标准化 schema 与校验。

两个约束来自业务现实：
  1. **每个值都要能指回单元格**（provenance），否则出了错没人能核对；
  2. **不合格的数据不许进价格库**（issues 里出现 error 级问题时整张表转人工），
     因为一条错价流到报价环节，损失比漏一条大得多。
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from pydantic import BaseModel, Field


class Issue(BaseModel):
    level: str            # error | warn
    code: str             # 机器可读，如 total_mismatch
    message: str
    cell: str | None = None


class Surcharge(BaseModel):
    name: str
    amount: float | None = None
    unit: str | None = None
    currency: str | None = None
    provenance: str | None = None


class RateRecord(BaseModel):
    carrier: str | None = None
    origin: str | None = None
    dest: str | None = None
    route: str | None = None
    currency: str = "USD"
    valid_from: str | None = None
    valid_to: str | None = None
    box_prices: dict[str, float] = Field(default_factory=dict)
    surcharges: list[Surcharge] = Field(default_factory=list)
    remarks: list[str] = Field(default_factory=list)
    # 备注/条款编译出的规则（附加费、限重等），见 rules.py
    rules: list[dict] = Field(default_factory=list)
    # 字段路径 → 原文件坐标，如 {"box_prices.40HQ": "F4"}
    provenance: dict[str, str] = Field(default_factory=dict)
    confidence: float = 1.0
    source_sheet: str | None = None
    source_page: int | None = None


class RateTable(BaseModel):
    sheet: str
    template_fp: str
    header_rows: int
    source: str
    columns: dict[str, str] = Field(default_factory=dict)   # 角色 → 表头原文
    records: list[RateRecord] = Field(default_factory=list)
    totals: dict[str, float] = Field(default_factory=dict)  # 合计行（按箱型）
    issues: list[Issue] = Field(default_factory=list)
    skipped_rows: int = 0
    # 由模板缓存或模型裁定后补上的列（用于观测规则覆盖率）
    applied_roles: list[str] = Field(default_factory=list)

    @property
    def has_error(self) -> bool:
        return any(i.level == "error" for i in self.issues)


DATE_PATTERNS = (
    "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y年%m月%d日",
    "%d/%m/%Y", "%m/%d/%Y", "%Y-%m-%d %H:%M:%S",
)
DATE_RANGE_RE = re.compile(
    r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2})\s*[-–—]\s*(\d{4}[-/.]\d{1,2}[-/.]\d{1,2})"
)
# 区间分隔符，按「歧义小」排序：先全角/波浪，再中文，最后才是单横线（易与日期内的 - 混）
RANGE_SEPS = ("~", "～", "至", "—", "－", "--", " - ")


def parse_date(value: Any) -> str | None:
    """能认出来的日期都转成 ISO；认不出返回 None（交给校验层报问题）。"""
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return None
    text = text.replace("年", "-").replace("月", "-").replace("日", "").replace("/", "-").replace(".", "-")
    for pat in ("%Y-%m-%d", "%d-%m-%Y", "%m-%d-%Y"):
        try:
            return dt.datetime.strptime(text, pat).date().isoformat()
        except ValueError:
            continue
    return None


def split_validity(text: Any) -> tuple[str | None, str | None]:
    """把各种写法的有效期拆成 (起, 止)。

    不用“一个正则搞定”的写法：单横线既是日期内部的分隔符，也可能是区间分隔符，
    `2026-04-01-2026-05-31` 会被错误切成 `2026` + `04-01-2026-05-31`（实测踩过）。
    所以按分隔符逐个试，**两侧都能解成日期才算数**。
    """
    if text is None:
        return None, None
    raw = str(text).strip()
    if not raw:
        return None, None

    for sep in RANGE_SEPS:
        if sep not in raw:
            continue
        head, _, tail = raw.partition(sep)
        start, end = parse_date(head), parse_date(tail)
        if start and end:
            return start, end
        if start or end:
            return start, end

    m = DATE_RANGE_RE.search(raw)
    if m:
        return parse_date(m.group(1)), parse_date(m.group(2))
    return parse_date(raw), None


def to_float(value: Any) -> float | None:
    """把各种写法的金额转成数字：`1,850` / `1,850 USD` / `USD 1,850` / `¥2,300`。

    真实报价单里「带币种的字符串」比纯数字多，不识别会直接丢价，
    而丢价是能静默进价格库的（字段为空），比报错更危险。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    text = text.replace(",", "").replace("，", "").replace(" ", "")
    # 去掉币种符号/代码、单位后缀
    for token in ("USD", "CNY", "RMB", "EUR", "HKD", "$", "¥", "￥", "元", "/柜", "/票", "/RT"):
        text = text.replace(token, "")
    # 价格后缀：`1850起` / `1850以上` / `1850以内` —— 取数字本身，后缀语义交给备注
    for suffix in ("起", "以上", "以内", "左右", "不含税", "含税"):
        text = text.replace(suffix, "")
    m = re.match(r"^-?\d+(?:\.\d+)?$", text)
    return float(text) if m else None


PRICE_MIN, PRICE_MAX = 1.0, 100_000.0


def validate_records(records: list[RateRecord], totals: dict[str, float]) -> list[Issue]:
    issues: list[Issue] = []
    for idx, rec in enumerate(records, start=1):
        where = rec.provenance.get("origin") or rec.provenance.get("route") or f"row#{idx}"
        if not rec.box_prices:
            issues.append(Issue(level="error", code="no_price",
                                message=f"第 {idx} 条没有任何箱型价格", cell=where))
        for box, price in rec.box_prices.items():
            if not (PRICE_MIN <= price <= PRICE_MAX):
                issues.append(Issue(level="error", code="price_out_of_range",
                                    message=f"第 {idx} 条 {box} 价格 {price} 超出合理区间",
                                    cell=rec.provenance.get(f"box_prices.{box}")))
        if rec.valid_from and rec.valid_to and rec.valid_from > rec.valid_to:
            issues.append(Issue(level="error", code="validity_reversed",
                                message=f"第 {idx} 条有效期起止颠倒", cell=where))
        if not rec.origin and not rec.dest and not rec.route:
            issues.append(Issue(level="warn", code="no_route",
                                message=f"第 {idx} 条缺少起运港/目的港/航线", cell=where))

    # 合计行勾稽：表里写的合计 vs 明细相加
    for box, total in totals.items():
        computed = round(sum(r.box_prices.get(box, 0.0) for r in records), 2)
        if abs(computed - total) > 0.01:
            issues.append(Issue(
                level="error", code="total_mismatch",
                message=f"{box} 合计行为 {total}，明细相加为 {computed}（差 {round(computed - total, 2)}）",
            ))
    return issues


def check_formulas(grid, issues: list[Issue]) -> None:
    """公式勾稽：SUM 类公式用明细重算，和缓存值比。

    只做 SUM，因为它是运价单里唯一高频的公式；其它公式（VLOOKUP 跨表）
    重算成本高且容易误报，留 pending 让人看。
    """
    import re as _re

    sum_re = _re.compile(r"^=\s*SUM\(\s*([A-Z]+)(\d+)\s*:\s*([A-Z]+)(\d+)\s*\)$", _re.IGNORECASE)
    for r in range(1, grid.max_row + 1):
        for c in range(1, grid.max_col + 1):
            cell = grid.cell(r, c)
            if cell is None or not cell.formula:
                continue
            if cell.value is None and cell.cached is None:
                issues.append(Issue(level="warn", code="formula_unresolved",
                                    message=f"公式无法重算且无缓存值：{cell.formula}",
                                    cell=cell.coord))
            m = sum_re.match(cell.formula.strip())
            if not m or m.group(1).upper() != m.group(3).upper():
                issues.append(Issue(level="warn", code="formula_not_checked",
                                    message=f"公式未自动校验：{cell.formula}", cell=cell.coord))
                continue
            col_letter = m.group(1)
            r1, r2 = int(m.group(2)), int(m.group(4))
            from openpyxl.utils import column_index_from_string

            ci = column_index_from_string(col_letter)
            total = sum(
                to_float(grid.value(rr, ci)) or 0.0 for rr in range(r1, r2 + 1)
            )
            cached = to_float(cell.cached)
            if cached is not None and abs(total - cached) > 0.01:
                issues.append(Issue(
                    level="error", code="formula_cache_mismatch",
                    message=f"{cell.coord} 缓存值 {cached} 与明细重算 {round(total, 2)} 不一致",
                    cell=cell.coord,
                ))
