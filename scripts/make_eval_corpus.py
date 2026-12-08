"""造检索评测语料 + golden set（可复现，固定种子，不调任何模型）。

为什么要单独造语料：
  仓库里的 _samples 只有 6 份文档 / 29 个切片，Recall@6 想不高都难（6/29 = 21% 的库），
  这种规模下算出来的召回率没有说服力。评测语料要**足够大 + 有干扰项**才谈得上指标。

设计要点：
  1. 价格跨文档**故意撞号**（同一个 2350 会出现在不同船司/不同航线上），
     所以「数字命中」不足以判对，必须同时定位到正确的那份文档和航线——这才测到检索本身。
  2. 每个 (船司, 航线, 期间) 的价格唯一，问题里带期间，答案因此唯一。
  3. 三种题型分开统计：编号型（照抄数字）、语义型（换说法，中文船司名/港口别名）、
     多跳型（要两份文档同时进 top-k）。
  4. 覆盖三种入站通道：xlsx（表格结构化）、pdf（文本层表格）、md/csv（纯文本切片）。

产物：
  _eval/corpus/<部门>/<文件名>     语料文件
  _eval/golden.json                标注集（问题 + 期望文档 + 必须出现的锚点）

用法：
  python scripts/make_eval_corpus.py          # 重新生成（会清空 _eval/corpus）
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL = ROOT / "_eval"
CORPUS = EVAL / "corpus"
sys.stdout.reconfigure(encoding="utf-8")

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

SOFFICE = r"C:\Program Files\LibreOffice\program\soffice.exe"

CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)

# ── 领域数据 ────────────────────────────────────────────────
CARRIERS = [
    ("MAERSK", "马士基"),
    ("COSCO", "中远海控"),
    ("ONE", "海洋网联"),
    ("EVERGREEN", "长荣海运"),
    ("OOCL", "东方海外"),
    ("CMA", "达飞轮船"),
]

LANES = [
    ("上海", "洛杉矶", "美西", "Los Angeles"),
    ("上海", "长滩", "美西", "Long Beach"),
    ("宁波", "洛杉矶", "美西", "Los Angeles"),
    ("宁波", "纽约", "美东", "New York"),
    ("深圳", "汉堡", "欧线", "Hamburg"),
    ("上海", "鹿特丹", "欧线", "Rotterdam"),
]

PERIODS = [
    ("2026-01", "2026年1月", "2026-01-01", "2026-02-15"),
    ("2026-02", "2026年2月", "2026-02-01", "2026-03-31"),
]

# 20GP 基准价池：池子小 + 取模错位 → 不同文档之间必然撞号（故意的干扰项）
POOL_20 = [1850, 1790, 1980, 2100, 1950, 1880, 2200, 2050, 1920, 2150, 2000, 2060]
D_40GP, D_40HQ = 450, 500

SUPPLIERS = [
    ("某运维服务有限公司", 128400, 6, "验收后 30 日内付清", "延期每日千分之三", 12),
    ("华东仓储物流有限公司", 268000, 9, "月结，次月 15 日", "延期每日千分之五", 24),
    ("杭州云算科技有限公司", 96000, 6, "预付 30%，验收后付尾款", "延期每日千分之二", 12),
    ("深圳智造设备有限公司", 415000, 13, "到货验收后 45 日", "延期每日千分之一", 18),
    ("北京数安咨询有限公司", 52000, 3, "一次性付清", "延期每日千分之三", 6),
    ("广州港通报关服务有限公司", 73400, 6, "月结 30 日", "延期每日千分之四", 12),
    ("苏州精密模具制造厂", 189600, 13, "预付 50%，余款发货前", "延期每日千分之二", 9),
    ("天津远洋船务代理有限公司", 158300, 9, "月结，次月 10 日", "延期每日千分之三", 24),
]


def _style(ws, rng: str) -> None:
    for row in ws[rng]:
        for cell in row:
            cell.alignment = CENTER


def rate_rows(carrier_idx: int, period_idx: int) -> list[dict]:
    """某一 (船司, 期间) 的 3 条运价记录。价格只由下标决定 → 完全可复现。"""
    carrier, _ = CARRIERS[carrier_idx]
    _, _, vfrom, vto = PERIODS[period_idx]
    picks = [
        (carrier_idx + period_idx) % len(LANES),
        (carrier_idx + period_idx + 2) % len(LANES),
        (carrier_idx + 2 * period_idx + 4) % len(LANES),
    ]
    rows = []
    for r, lane_idx in enumerate(picks):
        origin, dest, region, _en = LANES[lane_idx]
        p20 = POOL_20[(carrier_idx * 5 + period_idx * 3 + r * 7) % len(POOL_20)]
        rows.append(
            {
                "origin": origin,
                "dest": dest,
                "region": region,
                "carrier": carrier,
                "p20": p20,
                "p40gp": p20 + D_40GP,
                "p40hq": p20 + D_40HQ,
                "valid_from": vfrom,
                "valid_to": vto,
            }
        )
    return rows


def build_rate_xlsx(path: Path, carrier_idx: int, period_idx: int) -> list[dict]:
    carrier, _ = CARRIERS[carrier_idx]
    _, cn, vfrom, vto = PERIODS[period_idx]
    rows = rate_rows(carrier_idx, period_idx)

    wb = Workbook()
    ws = wb.active
    ws.title = "运价"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    ws["A1"] = f"{carrier} {cn}出口运价（USD）"
    ws.merge_cells("A1:H1")
    ws["A1"].font = Font(bold=True, size=13)

    headers = ["起运港", "目的港", "船司", "20GP", "40GP", "40HQ", "生效", "失效"]
    for col, text in zip("ABCDEFGH", headers):
        ws[f"{col}2"] = text
        ws[f"{col}2"].font = Font(bold=True)

    for i, r in enumerate(rows, start=3):
        for col, val in zip(
            "ABCDEFGH",
            [r["origin"], r["dest"], r["carrier"], r["p20"], r["p40gp"], r["p40hq"], vfrom, vto],
        ):
            ws[f"{col}{i}"] = val

    ws[f"A{3 + len(rows)}"] = f"备注：以上为海运普货价，{carrier} {cn}生效，危险品另加 300/柜。"
    for col, w in zip("ABCDEFGH", [10, 12, 12, 10, 10, 10, 12, 12]):
        ws.column_dimensions[col].width = w
    _style(ws, f"A1:H{3 + len(rows)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return rows


def build_contract_md(path: Path, idx: int) -> dict:
    name, amount, tax, pay, penalty, months = SUPPLIERS[idx]
    sign = f"2026-0{1 + idx % 9}-1{idx % 9}"
    body = f"""# {name} 采购合同

## 一、合同主体

- 甲方：某集团有限公司
- 乙方：{name}
- 签订日期：{sign}

## 二、标的与金额

合同金额：{amount} 元，增值税税率 {tax}%。

## 三、付款与违约

- 付款方式：{pay}
- 违约条款：{penalty}
- 履约期限：{months} 个月

## 四、其他

- 争议解决：提交甲方所在地仲裁委员会
- 未尽事宜另行签订补充协议
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return {
        "supplier": name,
        "amount": amount,
        "tax": tax,
        "pay": pay,
        "penalty": penalty,
        "months": months,
    }


POLICIES = [
    (
        "差旅费用标准.md",
        "差旅费用标准",
        [
            ("住宿标准", "一线城市 450 元/晚，二线城市 350 元/晚，其他城市 280 元/晚"),
            ("交通标准", "高铁二等座，飞机经济舱，市内交通实报实销"),
            ("补贴标准", "出差补贴 80 元/天，含餐费与杂费"),
        ],
    ),
    (
        "报销管理制度.md",
        "报销管理制度",
        [
            ("单据要求", "发票抬头必须为公司全称，单张超过 5000 元需附合同"),
            ("时效要求", "费用发生后 60 日内提交报销，逾期不予受理"),
            ("审批流程", "部门负责人 → 财务复核 → 总经理审批，三级"),
        ],
    ),
    (
        "采购流程规范.md",
        "采购流程规范",
        [
            ("比价要求", "单笔超过 50000 元必须取得三家以上供应商报价"),
            ("招标门槛", "单笔超过 300000 元必须走公开招标"),
            ("合同签署", "合同金额 10 万元以上须经法务审核"),
        ],
    ),
    (
        "数据权限分级.md",
        "数据权限分级",
        [
            ("公开级", "1 级，全公司可见，如制度公告"),
            ("部门级", "2 级，仅本部门可见，如运价与合同"),
            ("个人级", "3 级，仅上传者可见，如草稿与内部询价"),
        ],
    ),
    (
        "保密与安全要求.md",
        "保密与安全要求",
        [
            ("数据外发", "客户名单与运价数据禁止外发，违者按泄密处理"),
            ("账号管理", "账号不得共享，离职当日禁用，密码 90 天更换"),
        ],
    ),
]


def build_policy_md(path: Path, idx: int) -> dict:
    _filename, title, sections = POLICIES[idx]
    lines = [f"# {title}", ""]
    for head, text in sections:
        lines += [f"## {head}", "", text, ""]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return {"title": title, "sections": sections}


def build_ledger_csv(path: Path, idx: int) -> None:
    head = "合同编号,供应商,合同金额,税率,付款方式,签订日期\n"
    rows = []
    for i in range(40):
        name, amount, tax, pay, _penalty, _m = SUPPLIERS[(i + idx) % len(SUPPLIERS)]
        rows.append(f"HT-2026-{idx}{i:03d},{name},{amount + i * 1000},{tax}%,{pay},2026-0{1 + i % 9}-15")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(head + "\n".join(rows) + "\n", encoding="utf-8")


def to_pdf(xlsx: Path, outdir: Path) -> Path | None:
    if not Path(SOFFICE).exists():
        return None
    try:
        subprocess.run(
            [SOFFICE, "--headless", "--convert-to", "pdf", "--outdir", str(outdir), str(xlsx)],
            check=True,
            capture_output=True,
            timeout=180,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    pdf = outdir / (xlsx.stem + ".pdf")
    return pdf if pdf.exists() else None


# ── golden set ──────────────────────────────────────────────
def build_golden(docs: list[dict]) -> list[dict]:
    questions: list[dict] = []

    def add(
        qtype: str, question: str, expected: list[dict], note: str = "", reference: str = ""
    ) -> None:
        questions.append(
            {
                "id": f"q{len(questions) + 1:03d}",
                "type": qtype,
                "question": question,
                "expected": expected,
                **({"note": note} if note else {}),
                # reference：供 ragas 的 context_recall/context_precision 做判断基准，
                # 规则生成、不调模型，所以同样是可复现的
                **({"reference": reference} if reference else {}),
            }
        )

    # 同一份数据同时存在 xlsx 与导出的 pdf 时，两者算「同一来源组」：
    # 命中任意一种格式都算对，避免同一答案被当成两次独立机会（会把召回率虚高）。
    rate_docs = [d for d in docs if d["kind"] == "rate" and not d.get("duplicate")]
    contract_docs = [d for d in docs if d["kind"] == "contract"]
    policy_docs = [d for d in docs if d["kind"] == "policy"]

    # 1) 编号型 —— 照抄数字，答案唯一
    for d in rate_docs:
        cn_period = PERIODS[d["period_idx"]][1]
        for row in d["rows"]:
            add(
                "numbered",
                f"{cn_period}，{row['carrier']} 从{row['origin']}到{row['dest']}的 40HQ 报价是多少美元？",
                [{"group": d["group"], "must_contain": ["40HQ", str(row["p40hq"])]}],
                f"{d['filename']} 第{row['origin']}-{row['dest']}行",
                reference=f"{row['origin']} 到 {row['dest']} 的 40HQ 报价为 {row['p40hq']} USD"
                f"（有效期 {row['valid_from']} 至 {row['valid_to']}）",
            )
    for d in contract_docs:
        c = d["contract"]
        add(
            "numbered",
            f"{c['supplier']} 的合同金额是多少元？",
            [{"group": d["group"], "must_contain": [str(c["amount"])]}],
            reference=f"合同金额为 {c['amount']} 元",
        )
        add(
            "numbered",
            f"{c['supplier']} 这份合同的增值税税率是多少？",
            [{"group": d["group"], "must_contain": [f"{c['tax']}%"]}],
            reference=f"增值税税率为 {c['tax']}%",
        )
    for d in policy_docs:
        title = d["policy"]["title"]
        for head, text in d["policy"]["sections"]:
            # 取政策里最具体的一个数字锚点（如 450 元/晚、60 日、300000 元）
            import re

            m = re.search(r"\d{2,}", text)
            if not m:
                continue
            add(
                "numbered",
                f"{title}里关于「{head}」是怎么规定的？",
                [{"group": d["group"], "must_contain": [m.group(0)]}],
                text,
                reference=text,
            )
            break  # 每份制度取 1 条，避免同类问题过多

    # 2) 语义型 —— 换说法（中文船司名 / 港口英文名 / 箱型口语），不出现原表头词
    semantic_tpl = [
        "{period}，{carrier_cn}这条从{origin}走{dest_en}的线，四十尺高柜报多少美金？",
        "{period}出运，{carrier_cn}承运，{origin}到{dest_cn}，大柜（40尺高柜）什么价？",
        "{carrier}（{carrier_cn}）{period} {origin}—{dest_en} 航线，40 尺高柜的美元运价是多少？",
    ]
    si = 0
    for d in rate_docs:
        if d["kind"] != "rate":
            continue
        carrier_cn = next(cn for en, cn in CARRIERS if en == d["rows"][0]["carrier"])
        cn_period = PERIODS[d["period_idx"]][1]
        for row in d["rows"]:
            tpl = semantic_tpl[si % len(semantic_tpl)]
            si += 1
            dest_en = next(en for o, dd, r, en in LANES if o == row["origin"] and dd == row["dest"])
            add(
                "semantic",
                tpl.format(
                    period=cn_period,
                    carrier=row["carrier"],
                    carrier_cn=carrier_cn,
                    origin=row["origin"],
                    dest_cn=row["dest"],
                    dest_en=dest_en,
                ),
                [{"group": d["group"], "must_contain": [str(row["p40hq"])]}],
                reference=f"{row['origin']} 到 {row['dest']} 的 40HQ 报价为 {row['p40hq']} USD",
            )

    # 3) 多跳型 —— 要两个「不同船司」的来源同时进 top-k（比价类）。
    #    只取价格不同的组合，否则「哪家便宜」没有唯一答案（同价时题面本身就是废题）。
    for p_idx in range(len(PERIODS)):
        cn_period = PERIODS[p_idx][1]
        docs_p = [d for d in rate_docs if d["period_idx"] == p_idx]
        for lane in LANES:
            origin, dest, _region, _en = lane
            offers: list[tuple[dict, dict]] = []
            for d in docs_p:
                for row in d["rows"]:
                    if (row["origin"], row["dest"]) == (origin, dest):
                        offers.append((d, row))
            offers.sort(key=lambda x: x[1]["p40hq"])
            # 取 (最便宜, 次便宜) 与 (最便宜, 最贵) 两组，价格必须真的不等
            pairs = []
            if len(offers) >= 2:
                pairs.append((offers[0], offers[1]))
            if len(offers) >= 3 and offers[-1][1]["p40hq"] != offers[0][1]["p40hq"]:
                pairs.append((offers[0], offers[-1]))
            for (da, ra), (db, rb) in pairs:
                if ra["p40hq"] == rb["p40hq"]:
                    continue
                diff = abs(ra["p40hq"] - rb["p40hq"])
                add(
                    "multihop",
                    f"{cn_period}，{ra['carrier']} 和 {rb['carrier']} 在{origin}到{dest}航线上，"
                    f"40HQ 哪家更便宜？相差多少？",
                    [
                        {"group": da["group"], "must_contain": [str(ra["p40hq"])]},
                        {"group": db["group"], "must_contain": [str(rb["p40hq"])]},
                    ],
                    f"{ra['carrier']} {ra['p40hq']} vs {rb['carrier']} {rb['p40hq']}",
                    reference=f"{ra['carrier']} 40HQ {ra['p40hq']} USD，"
                    f"{rb['carrier']} 40HQ {rb['p40hq']} USD，"
                    f"{ra['carrier']} 更便宜，相差 {diff} USD",
                )

    return questions


def main() -> None:
    if CORPUS.exists():
        shutil.rmtree(CORPUS)
    docs: list[dict] = []

    # ── xlsx 运价单：6 船司 × 2 期间 = 12 份（其中 3 份额外导一份 PDF）──
    for ci in range(len(CARRIERS)):
        for pi in range(len(PERIODS)):
            name = f"{CARRIERS[ci][0]}-{PERIODS[pi][0]}-运价.xlsx"
            path = CORPUS / "海运部" / name
            rows = build_rate_xlsx(path, ci, pi)
            docs.append(
                {
                    "filename": name,
                    "path": str(path),
                    "department": "海运部",
                    "kind": "rate",
                    "group": f"rate-{CARRIERS[ci][0]}-{PERIODS[pi][0]}",
                    "carrier_idx": ci,
                    "period_idx": pi,
                    "rows": rows,
                }
            )

    pdf_count = 0
    for ci in range(0, 6, 2):  # MAERSK / ONE / OOCL 三份导 PDF
        xlsx = CORPUS / "海运部" / f"{CARRIERS[ci][0]}-{PERIODS[0][0]}-运价.xlsx"
        pdf = to_pdf(xlsx, CORPUS / "海运部")
        if pdf is None:
            print(f"  ! 跳过 PDF 导出（LibreOffice 不可用）：{xlsx.name}")
            continue
        pdf_count += 1
        docs.append(
            {
                "filename": pdf.name,
                "path": str(pdf),
                "department": "海运部",
                "kind": "rate",
                "group": f"rate-{CARRIERS[ci][0]}-{PERIODS[0][0]}",
                "duplicate": True,  # 同一份数据的 PDF 版，标注不以它为期望来源
                "carrier_idx": ci,
                "period_idx": 0,
                "rows": rate_rows(ci, 0),
            }
        )
    print(f"  PDF 运价单：{pdf_count} 份")

    # ── 合同 md ──
    for i in range(len(SUPPLIERS)):
        name = f"采购合同-{SUPPLIERS[i][0]}.md"
        path = CORPUS / "采购部" / name
        contract = build_contract_md(path, i)
        docs.append(
            {
                "filename": name,
                "path": str(path),
                "department": "采购部",
                "kind": "contract",
                "group": name,
                "contract": contract,
            }
        )

    # ── 制度 md ──
    for i in range(len(POLICIES)):
        filename, _title, _ = POLICIES[i]
        path = CORPUS / "综合部" / filename
        policy = build_policy_md(path, i)
        docs.append(
            {
                "filename": filename,
                "path": str(path),
                "department": "综合部",
                "kind": "policy",
                "group": filename,
                "policy": policy,
            }
        )

    # ── 长表 csv ──
    for i in range(2):
        name = f"合同台账-{i + 1}.csv"
        path = CORPUS / "采购部" / name
        build_ledger_csv(path, i + 1)
        docs.append(
            {
                "filename": name,
                "path": str(path),
                "department": "采购部",
                "kind": "ledger",
                "group": name,
            }
        )

    questions = build_golden(docs)
    golden = {
        "version": 1,
        "note": "合成语料 + 规则标注；价格跨文档故意撞号，用于检验检索是否定位到正确文档与航线",
        "docs": [{k: v for k, v in d.items() if k != "rows"} for d in docs],
        "questions": questions,
    }
    EVAL.mkdir(parents=True, exist_ok=True)
    (EVAL / "golden.json").write_text(
        json.dumps(golden, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    by_type: dict[str, int] = {}
    for q in questions:
        by_type[q["type"]] = by_type.get(q["type"], 0) + 1
    print(f"语料 {len(docs)} 份 → {CORPUS}")
    print(f"标注 {len(questions)} 题 → {EVAL / 'golden.json'}")
    for k, v in by_type.items():
        print(f"  {k:9s} {v}")


if __name__ == "__main__":
    main()
