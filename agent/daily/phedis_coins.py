"""菲狄斯金币任务：金灯、水池钓鱼、托佩商店、家园出售，可各自独立运行。"""
from __future__ import annotations

import math
from typing import NamedTuple

from navigation.models import NavigationError
from .route_studio import UserRouteRun
from .route_test import read_test_document, test_document
from .runtime import RESOURCE, parameters


# Each purchase brings the next available item into the top-left slot.
FIRST_SLOT = (746, 226)
SOLD_OUT = "^已?售罄$"


class Stock(NamedTuple):
    sold_out: bool
    balance: int
    price: int


# 进店 F：脚本里 6 次，3 组「连按 2 次」，组内约 100ms、组间约 1 秒，按下 48~88ms。
SHOP_OPEN_GROUPS = 3
SHOP_OPEN_DOUBLE = 2
SHOP_F_DURATION = .06
SHOP_OPEN_INNER_GAP = .1
SHOP_OPEN_GROUP_GAP = 1.0
# 脚本在最后一次 F 后等 2.12 秒再点第一格商品。
SHOP_AFTER_OPEN = 2.12
# 点击卡片后右下详情面板的购买按钮，以及弹窗底部的购买按钮（1280x720）。
DETAIL_BUY = (1135, 666)
DIALOG_BUY = (750, 505)
# 相邻点击约 600ms；弹窗购买后隔 1328/1712ms 再在同一点一次才成交。
SHOP_CLICK_GAP = .6
BUY_CONFIRM_DELAY = 1.4
# 购买件数上限：录制脚本买了两件，但用户可设置件数，仍允许最多 20 件。
SHOP_MAX_BUY = 20
LAMP_CIRCLE_STEPS = 12
# 内置路线没写直径标记时，旧版路线仍用这个半径兜底。
FALLBACK_LAMP_RADIUS = 6
# 固定内置路线，无需用户在任务里选择。
BUILTIN_ROUTE = "phedis_coins"


class PhedisRouteRun(UserRouteRun):
    """用日常任务的标签运行用户录制的路线。"""

    def __init__(self, context, label):
        super().__init__(context)
        self.label = label


class PhedisCoins:
    ENTRY = "MaaNikki_PhedisCoins"

    def __init__(self, runtime):
        self.rt = runtime

    def run(self):
        phase = self._phase()
        # 旧版本的 sell / all_sell 只预览，不能让保存的配置升级后自动成交。
        submit = phase in ("sell_tumblers", "all_sell_tumblers")
        home = submit or phase in ("sell", "all_sell")
        if phase in ("all_sell", "all_sell_tumblers"):
            phase = "all"
        results = []
        if phase in ("lamp", "collect", "all") and not self.rt.stopped:
            results.append(self._lamp())
        if phase in ("fishing", "collect", "all") and not self.rt.stopped:
            results.append(self._fishing())
        spend_ok = None
        if phase in ("spend", "all") and not self.rt.stopped:
            spend_ok = self._spend()
            results.append(spend_ok)
        if home and not self.rt.stopped:
            if spend_ok is False:
                self.rt.log("托佩商店阶段未完成，跳过家园出售。")
                return False
            from .phedis_sell import TumblerSale
            results.append(TumblerSale(self.rt).run(submit=submit))
        return bool(results) and all(results)

    def _phase(self):
        raw = parameters(self.rt.context, "MaaNikki_Phedis_Phase").get("value", "collect")
        value = str(raw or "").strip().lower()
        # 旧版 both 和 all 都不包含实际出售。
        value = {"both": "all"}.get(value, value)
        phases = ("lamp", "fishing", "spend", "collect", "all", "sell", "all_sell",
                  "sell_tumblers", "all_sell_tumblers")
        return value if value in phases else "collect"

    def _number(self, node, default, minimum, maximum):
        raw = parameters(self.rt.context, node).get("value", default)
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            return default
        return max(minimum, min(maximum, value))

    def _run_route(self, label, phase=None):
        laps = self._number("MaaNikki_Phedis_LampLaps", 2, 0, 2)
        delay = self._number("MaaNikki_Phedis_LampDelay", 16, 0, 30)
        try:
            document = self._route_document(laps, FALLBACK_LAMP_RADIUS, delay, phase=phase)
            settings = {"route": BUILTIN_ROUTE, "mode": "full"}
            prepared = test_document(RESOURCE, settings, document=document)
            return bool(PhedisRouteRun(self.rt.context, label).run_single(settings, prepared=prepared))
        except (NavigationError, OSError, ValueError, KeyError, TypeError) as error:
            self.rt.log(f"{label}：{error}")
            return False

    @classmethod
    def _route_document(cls, laps, radius, delay, phase=None):
        """通过路线目录校验后只改写内存中的快照，避免临时文件及跨阶段执行。"""
        document = read_test_document(RESOURCE, {"route": BUILTIN_ROUTE})
        points = document.get("points") if isinstance(document, dict) else None
        if not isinstance(points, list):
            raise NavigationError("菲狄斯金币路线缺少点位。")
        for point in points:
            if not isinstance(point, dict):
                continue
            # F7 录的 collect 要先匹配“拾取”字样，金灯提示不一定有；改成一次 F。
            if point.get("action") == "collect":
                params = dict(point.get("params") or {})
                params.setdefault("key", "interact")
                params.setdefault("times", 1)
                point["action"] = "key"
                point["params"] = params
            # 金灯当天已领过金币时按 F 无反应：交互后等 2 秒仍显示“交互”字样，
            # 由 RouteActions 返回 done 提前结束金灯段，上层直接进入钓鱼阶段。
            if point.get("action") == "key" and point.get("params", {}).get("key") == "interact":
                params = dict(point.get("params") or {})
                params["no_response_prompt"] = "MaaNikki_Phedis_LampPrompt"
                params["no_response_delay"] = 2
                point["params"] = params
            # 本任务钓到的是金币，没有鱼名/重量提示；改用独立模式，每点只钓一次。
            if point.get("action") in {"fishing", "fishing_coin"}:
                params = dict(point.get("params") or {})
                params["cast_count"] = 1
                point["action"] = "fishing_coin"
                point["params"] = params
        preset = document.get("phedis") if isinstance(document.get("phedis"), dict) else {}
        circles = preset.get("circles")
        if not isinstance(circles, list):
            circles = None
        cls._expand_lamp(points, laps, radius, delay, circles=circles)
        if phase and not cls._clip_phase(document, phase):
            raise NavigationError(f"无法提取菲狄斯金币路线阶段：{phase}。")
        return document

    @staticmethod
    def _expand_lamp(points, laps, radius, delay, circles=None):
        """金灯动作后先等金币掉落，再插入不同半径的同心圆路点跑过拾取。

        circles 是内置路线里录制的直径标记；没有时才按 radius 生成旧式圆。
        """
        teleport = next((index for index, point in enumerate(points)
                         if isinstance(point, dict) and point.get("action") == "teleport"), len(points))
        candidates = [index for index, point in enumerate(points[:teleport])
                      if isinstance(point, dict) and point.get("action") in {"collect", "key", "wait"}
                      and isinstance(point.get("x"), (int, float)) and isinstance(point.get("y"), (int, float))]
        if not candidates:
            return False
        lamp_index = candidates[-1]
        lamp = points[lamp_index]
        center_x, center_y = float(lamp["x"]), float(lamp["y"])
        # 即使不跑拾币圈，也要在最后一次位置微调结束后朝灯交互。
        if circles and lamp.get("params", {}).get("key") == "interact":
            diameters = [ends for pair in circles if (ends := PhedisCoins._circle_ends(pair))]
            if diameters:
                lamp["params"]["face_target"] = [
                    sum(a[i] + b[i] for a, b in diameters) / (2 * len(diameters)) for i in (0, 1)
                ]
        # 用户自己录了金灯后的关键点（哪怕只有一个）就不再补同心圆。
        recorded = [point for point in points[lamp_index + 1:teleport] if isinstance(point, dict)]
        at = lamp_index + 1
        changed = False
        if delay:
            points.insert(at, {
                "x": center_x,
                "y": center_y,
                "radius": 1,
                "jump": False,
                "action": "wait",
                "params": {"seconds": delay, "fixed_wait": True},
            })
            at += 1
            changed = True
        if laps and circles:
            # 用户录的标记点两两是一圈直径，直接取中点为圆心、半长为半径，
            # 避免按固定半径生成过大的圆。
            for pair in circles[:laps]:
                ends = PhedisCoins._circle_ends(pair)
                if ends is None:
                    continue
                (ax, ay), (bx, by) = ends
                ring_x, ring_y = (ax + bx) / 2, (ay + by) / 2
                ring = math.hypot(bx - ax, by - ay) / 2
                if ring <= 0:
                    continue
                for step in range(LAMP_CIRCLE_STEPS):
                    angle = 2 * math.pi * step / LAMP_CIRCLE_STEPS
                    points.insert(at, {
                        "x": round(ring_x + ring * math.cos(angle), 3),
                        "y": round(ring_y + ring * math.sin(angle), 3),
                        "radius": 0.8,
                        "jump": False,
                    })
                    at += 1
            changed = True
        elif laps and not recorded:
            # 旧路线没有直径标记时，保留原先按半径逐圈放大的行为。
            for lap in range(1, laps + 1):
                ring = radius * lap
                for step in range(LAMP_CIRCLE_STEPS):
                    angle = 2 * math.pi * step / LAMP_CIRCLE_STEPS
                    points.insert(at, {
                        "x": round(center_x + ring * math.cos(angle), 3),
                        "y": round(center_y + ring * math.sin(angle), 3),
                        "radius": 1,
                        "jump": False,
                    })
                    at += 1
            changed = True
        return changed

    @staticmethod
    def _circle_ends(pair):
        """读一组直径标记，支持 [a, b] 或 {"a": a, "b": b}。"""
        if isinstance(pair, dict):
            pair = (pair.get("a"), pair.get("b"))
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            return None
        ends = []
        for item in pair:
            if (not isinstance(item, (list, tuple)) or len(item) != 2
                    or any(type(value) not in (int, float) or not math.isfinite(value) for value in item)):
                return None
            ends.append((float(item[0]), float(item[1])))
        return ends

    @staticmethod
    def _clip_phase(document, phase):
        """把完整路线裁成单段，并改写起点传送点让每段独立可跑。

        金灯段停在第一次传送前；钓鱼段保留进场点和水池六个钓点；商店段传送后直奔
        托佩，不进水池绕圈（水池在 y≈3990 以北，传送点到商店的直线在 y≈3950~3913，
        不经过水池）。
        """
        if phase not in ("lamp", "fishing", "spend"):
            return False
        points = document.get("points")
        if not isinstance(points, list):
            return False
        teleport = next((i for i, point in enumerate(points)
                         if isinstance(point, dict) and point.get("action") == "teleport"), None)
        if teleport is None:
            return False
        if phase == "lamp":
            kept = points[:teleport]
        elif phase == "fishing":
            # 用户录制的钓鱼段含优化途径点、入水跳跃点和绕圈途径点，
            # 只保留钓点会走出水池/绕圈风险，必须整段照录。
            last = max((i for i, point in enumerate(points)
                        if isinstance(point, dict) and point.get("action") == "fishing_coin"),
                       default=teleport)
            kept = points[teleport + 1:last + 1]
        else:
            # 商店段：传送到晨曦集市后直奔托佩，不进水池绕圈。水池在 y≈3990 以北，
            # 传送落点到商店的直线在 y≈3950~3913，不需要经过水池那些途径/跳跃点。
            # 起点沿用 teleport 动作点坐标（离传送落点最近，作引擎原点检验基准），
            # 去掉 action 避免 follow 里二次传送，放大 radius 让落点直接算已到达，
            # 不再为凑起点折返。之后只留商店到达点和到店 face。
            face = next((i for i, point in enumerate(points)
                         if isinstance(point, dict) and point.get("action") == "face"), None)
            if face is None or face <= teleport:
                return False
            start = dict(points[teleport])
            start.pop("action", None)
            start["radius"] = 12
            kept = [start]
            # 用户录制的商店段途径点：传送点到托佩的直线会撞障碍，必须先
            # 绕到这里（route_mx2174ul）。只作用于裁剪后的商店段，不影响
            # 钓鱼出水后去商店的完整路线。
            waypoint = (document.get("phedis") or {}).get("shop_waypoint")
            if (isinstance(waypoint, (list, tuple)) and len(waypoint) == 2
                    and all(type(value) in (int, float) and math.isfinite(value)
                            for value in waypoint)):
                kept.append({"jump": False, "radius": 0.6,
                             "x": float(waypoint[0]), "y": float(waypoint[1])})
            kept.extend([points[face - 1], points[face]])
        if not kept:
            return False
        if phase != "lamp":
            checkpoint = (points[teleport].get("params") or {}).get("checkpoint")
            if isinstance(checkpoint, dict):
                document["teleport"] = checkpoint
                # 裁剪段把传送挪到 prepare 阶段完成，但引擎 follow 的起点检查仍以
                # points[0] 为原点。传送落点通常偏离登记点 5~8 米，而首个途径点
                # 又在登记点十几米外，沿用默认 start_radius=6 会在传送后立刻
                # 误判“不在起点附近”而停止。按登记点到首点的距离放宽（含抖动余量）。
                first = kept[0]
                if isinstance(first, dict):
                    reach = math.hypot(float(checkpoint.get("x", 0)) - float(first.get("x", 0)),
                                       float(checkpoint.get("y", 0)) - float(first.get("y", 0)))
                    document["start_radius"] = max(float(document.get("start_radius", 6)),
                                                   min(28.0, reach + 8))
        title = str(document.get("title") or BUILTIN_ROUTE)
        suffix = {"lamp": "金灯段", "fishing": "钓鱼段", "spend": "商店段"}[phase]
        document["title"] = f"{title}（{suffix}）"
        document["points"] = kept
        return True

    def _lamp(self):
        return self._run_route("金灯拾取", "lamp")

    def _fishing(self):
        return self._run_route("水池钓鱼", "fishing")

    def _spend(self):
        if not self._run_route("前往托佩", "spend"):
            return False
        if not self._open_shop():
            self.rt.diagnostic("phedis_shop", "未识别到托佩商店页面")
            return False
        mode = parameters(self.rt.context, "MaaNikki_Phedis_BuyMode").get("value", "count")
        if mode not in ("count", "until_empty"):
            self.rt.log("托佩商店购买策略无效，取消购买。")
            return False
        limit = None
        if mode == "count":
            limit = parameters(self.rt.context, "MaaNikki_Phedis_BuyCount").get("value", 5)
            if type(limit) is not int or not 0 <= limit <= SHOP_MAX_BUY:
                self.rt.log("购买件数无效，取消购买。")
                return False
        if limit == 0:
            if not self.rt.ui.wait_page("MaaNikki_Phedis_ToyShop", seconds=3):
                self.rt.log("未确认进入托佩商店。")
                return False
            self.rt.log("最多购买件数为 0，本次只到商店不购买。")
            return True
        stock = self._wait_stock()
        if stock is None:
            self.rt.log("未能确认托佩商店库存和余额，取消购买。")
            return False
        bought = 0
        while not self.rt.stopped and (limit is None or bought < limit):
            if stock.sold_out:
                self.rt.log("托佩商店已售罄。")
                break
            if stock.balance < stock.price:
                self.rt.log(f"剩余 {stock.balance} 金币，不足以购买下一件（{stock.price} 金币）。")
                break
            if not self._buy_slot(FIRST_SLOT):
                return False
            stock = self._wait_stock(stock)
            if stock is None:
                self.rt.log(f"已确认购买 {bought} 件，未能核实第一格状态和本次扣款，停止购买。")
                return False
            bought += 1
            self.rt.log(f"托佩商店已购买 {bought} 件，余额 {stock.balance} 金币。")
        return not self.rt.stopped and self.rt.main()

    def _ocr(self, frame, roi, expected, *, detect=False):
        result = self.rt.recognize("MaaNikki_Daily_OCR", {
            "roi": roi, "expected": expected, "only_rec": not detect,
        }, image=frame)
        if not result or not result.hit:
            return []
        return result.filtered_results or [result.best_result]

    def _digits(self, frame, roi):
        rows = self._ocr(frame, roi, r"^[0-9][0-9,]*$")
        if rows:
            text = rows[0].text.replace(",", "")
            if text.isdecimal():
                return int(text)
        return None

    def _stock(self, frame):
        if frame is None or not self._ocr(frame, [890, 78, 225, 40], "分享快乐玩具屋"):
            return None
        x, y = FIRST_SLOT
        sold_out = bool(self._ocr(frame, [x - 26, y - 11, 52, 22], SOLD_OUT))
        balance = self._digits(frame, [1171, 12, 68, 36])
        price = 0 if sold_out else self._digits(frame, [746, 283, 28, 23])
        if balance is None or (not sold_out and not price):
            return None
        return Stock(sold_out, balance, price)

    def _reward_layer(self, frame):
        if frame is None:
            return None
        prompts = self._ocr(frame, [1040, 673, 216, 38], "空白区域(返回|继续)")
        if prompts:
            return "继续" if "继续" in prompts[0].text else "返回"
        if self._ocr(frame, [575, 162, 130, 48], "^恭喜获得$"):
            return "继续"
        return None

    def _wait_stock(self, before=None):
        previous = None
        attempts = {}
        for poll in range(16):
            if self.rt.stopped:
                break
            frame = self.rt.capture()
            layer = self._reward_layer(frame)
            if layer:
                # 新家具可能连弹两层。动画期间点击会被吞，间隔至少一秒，
                # 仅在当前帧仍识别到奖励时重试空白处，绝不重试购买。
                count, last = attempts.get(layer, (0, -4))
                if before is not None and count < 3 and poll - last >= 4:
                    self.rt.log(f"托佩商店：关闭奖励层（空白区域{layer}，第 {count + 1} 次）。", detail=True)
                    if not self.rt.action("Click", target=[480, 520]):
                        break
                    attempts[layer] = (count + 1, poll)
                current = None
            else:
                current = self._stock(frame)
            if current and current == previous:
                if before is None or current.balance == before.balance - before.price:
                    return current
            previous = current
            if not self.rt.pause(.25):
                break
        return None

    def _open_shop(self):
        """严格按录制脚本的节奏按 F 跳过台词并进入商店。

        脚本：6 次 F＝3 组「连按 2 次」，组内约 100ms、组间约 1 秒，
        最后一次 F 后停 2.12 秒。不做页面识别等待——那是进店后干等十几秒的来源。
        """
        for group in range(SHOP_OPEN_GROUPS):
            if group and not self.rt.pause(SHOP_OPEN_GROUP_GAP):
                return False
            for press in range(SHOP_OPEN_DOUBLE):
                if press and not self.rt.pause(SHOP_OPEN_INNER_GAP):
                    return False
                if not self.rt.key("interact", SHOP_F_DURATION):
                    return False
        return self.rt.pause(SHOP_AFTER_OPEN)

    def _buy_slot(self, slot):
        """按录制时序购买一件，若已出现奖励则跳过第二次确认。"""
        if not self.rt.action("Click", target=list(slot)) or not self.rt.pause(SHOP_CLICK_GAP):
            return None
        if not self.rt.action("Click", target=list(DETAIL_BUY)) or not self.rt.pause(SHOP_CLICK_GAP):
            return None
        if not self.rt.action("Click", target=list(DIALOG_BUY)) or not self.rt.pause(BUY_CONFIRM_DELAY):
            return None
        frame = self.rt.capture()
        if frame is None:
            return None
        if self._reward_layer(frame):
            return True
        # The first click may already have completed the transaction. Never
        # click through an unrecognized page; let balance verification decide.
        if not self.rt.hit("MaaNikki_Phedis_BuyDialog", image=frame):
            return True
        if not self.rt.action("Click", target=list(DIALOG_BUY)) or not self.rt.pause(SHOP_CLICK_GAP):
            return None
        return True
