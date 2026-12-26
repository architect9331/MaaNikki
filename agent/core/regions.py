"""Single source of truth for map/region names and map-mismatch classification."""
from __future__ import annotations

# Independent single-header maps (distinct from Miraland & Home).
FIXED_MAP_HEADERS: dict[str, str] = {
    "星海": "starsea",
    "万相境": "wanxiang",
    "丹青屿": "danqing",
    "无忧岛": "serenity",
    "花焰群岛": "firework",
}

# First child region shown when expanding a province in the big-map region dropdown.
PROVINCE_FIRST_REGION: dict[str, str] = {
    "心愿原野": "纪念山地",
    "伊赞之土": "巨木之森",
    "西西亚": "西西亚城",
}

# Canonical region lists per map ID (merged superset of map_mask & navigation/teleport).
MIRALAND_REGIONS: tuple[str, ...] = (
    "奇迹大陆", "心愿原野", "伊赞之土", "纪念山地", "花愿镇", "微风绿野",
    "小石树田村", "石树田无人区", "祈愿树林", "巨木之森", "伊地峡谷",
    "埋骨地", "磐城", "蜗牛城", "蜗牛城壳顶", "菇菇聚落", "母菇林地",
    "壳壳岛", "巨藤林地", "巨兽堡垒", "遗忘旧街", "叶子河", "陶罐村",
    "巨人墓园", "安眠之林", "古木荫地", "巨森码头", "帕克亚湖心岛",
    "巨兽观测点", "岩村遗址", "巨人哨所遗址", "蜗牛农场", "蜗牛城瀑布",
    "西西亚", "西西亚城", "茜尔梅斯", "浊息之沼",
    "珀索德菈湾", "瓦芙洛尔村", "白日梦艺术之家", "女王十字中央车站",
    "西西亚艺术学院", "瑟薇兰庭园", "柯尔蒂河", "勒芙莱艺术博物馆",
    "复调环岛", "艾图瓦勒街区", "银岸沙滩", "瑟希莉尔广场", "乐佳朵街区",
    "佩黎赫步行街", "爱可拉音乐厅", "蒙克莱坡地", "萨凡特广场", "瑰庭南岸",
    "丽维埃拉街", "里耶颂大桥", "阿蕾格斯岛", "右岸蓝调街区", "蒂多尼村",
    "迷岸雾林", "浊息之沼观测站", "浊息之沼晶石矿洞", "迷失之冠", "晦水浅泽",
    "表达之冠", "创想之地", "神思博艺馆", "颂歌圣厅废墟", "旧轨安睡地",
    "原质炼金工坊", "溯生炼金院", "露珀之家", "创造之冠", "淬心试炼台",
    "美学之树", "澄净之冠", "生机温室", "静祷麦丘", "拾星滩", "瓦蕾尔大酒店",
    "启思广场", "甘露苗圃", "圣律之冠", "坠星之地", "残光之冠", "灰幕庄园",
)

WANXIANG_REGIONS: tuple[str, ...] = (
    "万相境", "彩靥城", "彩靥城集市", "九华监", "彩靥城近郊", "迷花甸",
    "悲木空鸣地", "深谷幽泉", "万乐之飨", "彩乐轩", "忘忧楼", "连廊水榭",
    "九华阙",
)

# Maps supported by the Pear-Pal exploration map-mask overlay.
OVERLAY_MAP_REGIONS: dict[str, tuple[str, ...]] = {
    "miraland": MIRALAND_REGIONS,
    "wanxiang": WANXIANG_REGIONS,
    "firework": ("花焰群岛",),
    "serenity": ("无忧岛",),
    "danqing": ("丹青屿",),
}

# All world maps (including Star Sea, which has no Pear-Pal overlay mask).
ALL_MAP_REGIONS: dict[str, tuple[str, ...]] = {
    **OVERLAY_MAP_REGIONS,
    "starsea": ("星海",),
}

# Complete set of known non-Home region headers (used when custom Home name OCR is empty).
KNOWN_NON_HOME_REGIONS: frozenset[str] = frozenset(
    name for names in ALL_MAP_REGIONS.values() for name in names
)


def match_map_region(
    compact_text: str,
    *,
    regions: dict[str, tuple[str, ...]] = OVERLAY_MAP_REGIONS,
) -> str | None:
    """Identify the map ID matching an OCR region header string."""
    if not compact_text:
        return None
    for map_id, names in regions.items():
        if any(
            name in compact_text or (len(name) >= 4 and name[:3] in compact_text)
            for name in names
        ):
            return map_id
    return None


def is_known_non_home_region(name: str) -> bool:
    """Return True if ``name`` is a recognized non-Home world region."""
    return name in KNOWN_NON_HOME_REGIONS


def detect_map_mismatch(header: str, spec_id: str, spec_title: str) -> bool:
    """Return True when the observed big-map header contradicts the expected route map."""
    if not header:
        return False
    if header in FIXED_MAP_HEADERS and FIXED_MAP_HEADERS[header] != spec_id:
        return True
    if "家园" in header and spec_id != "home":
        return True
    if spec_id in FIXED_MAP_HEADERS.values() and len(header) >= 2 and spec_title not in header:
        return True
    if spec_id != "miraland" and any(name in header for name in MIRALAND_REGIONS):
        return True
    if spec_id == "home" and any(name in header for name in KNOWN_NON_HOME_REGIONS):
        return True
    return False
