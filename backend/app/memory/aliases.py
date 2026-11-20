"""属性值的同义词与规范化。

要解决的问题：同一个意思有很多说法（"轻松" / "慢节奏" / "relaxed"），而记忆里只存
其中一种。没有这层映射，两种后果都会发生：

* 检索侧：用户说"这次想轻松点"，记录里写的是 `relaxed`，BM25 一个词都对不上；
* 写入侧：同一个意思存成两条记录，检索时被判成"需要澄清的冲突"，把语义问题推给用户。

设计原则：**只做有据可查的等价改写，不做语义猜测**。映射表是代码里的白名单，新增
同义词需要显式提交，不能靠模型即兴判断——否则"记忆为什么命中"就无法解释与复现。
包含否定词的说法（"不坐飞机"）只做精确匹配，避免"飞机"子串把否定句归一到相反语义。
"""

from __future__ import annotations

from typing import Final

# 展示用标签：键是记忆属性名，值是给用户看的名字。
LABELS: Final[dict[str, str]] = {
    "pace": "节奏",
    "interest": "兴趣",
    "hotel_area": "住宿区域",
    "transport": "交通",
    "diet": "饮食",
    "mobility": "行动便利",
    "accessibility": "无障碍",
}

# 每个属性下：规范值 -> 允许的等义说法。
# 规范值本身使用英文标识，便于跨语言复用；中文说法只作为输入别名。
VALUE_ALIASES: Final[dict[str, dict[str, tuple[str, ...]]]] = {
    "pace": {
        "relaxed": ("轻松", "轻松节奏", "慢节奏", "悠闲", "不赶", "躺平"),
        "balanced": ("适中", "适中节奏", "均衡", "正常节奏"),
        "intensive": ("紧凑", "紧凑节奏", "高强度", "特种兵", "多打卡"),
    },
    "transport": {
        "train": ("高铁", "动车", "火车", "坐火车", "只坐高铁", "只坐火车", "不坐飞机"),
        "flight": ("飞机", "航班", "坐飞机", "只坐飞机"),
        "direct": ("直飞", "直达", "不中转", "不要中转", "不换乘"),
    },
    "interest": {
        "museum": ("博物馆", "展馆", "美术馆"),
        "nature": ("自然景观", "自然", "公园", "风景"),
        "food": ("美食", "小吃", "吃"),
        "history": ("历史", "古迹", "人文"),
    },
    "mobility": {
        "limited_walking": ("少走路", "不想走太多", "少步行", "减少步行", "避免楼梯", "腿脚不便"),
    },
    "diet": {
        "vegetarian": ("素食", "吃素"),
        "no_spicy": ("不吃辣", "清淡", "不能吃辣"),
    },
}

# 出现这些词说明句子在表达否定/排除，不应参与"包含式"别名归一。
_NEGATIONS: Final[tuple[str, ...]] = ("不", "别", "勿", "免", "无")


def _contains_negation(text: str) -> bool:
    return any(marker in text for marker in _NEGATIONS)


def canonical_value(key: str, value: str) -> str:
    """把属性值归一到规范写法；无法确定等价时原样返回（casefold 后）。

    先做精确匹配（含否定式别名，例如"不坐飞机" -> train），再做"无否定的包含匹配"，
    最后退回原文。这个顺序保证"不坐飞机"不会被"飞机"这条别名抢走。
    """
    text = (value or "").strip().casefold()
    if not text:
        return ""
    mapping = VALUE_ALIASES.get(key) or {}
    for canonical, aliases in mapping.items():
        if text == canonical or text in aliases:
            return canonical
    if _contains_negation(text):
        return text
    for canonical, aliases in mapping.items():
        for alias in aliases:
            if _contains_negation(alias):
                continue
            if alias and alias in text:
                return canonical
    return text


def alias_tokens(key: str, value: str) -> list[str]:
    """返回一个值的全部等义写法，用于让 BM25 在"说法不同"时也能命中。"""
    canonical = canonical_value(key, value)
    mapping = VALUE_ALIASES.get(key) or {}
    aliases = mapping.get(canonical, ())
    return [canonical, *aliases]


def query_expansion(text: str) -> list[str]:
    """把查询里的同义说法展开成规范值 + 全部别名，供召回侧使用。

    只扩展"查询"，不改写"记录"：记录仍按用户保存的原文展示，保证可解释。
    """
    lowered = (text or "").casefold()
    if not lowered:
        return []
    extra: list[str] = []
    for mapping in VALUE_ALIASES.values():
        for canonical, aliases in mapping.items():
            if canonical in lowered or any(alias in lowered for alias in aliases):
                extra.append(canonical)
                extra.extend(aliases)
    return extra
