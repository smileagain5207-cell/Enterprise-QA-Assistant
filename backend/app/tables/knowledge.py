"""运价领域的小词典：船司别名、常见港口、箱型与币种。

存在的理由：表里经常**没有**「船司」这一列——船司写在标题里（"COSCO 美线运价"）、
或者干脆只在文件名里（"马士基-2026年1月.xlsx"）。光靠列映射会漏掉，
必须回头从标题/文件名里认一次。港口同理（"上海"/"SHANGHAI"/"SHA" 是同一个地方）。
"""

from __future__ import annotations

import re

# 船司：标准名 → 别名（大小写不敏感匹配）
CARRIERS: dict[str, tuple[str, ...]] = {
    "MAERSK": ("maersk", "马士基", "msk"),
    "MSC": ("msc", "地中海航运", "mediterranean shipping"),
    "COSCO": ("cosco", "中远", "中远海运"),
    "CMA CGM": ("cma", "达飞", "cmacgm"),
    "HAPAG-LLOYD": ("hapag", "赫伯罗特", "hlc"),
    "ONE": ("one", "海洋网联"),
    "EVERGREEN": ("evergreen", "长荣"),
    "YANG MING": ("yangming", "阳明", "yml"),
    "OOCL": ("oocl", "东方海外"),
    "HMM": ("hmm", "现代商船"),
    "ZIM": ("zim", "以星"),
    "PIL": ("pil", "太平船务"),
    "WAN HAI": ("wanhai", "万海"),
    "SITC": ("sitc", "海丰"),
    "MATSON": ("matson", "美森"),
}

# 常见港口：标准名 → 别名（含三字码与英文）
PORTS: dict[str, tuple[str, ...]] = {
    "上海": ("上海", "shanghai", "sha", "cnsgh"),
    "宁波": ("宁波", "ningbo", "ngb", "cnnbo"),
    "深圳": ("深圳", "shenzhen", "szx"),
    "盐田": ("盐田", "yantian", "ytn"),
    "蛇口": ("蛇口", "shekou"),
    "青岛": ("青岛", "qingdao", "tao"),
    "天津": ("天津", "tianjin", "tsn"),
    "厦门": ("厦门", "xiamen", "xmn"),
    "香港": ("香港", "hong kong", "hkg"),
    "洛杉矶": ("洛杉矶", "los angeles", "lax", "uslax"),
    "长滩": ("长滩", "long beach", "lgb"),
    "奥克兰": ("奥克兰", "oakland", "oak"),
    "西雅图": ("西雅图", "seattle", "sea"),
    "纽约": ("纽约", "new york", "nyc"),
    "汉堡": ("汉堡", "hamburg", "ham"),
    "鹿特丹": ("鹿特丹", "rotterdam", "rtm"),
    "安特卫普": ("安特卫普", "antwerp", "anr"),
    "新加坡": ("新加坡", "singapore", "sin"),
    "釜山": ("釜山", "busan", "pus"),
}

_CJK = re.compile(r"[\u4e00-\u9fff]")


def match_carrier(*texts: str | None) -> str | None:
    """从任意文本（标题/文件名/sheet 名）里认出船司，返回标准名。"""
    for text in texts:
        if not text:
            continue
        lowered = text.lower()
        for std, aliases in CARRIERS.items():
            for alias in aliases:
                if alias in lowered:
                    # 英文短别名（one/zim/pil/msc）容易误命中，要求词边界
                    if not _CJK.search(alias) and len(alias) <= 4:
                        if not re.search(rf"(?<![a-z]){re.escape(alias)}(?![a-z])", lowered):
                            continue
                    return std
    return None


def normalize_port(value: str) -> str | None:
    """港口别名归一（"SHANGHAI"/"SHA" → "上海"）。认不出返回 None，不瞎猜。"""
    if not value:
        return None
    lowered = value.strip().lower()
    for std, aliases in PORTS.items():
        if lowered == std.lower() or lowered in aliases:
            return std
    for std, aliases in PORTS.items():
        for alias in aliases:
            if len(alias) >= 4 and alias in lowered:
                return std
    return None
