"""列角色识别：把表头文字映射到运价领域的固定字段。

取舍：优先用规则和词典（快、可解释、零成本），只在规则判不出来时才把
「这一列到底是什么」交给模型裁决（见 mapping_llm.py 的接入点）。
真实业务里 80% 的表头是那几十个词的各种变体，规则覆盖得住。
"""

from __future__ import annotations

import re

from .model import ColumnHeader

# 角色 → 关键词（小写比较）。顺序有意义：先匹配更具体的角色。
ROLE_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("origin", ("起运港", "装货港", "起运地", "起运", "出发港", "pol", "origin", "from")),
    ("dest", ("目的港", "卸货港", "到达港", "目的地", "目的", "pod", "destination", "dest", "to")),
    ("carrier", ("船司", "船公司", "船东", "承运人", "carrier", "vessel", "line")),
    ("route", ("航线", "route", "service", "lane")),
    ("currency", ("币种", "币别", "currency", "ccy")),
    ("valid_from", ("生效", "开始", "起", "valid from", "effective", "start")),
    ("valid_to", ("失效", "截止", "结束", "到期", "valid to", "expiry", "end")),
    ("validity", ("有效期", "validity", "valid", "时段")),
    ("surcharge_name", ("附加费", "费用项", "charge", "surcharge", "fee")),
    ("remark", ("备注", "说明", "注释", "remark", "note")),
    ("container_type", ("箱型", "柜型", "container", "size", "type")),
    ("price", ("价格", "运价", "单价", "金额", "price", "amount", "rate")),
]

# 箱型归一化：业务里 20GP/20'GP/20尺普柜 都是同一个东西
BOX_ALIASES = {
    "20": "20GP", "20gp": "20GP", "20'": "20GP", "20尺": "20GP", "20尺普柜": "20GP", "20dc": "20GP",
    "40": "40GP", "40gp": "40GP", "40'": "40GP", "40尺": "40GP", "40尺普柜": "40GP", "40dc": "40GP",
    "40hq": "40HQ", "40hc": "40HQ", "40高": "40HQ", "40高柜": "40HQ", "40hq/hc": "40HQ",
    "45hq": "45HQ", "45": "45HQ",
    "20rf": "20RF", "40rf": "40RF", "20ot": "20OT", "40ot": "40OT", "20fr": "20FR", "40fr": "40FR",
}
BOX_RE = re.compile(r"^(20|40|45)\s*(GP|HQ|HC|RF|OT|FR|DC|'|\")?$", re.IGNORECASE)


def normalize_box(label: str) -> str | None:
    """表头 → 标准箱型；不是箱型返回 None。

    先洗一道：去掉空格与引号，因为业务写法五花八门——20'GP / 20"GP / 20 GP。
    """
    text = label.strip().lower().replace(" ", "").replace("'", "").replace('"', "").replace("尺", "")
    text = text.replace("普柜", "gp").replace("高柜", "hq")
    if text in BOX_ALIASES:
        return BOX_ALIASES[text]
    m = BOX_RE.match(text)
    if not m:
        return None
    size = m.group(1)
    kind = (m.group(2) or "GP").upper()
    if kind in ("'", '"', "DC"):
        kind = "GP"
    if kind == "HC":
        kind = "HQ"
    return f"{size}{kind}"


def detect_currency(text: str) -> str | None:
    upper = text.upper()
    if "USD" in upper or "美元" in text or "$" in text:
        return "USD"
    if "CNY" in upper or "RMB" in upper or "人民币" in text or "元" in text:
        return "CNY"
    if "EUR" in upper or "欧元" in text:
        return "EUR"
    return None


def map_columns(headers: list[ColumnHeader]) -> tuple[dict[str, int], dict[str, str], list[ColumnHeader]]:
    """返回 (角色→列号, 箱型→列号, 未识别的列)。

    同一角色命中多列时只取第一列（例如「生效」和「开始日期」并存），
    并把其余列记进 unresolved 由校验层提示。
    """
    roles: dict[str, int] = {}
    boxes: dict[str, int] = {}
    unresolved: list[ColumnHeader] = []

    for h in headers:
        leaf = h.leaf.strip()
        box = normalize_box(leaf)
        if box:
            boxes.setdefault(box, h.col)
            continue
        lowered = leaf.lower()
        matched = None
        for role, words in ROLE_KEYWORDS:
            if any(w in lowered for w in words):
                matched = role
                break
        if matched:
            roles.setdefault(matched, h.col)
        else:
            # 父级里可能藏着线索（"箱型价格（USD）/20GP" 已被箱型吃掉，
            # 这里处理 "海运费/USD" 这类）
            parents_text = " ".join(h.parents).lower()
            for role, words in ROLE_KEYWORDS:
                if any(w in parents_text for w in words):
                    matched = role
                    break
            if matched:
                roles.setdefault(matched, h.col)
            else:
                unresolved.append(h)
    return roles, boxes, unresolved
