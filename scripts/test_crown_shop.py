"""Crown shop regressions: python/python.exe -B scripts/test_crown_shop.py."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from daily import crown
from daily.crown import Crown


class Shop:
    """Exchange modal whose price icon is read as a leading 4, as seen live."""

    def __init__(self, *, balance, price, remaining, icon="4", qty_in_merged_ocr=True):
        self.balance, self.price, self.remaining = balance, price, remaining
        self.icon, self.qty_in_merged_ocr = icon, qty_in_merged_ocr
        self.qty, self.bought = 1, None

    def rows(self, roi, *, image=None):
        rows = [
            (f"{self.icon}{self.price}", [551, 461, 49, 18]),
            ("合计", [720, 453, 44, 26]),
            (f"本月限购 {self.remaining}/{self.remaining}", [751, 376, 90, 17]),
            (str(self.price * self.qty), [825, 454, 45, 25]),
        ]
        if self.qty_in_merged_ocr:
            rows.append((str(self.qty), [787, 275, 12, 18]))
        return rows

    def text(self, roi, pattern=None, *, image=None):
        return {
            tuple(crown.SHOP_BALANCE_ROI): str(self.balance),
            tuple(crown.SHOP_MODAL_QTY_ROI): str(self.qty),
        }.get(tuple(roi), "")

    def asset(self, name, click=False):
        if click and name == "ButtonMiraCrownShopMax":
            self.qty = self.remaining
        if click and name == "ButtonMiraCrownShopConfirm":
            self.bought = self.qty
        return True

    def click(self, _action, target):
        if target == crown.SHOP_MODAL_MINUS_BOX:
            self.qty = max(1, self.qty - 1)
        elif target == crown.SHOP_MODAL_PLUS_BOX:
            self.qty = min(self.remaining, self.qty + 1)
        elif target == crown.SHOP_MODAL_MIN_BOX:
            self.qty = 1
        return True


class CrownShopTests(unittest.TestCase):
    def exchange(self, shop):
        task = Crown.__new__(Crown)
        task.ui = Mock()
        task.navigation_halted = False
        task.context = Mock()
        task.context.tasker.stopping = False
        task.require = lambda ok, message: self.assertTrue(ok, message)
        task.capture = Mock(return_value=object())
        task._ocr_roi_rows = shop.rows
        task.text = shop.text
        task.wait_asset = shop.asset
        task.action = shop.click
        task.reward_popup = Mock(return_value=True)
        task._close_shop_modal = Mock()
        task.pause = Mock()
        task.log = Mock()
        task._exchange_shop_item("启示水晶")
        return shop.bought

    def test_icon_digit_does_not_make_an_affordable_item_look_too_expensive(self):
        for merged in (True, False):
            with self.subTest(qty_in_merged_ocr=merged):
                self.assertEqual(self.exchange(Shop(
                    balance=4040, price=120, remaining=3, qty_in_merged_ocr=merged)), 3)

    def test_icon_digit_does_not_reduce_the_quantity(self):
        self.assertEqual(self.exchange(Shop(balance=5000, price=120, remaining=3)), 3)
        self.assertEqual(self.exchange(Shop(balance=4040, price=10, remaining=10)), 10)
        self.assertEqual(self.exchange(Shop(balance=3900, price=20, remaining=99)), 99)

    def test_clean_price_still_respects_the_balance(self):
        for icon in ("", "4"):
            with self.subTest(icon=icon):
                self.assertEqual(self.exchange(Shop(
                    balance=250, price=120, remaining=3, icon=icon)), 2)
                self.assertIsNone(self.exchange(Shop(
                    balance=100, price=120, remaining=3, icon=icon)))

    def test_price_is_only_corrected_by_one_leading_digit(self):
        self.assertEqual(crown._resolve_unit_price(4120, 120, 1), 120)
        self.assertEqual(crown._resolve_unit_price(420, 420, 21), 20)
        self.assertEqual(crown._resolve_unit_price(120, 360, 3), 120)
        self.assertEqual(crown._resolve_unit_price(120, 360, None), 120)
        self.assertEqual(crown._resolve_unit_price(4120, 120, 6), 4120)
        self.assertEqual(crown._resolve_unit_price(4120, 130, 1), 4120)
        self.assertIsNone(crown._resolve_unit_price(None, 120, 1))


if __name__ == "__main__":
    unittest.main()
