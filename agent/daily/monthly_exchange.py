"""Exchange monthly crystals using the shop's maximum quantity control."""
from __future__ import annotations

from .shop import ShopWorkflow
from .settings import ROOT
from adventure_report import try_record_adventure_entry


class MonthlyExchange(ShopWorkflow):
    TASK = "monthly_crystal_exchange"
    ENTRY = "MaaNikki_MonthlyCrystalExchange"
    LABEL = "每月五抽兑换"
    ITEMS = ("启示水晶", "共鸣水晶")
    TITLE_NODES = {
        "启示水晶": "MaaNikki_Shop_RevelationTitle",
        "共鸣水晶": "MaaNikki_Shop_ResonanceTitle",
    }
    SIDEBAR_ROI = [4, 85, 126, 595]
    SIDEBAR_SCROLL_ROI = [15, 140, 75, 360]
    LIST_ROI = [280, 90, 965, 610]
    CONFIRM_ROI = [665, 505, 250, 55]
    MINUS_BOX = [388, 487, 36, 26]

    def __init__(self, runtime):
        super().__init__(runtime)
        self.newly_exchanged: list[str] = []
        self._insufficient_currency = False

    def open(self):
        if self.ui.page_matches("MaaNikki_Shop_QuietReady") and self.ui.wait_page("MaaNikki_Shop_QuietReady"):
            return True
        if not self.ui.page_matches("MaaNikki_Shop_ResonanceReady"):
            if not self.open_shop() or not self.ui.find(
                    roi=self.SIDEBAR_ROI, node="MaaNikki_Shop_ResonanceTab",
                    scroll_roi=self.SIDEBAR_SCROLL_ROI):
                return False
        if self.ui.page_matches("MaaNikki_Shop_QuietReady"):
            return True
        return self.rt.click_template("MaaNikki_Shop_QuietTab")

    @staticmethod
    def _card_status_roi(box):
        x, y, w, _ = box
        return [max(280, round(x + w / 2) - 70), max(90, y - 120), 140, 95]

    @staticmethod
    def _card_limit_roi(box):
        x, y, w, _ = box
        return [max(280, round(x + w / 2) - 85), max(88, y - 150), 170, 52]

    def _confirm_button_disabled(self, name, *, frame=None):
        """Detect a greyed-out 确认 button in the active crystal detail modal (insufficient droplets).

        Enabled golden 确认 buttons (game/shop/confirm.png) have warm gold background chroma
        (R - B ~+97 on background pixels), whereas the disabled state rendered when selected
        total exceeds available 静谧水滴 drops to muted grey-taupe (R - B ~+25 over warm modal
        parchment) while keeping the exact 确认 text inside CONFIRM_ROI.
        """
        if frame is None:
            frame = self.rt.capture()
        if frame is None or getattr(frame, "size", 0) == 0:
            return False
        title = self.rt.recognize(self.TITLE_NODES[name], image=frame)
        if not title or not title.hit:
            return False
        confirm_ocr = self.rt.recognize("MaaNikki_Daily_OCR", {
            "roi": self.CONFIRM_ROI, "expected": "^确认$"}, image=frame)
        if not confirm_ocr or not confirm_ocr.hit or not confirm_ocr.box:
            return False
        bx, by, bw, bh = [int(v) for v in confirm_ocr.box]
        rx, ry, rw, rh = self.CONFIRM_ROI
        h, w = frame.shape[:2]
        x0 = max(0, rx, bx - 24)
        y0 = max(0, ry, by - 6)
        x1 = min(w, rx + rw, bx + bw + 24)
        y1 = min(h, ry + rh, by + bh + 6)
        if x1 <= x0 or y1 <= y0:
            return False
        patch = frame[y0:y1, x0:x1]
        bg = patch[patch[:, :, 0] < 220]
        sample = bg if bg.size > 0 else patch.reshape(-1, 3)
        mean_rb = float(sample[:, 2].mean() - sample[:, 0].mean())
        return mean_rb < 55.0

    def exchange(self, name, box):
        click_count = 0

        def open_detail():
            nonlocal click_count
            click_count += 1
            if click_count == 1:
                return self.ui.click_box(box)
            # Re-locate the card on retry in case the grid reflowed after a prior purchase.
            frame = self.rt.capture()
            if frame is None:
                return False
            refreshed = self.rt.recognize("MaaNikki_Daily_OCR", {
                "roi": self.LIST_ROI, "expected": "^" + name + "$"}, image=frame)
            if not refreshed or not refreshed.hit:
                return False
            fresh_box = list(refreshed.box)
            if not self.rt.text(self._card_limit_roi(fresh_box), r"本月限购.*", image=frame):
                return False
            if not self.rt.image_current(frame):
                return False
            return self.ui.click_box(fresh_box)

        if not self.ui.enter_page(open_detail,
                self.TITLE_NODES[name], source="MaaNikki_Shop_QuietReady", attempts=2):
            return self.fail(f"未能打开{name}详情")
        detail_image = self.rt.capture()
        if detail_image is not None:
            detail_sold = self.rt.recognize("MaaNikki_Shop_SoldOut", {
                "roi": [325, 220, 215, 175]}, image=detail_image)
            if (detail_sold and detail_sold.hit) or self.rt.text(
                    [325, 220, 215, 175], r"已售罄|本月限购\s*[0０]\s*[/／]\s*5", image=detail_image):
                self.ui.enter_page(self.rt.back, "MaaNikki_Shop_QuietReady",
                                   source=self.TITLE_NODES[name], attempts=2, seconds=5)
                self.confirm(name, "sold_out")
                self.rt.log(f"{self.LABEL}：{name}本月已兑换，跳过。", detail=True)
                return True
            confirm_initial = self.rt.recognize("MaaNikki_Shop_ExchangeConfirm", image=detail_image)
            if (not confirm_initial or not confirm_initial.hit) and self._confirm_button_disabled(
                name, frame=detail_image
            ):
                if not self.ui.enter_page(self.rt.back, "MaaNikki_Shop_QuietReady",
                                          source=self.TITLE_NODES[name], attempts=2, seconds=5):
                    return self.fail(f"静谧水滴不足，且未能关闭{name}详情弹窗")
                self._insufficient_currency = True
                self.rt.log(f"{self.LABEL}：静谧水滴不足，暂无法兑换{name}，跳过。")
                return True
        if not self.rt.click_template("MaaNikki_Shop_ExchangeMax", attempts=1,
                                      wait_seconds=.3, verify=False):
            return self.fail(f"未能选择{name}最大数量")
        # Max selects the full monthly remaining quota (up to 5) even when 静谧水滴 can only
        # cover 1..4 crystals; step down with Minus until 确认 re-enables.
        stepped_down = False
        confirmed = self.rt.click_template(
            "MaaNikki_Shop_ExchangeConfirm", attempts=1, wait_seconds=0, verify=False
        )
        if not confirmed and self._confirm_button_disabled(name):
            for _ in range(4):
                if self.rt.stopped or not self.ui.click_box(self.MINUS_BOX) or not self.rt.pause(.25):
                    break
                stepped_down = True
                if self.rt.click_template(
                    "MaaNikki_Shop_ExchangeConfirm", attempts=1, wait_seconds=0, verify=False
                ):
                    confirmed = True
                    break
                if not self._confirm_button_disabled(name):
                    confirmed = self.rt.click_template(
                        "MaaNikki_Shop_ExchangeConfirm", attempts=1, wait_seconds=0, verify=False
                    )
                    break
        if not confirmed:
            if self._confirm_button_disabled(name):
                if not self.ui.enter_page(self.rt.back, "MaaNikki_Shop_QuietReady",
                                          source=self.TITLE_NODES[name], attempts=2, seconds=5):
                    return self.fail(f"静谧水滴不足，且未能关闭{name}详情弹窗")
                self._insufficient_currency = True
                self.rt.log(f"{self.LABEL}：静谧水滴不足，暂无法兑换{name}，跳过。")
                return True
            return self.fail(f"未能确认{name}兑换")
        if not self.ui.skip_reward() or not self.ui.wait_page("MaaNikki_Shop_QuietReady"):
            return self.fail(f"{name}兑换后未能领取奖励并返回商店")
        image = self.rt.capture()
        if image is None:
            return self.fail(f"{name}兑换后未能复核额度")
        title = self.rt.recognize("MaaNikki_Daily_OCR", {
            "roi": self.LIST_ROI, "expected": "^"+name+"$"}, image=image)
        if title and title.hit:
            tbox = list(title.box)
            sold = self.rt.recognize("MaaNikki_Shop_SoldOut", {
                "roi": self._card_status_roi(tbox)}, image=image)
            zero_limit = self.rt.text(self._card_limit_roi(tbox), r"本月限购\s*[0０]\s*[/／]\s*5", image=image)
            if not ((sold and sold.hit) or zero_limit):
                if stepped_down:
                    self._insufficient_currency = True
                    self.newly_exchanged.append(name)
                    self.rt.log(f"{self.LABEL}：已按当前可用静谧水滴兑换部分{name}，剩余额度待补充水滴后继续。")
                    return True
                return self.fail(f"{name}已兑换部分数量，剩余额度尚未完成")
        if stepped_down:
            self._insufficient_currency = True
        self.confirm(name, "exchanged")
        self.newly_exchanged.append(name)
        self.rt.log(f"{self.LABEL}：已按最大数量兑换{name}。")
        return True

    def scan(self):
        self.newly_exchanged = []
        self._insufficient_currency = False
        for name in self.ITEMS:
            if name in self.completed:
                continue
            image = self.rt.capture()
            if image is None:
                return False
            # Safety guard: confirm we are still on 静谧水滴兑换 before touching any crystal card.
            # Retry once via wait_page when a focus restore or reward-fade frame briefly misses.
            quiet_ok = self.rt.recognize("MaaNikki_Shop_QuietReady", image=image)
            if not quiet_ok or not quiet_ok.hit:
                if not self.ui.wait_page("MaaNikki_Shop_QuietReady", seconds=3):
                    return self.fail("未能确认处于静谧水滴兑换页签")
                image = self.rt.capture()
                if image is None:
                    return False
                quiet_ok = self.rt.recognize("MaaNikki_Shop_QuietReady", image=image)
                if not quiet_ok or not quiet_ok.hit:
                    return self.fail("未能确认处于静谧水滴兑换页签")
            result = self.rt.recognize("MaaNikki_Daily_OCR", {
                "roi": self.LIST_ROI, "expected": "^"+name+"$"}, image=image)
            if result is None or not self.rt.image_current(image):
                return False
            if not result.hit:
                self.confirm(name, "already_exchanged")
                self.rt.log(f"{self.LABEL}：{name}本月已兑换，跳过。", detail=True)
                continue
            box = list(result.box)
            limit_text = self.rt.text(self._card_limit_roi(box), r"本月限购.*", image=image)
            if not limit_text:
                return self.fail(f"未在{name}卡片顶部确认本月限购标识，为防误花澎湃浪花已停止")
            sold = self.rt.recognize("MaaNikki_Shop_SoldOut", {
                "roi": self._card_status_roi(box)}, image=image)
            if (sold and sold.hit) or self.rt.text(
                    self._card_limit_roi(box), r"本月限购\s*[0０]\s*[/／]\s*5", image=image):
                self.confirm(name, "sold_out")
                self.rt.log(f"{self.LABEL}：{name}本月已兑换，跳过。", detail=True)
                continue
            if not self.rt.image_current(image) or not self.exchange(name, box):
                return False
            if self._insufficient_currency:
                break
        if self.newly_exchanged:
            try_record_adventure_entry(
                ROOT,
                self.rt,
                category="daily",
                task="monthly_exchange",
                title="每月五抽兑换",
                detail=f"已兑换：{'、'.join(self.newly_exchanged)}",
                runs=len(self.newly_exchanged),
            )
        self.rt.log("每月五抽兑换检查完成。")
        return not self.rt.stopped
