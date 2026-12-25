import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from daily.ui import GameUI
from navigation.ability import (
    Ability,
    BASE_ABILITY_PLAN_COUNT,
    MAX_ABILITY_PLAN_COUNT,
    PLAN_ENTRY_TEXT_MAX_WIDTH,
    PLAN_HEADER_TEXT_ROI,
    PLAN_LOCKED_TOAST_ROI,
    VALID_ABILITY_PLANS,
)
from navigation.aoe_gather import AoeGatherController
from navigation.gingerbread_companion import ensure_companion
from navigation.models import NavigationError
from navigation.startup_abilities import (
    GROUPS,
    _configure_wheel_groups,
    _parse_plan,
    ensure_persistent_abilities,
)


PLAN_ROIS = {
    "AreaAbilityPlanChangeButton": [21, 77, 220, 30],
    "AreaAbilityPlan1Button": [21, 113, 220, 37],
    "AreaAbilityPlan2Button": [21, 150, 220, 37],
    "AreaAbilityPlan3Button": [21, 187, 220, 37],
    "AreaAbilityPlan4Button": [21, 224, 220, 37],
    "AreaAbilityPlan5Button": [21, 261, 220, 37],
}


def make_ability_harness(
    *,
    dropdown_frames,
    header_sequence,
    closed_texts=None,
    open_list_attempts=2,
    toast_after_plan_click="",
    stop_on_select_click=False,
):
    """Build a minimal Ability harness simulating dropdown open/read/select."""
    dropdown_open = False
    open_reads = 0
    header_idx = 0
    closed_texts = dict(closed_texts or {})
    clicks = []
    events = []
    plan_clicked = False
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)

    def current_header():
        nonlocal header_idx
        val = header_sequence[min(header_idx, len(header_sequence) - 1)]
        if header_idx + 1 < len(header_sequence):
            header_idx += 1
        return val

    def roi_key(roi):
        for name, box in PLAN_ROIS.items():
            if roi and len(roi) == 4 and roi[0] == box[0] and roi[1] == box[1] and roi[3] == box[3]:
                return name
        return None

    def read_text(roi, image=None):
        if list(roi) == PLAN_HEADER_TEXT_ROI:
            return current_header()
        if list(roi) == PLAN_LOCKED_TOAST_ROI:
            return toast_after_plan_click if plan_clicked else ""
        key = roi_key(roi)
        if not dropdown_open:
            return closed_texts.get(key, "")
        if key and key.startswith("AreaAbilityPlan") and key.endswith("Button"):
            idx = min(max(open_reads - 1, 0), len(dropdown_frames) - 1)
            row_idx = int(key.replace("AreaAbilityPlan", "").replace("Button", "")) - 1
            return dropdown_frames[idx][row_idx]
        return ""

    ui = SimpleNamespace()
    ui.roi = lambda name: list(PLAN_ROIS[name])
    ui.ability_page = Mock(return_value=True)
    ui.ability_page_visible = Mock(return_value=True)
    ui.wait_page = lambda fn, **kwargs: bool(fn())
    ui.text = read_text

    rt = SimpleNamespace(
        ui=ui,
        stopped=False,
        frame=lambda: frame,
        capture=lambda: frame,
        evidence=SimpleNamespace(observe=Mock()),
        setting=lambda mode: {"ability_plan": 3},
    )

    def click(action, target=None, **kwargs):
        nonlocal dropdown_open, open_reads, plan_clicked
        if action == "Click":
            clicks.append(list(target))
            if list(target) == PLAN_ROIS["AreaAbilityPlanChangeButton"]:
                dropdown_open = not dropdown_open
                if dropdown_open:
                    open_reads = 0
            else:
                dropdown_open = False
                plan_clicked = True
                if stop_on_select_click:
                    rt.stopped = True
        return not rt.stopped

    rt.action = click

    def enter_page(action_fn, ready_fn, **kwargs):
        for _ in range(open_list_attempts):
            if rt.stopped:
                return False
            action_fn()
            if rt.stopped:
                return False
            for _ in range(len(dropdown_frames) + 1):
                if rt.stopped:
                    return False
                if ready_fn():
                    return True
        return False

    ui.enter_page = enter_page

    actions = SimpleNamespace(
        rt=rt,
        inputs=SimpleNamespace(),
        event=events.append,
        ability=lambda node: False,
    )
    ability = Ability(actions, "捕虫", "IconAbilityInsect", "Node", "insect", "zhaoxi")

    def fake_read_plan_names(entries):
        nonlocal open_reads
        if not dropdown_open:
            return [closed_texts.get(roi_key(r), "") for r in entries]
        idx = min(open_reads, len(dropdown_frames) - 1)
        open_reads += 1
        return list(dropdown_frames[idx])

    def fake_plan_name_upscaled(roi, frame=None):
        if list(roi) == PLAN_HEADER_TEXT_ROI:
            return current_header()
        key = roi_key(roi)
        if not dropdown_open:
            return closed_texts.get(key, "")
        idx = min(max(open_reads - 1, 0), len(dropdown_frames) - 1)
        index = int(key.replace("AreaAbilityPlan", "").replace("Button", "")) - 1
        return dropdown_frames[idx][index]

    ability._read_plan_names = fake_read_plan_names
    ability._plan_name_upscaled = fake_plan_name_upscaled
    return ability, clicks, events, rt


class AbilityPlanTests(unittest.TestCase):
    def test_catalog_and_pipeline_define_all_five_plan_buttons(self):
        catalog = json.loads((ROOT / "resource/image/game/catalog.json").read_text(encoding="utf-8"))["assets"]
        pipeline = json.loads((ROOT / "resource/pipeline/ability_plan.json").read_text(encoding="utf-8"))
        for index in VALID_ABILITY_PLANS:
            name = f"AreaAbilityPlan{index}Button"
            node = f"MaaNikki_Asset_areaabilityplan{index}button"
            expected_roi = [21, 113 + (index - 1) * 37, 220, 37]
            self.assertIn(name, catalog)
            self.assertEqual(catalog[name]["roi"], expected_roi)
            self.assertIn(node, pipeline)
            self.assertEqual(pipeline[node]["roi"], expected_roi)

    def test_asset_boxes_returns_empty_for_template_less_plan_buttons(self):
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        rt = SimpleNamespace(
            context=SimpleNamespace(get_node_data=lambda node: {}),
            image_current=lambda img: True,
            frame=lambda: frame,
        )
        ui = GameUI(rt, ROOT / "resource")
        self.assertEqual(ui.asset_boxes("AreaAbilityPlan4Button", image=frame), [])
        self.assertEqual(ui.asset_boxes("AreaAbilityPlan5Button", image=frame), [])

    def test_task_options_expose_five_ability_plans(self):
        checks = [
            ("tasks/Zhaoxi.json", "ZhaoxiAbilityPlan", lambda c: c["pipeline_override"]["MaaNikki_Zhaoxi_DailyAbilityPlan"]["custom_action_param"]["value"]),
            ("tasks/Fishing.json", "FishingAbilityPlan", lambda c: c["pipeline_override"]["MaaNikki_Fishing_AbilityPlan"]["custom_action_param"]["value"]),
            ("tasks/Home.json", "HomeAbilityPlan", lambda c: c["pipeline_override"]["MaaNikki_Home_DailyAbilityPlan"]["custom_action_param"]["value"]),
            ("tasks/OpenWorldCollect.json", "OpenWorldAoePlan", lambda c: c["pipeline_override"]["MaaNikki_OpenWorldCollect"]["custom_action_param"]["aoe_ability_plan"]),
            ("tasks/OpenWorldCollect.json", "OpenWorldGingerbreadAbilityPlan", lambda c: c["pipeline_override"]["MaaNikki_OpenWorldCollect"]["custom_action_param"]["gingerbread_ability_plan"]),
            ("tasks/PersistentAbilities.json", "PersistentAbilityPlan", lambda c: c["pipeline_override"]["MaaNikki_PersistentAbilities"]["custom_action_param"]["ability_plan"]),
            ("tasks/PersistentAbilities.json", "PersistentPlanGingerbread", lambda c: c["pipeline_override"]["MaaNikki_PersistentAbilities"]["custom_action_param"]["group_plans"]["gingerbread"]),
            ("tasks/PersistentAbilities.json", "PersistentPlanMask", lambda c: c["pipeline_override"]["MaaNikki_PersistentAbilities"]["custom_action_param"]["group_plans"]["mask"]),
            ("tasks/PersistentAbilities.json", "PersistentPlanForestLight", lambda c: c["pipeline_override"]["MaaNikki_PersistentAbilities"]["custom_action_param"]["group_plans"]["forest_light"]),
            ("tasks/PersistentAbilities.json", "PersistentPlanEagleEye", lambda c: c["pipeline_override"]["MaaNikki_PersistentAbilities"]["custom_action_param"]["group_plans"]["eagle_eye"]),
        ]
        for rel_path, opt_name, extractor in checks:
            with self.subTest(path=rel_path, option=opt_name):
                data = json.loads((ROOT / rel_path).read_text(encoding="utf-8"))
                option = data["option"][opt_name]
                cases = option["cases"]
                self.assertEqual([c["name"] for c in cases], [f"Plan{i}" for i in range(1, 6)])
                self.assertEqual([extractor(c) for c in cases], [1, 2, 3, 4, 5])
                self.assertEqual(cases[3]["label"], "自定义方案四")
                self.assertIn("自定义方案五", cases[4]["label"])

    def test_four_page_account_selects_plan_four(self):
        rows = ["自定义方案一", "自定义方案二", "自定义方案三", "自定义方案四", ""]
        ability, clicks, events, _rt = make_ability_harness(
            dropdown_frames=[
                ["自定义方案一", "自定义方案二", "", "", ""],
                rows,
                rows,
            ],
            header_sequence=["自定义方案一", "自定义方案四", "自定义方案四"],
        )
        self.assertTrue(ability.change_plan(4))
        self.assertEqual(clicks, [PLAN_ROIS["AreaAbilityPlanChangeButton"], PLAN_ROIS["AreaAbilityPlan4Button"]])
        self.assertEqual(events[-1], {"type": "ability_plan_selected", "plan": 4, "name": "自定义方案四"})

    def test_already_selected_plan_four_and_five_close_via_header(self):
        rows = ["大世界", "家园", "道具", "都市", "半载心约专属"]
        for plan, title in ((4, "都市"), (5, "半载心约专属")):
            with self.subTest(plan=plan):
                ability, clicks, events, _rt = make_ability_harness(
                    dropdown_frames=[rows, rows],
                    header_sequence=[title, title, title],
                )
                self.assertTrue(ability.change_plan(plan))
                self.assertEqual(
                    clicks,
                    [PLAN_ROIS["AreaAbilityPlanChangeButton"], PLAN_ROIS["AreaAbilityPlanChangeButton"]],
                )
                self.assertEqual(events[-1], {"type": "ability_plan_selected", "plan": plan, "name": title})

    def test_four_page_account_ignores_unchanged_background_text_in_row_five(self):
        rows_with_bg = ["自定义方案一", "自定义方案二", "自定义方案三", "自定义方案四", "净化"]
        ability, clicks, _events, _rt = make_ability_harness(
            dropdown_frames=[rows_with_bg, rows_with_bg],
            header_sequence=["自定义方案一", "自定义方案四", "自定义方案四"],
            closed_texts={"AreaAbilityPlan5Button": "净化"},
        )
        self.assertTrue(ability.change_plan(4))
        self.assertEqual(ability._plan_names[4], "")
        self.assertEqual(clicks[-1], PLAN_ROIS["AreaAbilityPlan4Button"])

    def test_four_page_account_rejects_plan_five_with_clear_message(self):
        rows = ["自定义方案一", "自定义方案二", "自定义方案三", "自定义方案四", ""]
        ability, _clicks, _events, _rt = make_ability_harness(
            dropdown_frames=[rows, rows, rows],
            header_sequence=["自定义方案一"],
            open_list_attempts=2,
        )
        with self.assertRaises(NavigationError) as ctx:
            ability.change_plan(5)
        self.assertIn("第 5 个能力方案", str(ctx.exception))
        self.assertIn("半载心约", str(ctx.exception))

    def test_locked_visible_plan_five_reports_half_year_pass_hint(self):
        rows = ["大世界", "家园", "道具", "都市", "半载心约专属"]
        ability, _clicks, _events, _rt = make_ability_harness(
            dropdown_frames=[rows, rows, rows],
            header_sequence=["大世界", "大世界", "大世界", "大世界"],
            open_list_attempts=2,
        )
        with self.assertRaises(NavigationError) as ctx:
            ability.change_plan(5)
        self.assertIn("第 5 个能力方案", str(ctx.exception))
        self.assertIn("半载心约", str(ctx.exception))

    def test_locked_plan_five_toast_aborts_immediately_without_retries(self):
        rows = ["大世界", "家园", "道具", "都市", "半载心约专属"]
        ability, clicks, _events, _rt = make_ability_harness(
            dropdown_frames=[rows, rows, rows],
            header_sequence=["都市", "都市", "都市"],
            open_list_attempts=3,
            toast_after_plan_click="激活「半载心约」权益后解锁",
        )
        with self.assertRaises(NavigationError) as ctx:
            ability.change_plan(5)
        self.assertIn("半载心约", str(ctx.exception))
        self.assertEqual(clicks, [PLAN_ROIS["AreaAbilityPlanChangeButton"], PLAN_ROIS["AreaAbilityPlan5Button"]])

    def test_stopped_during_plan_five_select_returns_false_without_locked_error(self):
        rows = ["大世界", "家园", "道具", "都市", "半载心约专属"]
        ability, _clicks, _events, _rt = make_ability_harness(
            dropdown_frames=[rows, rows],
            header_sequence=["都市", "都市"],
            stop_on_select_click=True,
        )
        self.assertFalse(ability.change_plan(5))

    def test_entry_text_roi_excludes_right_padlock_icon(self):
        capped = Ability._plan_entry_text_roi([21, 261, 220, 37])
        self.assertEqual(capped, [21, 261, PLAN_ENTRY_TEXT_MAX_WIDTH, 37])
        self.assertLess(capped[0] + capped[2], 226)

    def test_five_page_account_selects_plan_five(self):
        rows_partial = ["自定义方案一", "自定义方案二", "自定义方案三", "自定义方案四", ""]
        rows_full = ["自定义方案一", "自定义方案二", "自定义方案三", "自定义方案四", "自定义方案五"]
        ability, clicks, events, _rt = make_ability_harness(
            dropdown_frames=[rows_partial, rows_full, rows_full],
            header_sequence=["自定义方案一", "自定义方案五", "自定义方案五"],
        )
        self.assertTrue(ability.change_plan(5))
        self.assertEqual(clicks, [PLAN_ROIS["AreaAbilityPlanChangeButton"], PLAN_ROIS["AreaAbilityPlan5Button"]])
        self.assertEqual(events[-1], {"type": "ability_plan_selected", "plan": 5, "name": "自定义方案五"})

    def test_five_page_account_detects_duplicate_name_on_plan_five(self):
        rows_dup = ["自定义方案一", "自定义方案二", "自定义方案三", "采集专用", "采集专用"]
        ability, _clicks, _events, _rt = make_ability_harness(
            dropdown_frames=[rows_dup, rows_dup],
            header_sequence=["自定义方案一"],
        )
        with self.assertRaises(NavigationError) as ctx:
            ability.change_plan(5)
        self.assertIn("名称重复", str(ctx.exception))

    def test_five_page_account_ignores_background_text_when_closed_check_uses_row_one(self):
        rows_full = ["自定义方案一", "自定义方案二", "自定义方案三", "自定义方案四", "自定义方案五"]
        ability, _clicks, _events, _rt = make_ability_harness(
            dropdown_frames=[rows_full, rows_full],
            header_sequence=["自定义方案一", "自定义方案五", "自定义方案五"],
            closed_texts={"AreaAbilityPlan5Button": "底部提示"},
        )
        self.assertTrue(ability.change_plan(5))

    def test_plan_selected_disambiguates_siblings_on_four_and_five_pages(self):
        ability, _clicks, _events, _rt = make_ability_harness(
            dropdown_frames=[["自定义方案一", "自定义方案二", "自定义方案三", "自定义方案四", ""]],
            header_sequence=["自定义方案", "自定义方案"],
        )
        ability._plan_names = ["自定义方案一", "自定义方案二", "自定义方案三", "自定义方案四", ""]
        ability._plan_index = 3
        ability.plan_label = "自定义方案四"
        # "自定义方案" is a 1-char submatch of siblings 一/二/三 too, so must be rejected
        self.assertFalse(ability.plan_selected())

        # Unique 1-char OCR drop on a distinct plan 5 name ("◆半载心约专属") is accepted
        ability2, _c, _e, _r = make_ability_harness(
            dropdown_frames=[["大世界", "家园", "道具", "都市", "◆半载心约专属"]],
            header_sequence=["半载心约专", "半载心约专"],
        )
        ability2._plan_names = ["大世界", "家园", "道具", "都市", "◆半载心约专属"]
        ability2._plan_index = 4
        ability2.plan_label = "◆半载心约专属"
        self.assertTrue(ability2.plan_selected())
        self.assertFalse(ability2.plan_selected(strict=True))

    def test_plan_validation_accepts_one_to_five_and_rejects_others(self):
        self.assertEqual(BASE_ABILITY_PLAN_COUNT, 4)
        self.assertEqual(MAX_ABILITY_PLAN_COUNT, 5)
        self.assertEqual(VALID_ABILITY_PLANS, (1, 2, 3, 4, 5))

        for valid in (1, 2, 3, 4, 5):
            self.assertEqual(_parse_plan(valid), valid)
            self.assertEqual(_parse_plan(str(valid)), valid)
        for invalid in (0, 6, -1, True, False):
            self.assertEqual(_parse_plan(invalid), 0)

        ctrl_default = AoeGatherController(None, None, lambda e: None, {})
        ctrl_4 = AoeGatherController(None, None, lambda e: None, {"aoe_ability_plan": 4})
        ctrl_5 = AoeGatherController(None, None, lambda e: None, {"aoe_ability_plan": 5})
        ctrl_bad = AoeGatherController(None, None, lambda e: None, {"aoe_ability_plan": 6})
        self.assertEqual(ctrl_default._ability_plan(), 3)
        self.assertEqual(ctrl_4._ability_plan(), 4)
        self.assertEqual(ctrl_5._ability_plan(), 5)
        self.assertEqual(ctrl_bad._ability_plan(), 0)

        dummy_rt = SimpleNamespace(main=Mock(return_value=False), log=Mock())
        with self.assertRaises(NavigationError) as ctx:
            _configure_wheel_groups(dummy_rt, None, lambda e: None, [GROUPS["gingerbread"]], 6)
        self.assertIn("方案一至五", str(ctx.exception))

        with self.assertRaises(NavigationError) as ctx:
            ensure_companion(dummy_rt, None, lambda e: None, 6)
        self.assertIn("方案一至五", str(ctx.exception))

        # Invalid unified ability_plan fails closed instead of mutating Plan 3
        with self.assertRaises(NavigationError) as ctx:
            ensure_persistent_abilities(
                dummy_rt,
                {"abilities": {"gingerbread": True}, "per_ability_plan": False, "ability_plan": 6},
            )
        self.assertIn("方案一至五", str(ctx.exception))

        with self.assertRaises(NavigationError) as ctx:
            ensure_persistent_abilities(
                dummy_rt,
                {"abilities": {"gingerbread": True}, "per_ability_plan": True, "group_plans": {"gingerbread": 6}},
            )
        self.assertIn("方案一至五", str(ctx.exception))

        # Valid plans 4 and 5 pass validation and reach runtime.main()
        for valid in (4, 5):
            with self.assertRaises(NavigationError) as ctx:
                _configure_wheel_groups(dummy_rt, None, lambda e: None, [GROUPS["gingerbread"]], valid)
            self.assertIn("未能回到游戏主界面", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
