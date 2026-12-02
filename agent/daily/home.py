"""Home daily route and its final giant-meteor notice."""
from __future__ import annotations

from types import SimpleNamespace

from account_state import AccountState, game_day
from .settings import ROOT
from adventure_report import try_record_adventure_entry


NON_HOME_MAP_REGIONS = (
    "星海",
    "奇迹大陆",
    "心愿原野",
    "花愿镇",
    "微风绿野",
    "石树田",
    "祈愿树林",
    "伊赞",
    "万相",
    "花焰",
    "无忧",
    "丹青",
)


class Home:
    def __init__(self, runtime):
        self.rt, self.ui = runtime, runtime.ui

    def run(self):
        if not self.rt.main() or self.rt.stopped:
            return False
        self.account = AccountState.for_runtime(ROOT, self.rt)
        card = SimpleNamespace(rule=SimpleNamespace(executor="home"), remaining=None)
        result = self.rt.navigate("home_daily", "home", card)
        if self.rt.stopped:
            return False
        # Upstream checks this notice even when the route reports a failed action.
        self.rt.log("检测是否有巨陨星。", detail=True)
        day = game_day().isoformat()
        outcome, text = "unconfirmed", ""
        if not self.rt.main() or not self.ui.open_map():
            self.save_meteor(outcome, day, text)
            if result:
                self._record_home_report(result, outcome, day)
            return False
        # The notice area is empty on ordinary days. Confirm the map on each
        # frame and inspect twice before recording that no notice was found.
        non_home_region = ""
        for attempt in range(2):
            frame = self.rt.capture()
            ready = (self.rt.recognize("MaaNikki_Navigation_MapFeature", image=frame)
                     if frame is not None else None)
            if not ready or not ready.hit:
                outcome = "unconfirmed"
                break
            if not result and attempt == 0:
                region_text = "".join(
                    (self.ui.text(self.ui.roi("AreaBigMapRegionName"), image=frame) or "").split()
                )
                if any(name in region_text for name in NON_HOME_MAP_REGIONS):
                    non_home_region = region_text
                    outcome = "unconfirmed"
                    break
            text = self.ui.text(self.ui.roi("AreaBigMapMeteorText"), image=frame)
            if "巨陨星" in "".join(text.split()):
                outcome = "found"
                break
            if attempt == 0 and not self.rt.pause(.4):
                return False
            outcome = "not_found"
        self.save_meteor(outcome, day, text)
        if result or outcome in ("found", "not_found"):
            self._record_home_report(result, outcome, day)
        if outcome == "found":
            self.rt.log("今日有巨陨星！")
        elif outcome == "not_found":
            self.rt.log("今日检测未发现巨陨星。", detail=not result)
        elif non_home_region:
            self.rt.log(f"当前地图为「{non_home_region}」而非家园，巨陨星状态记为未确认。", detail=True)
        else:
            self.rt.log("巨陨星检测未确认，稍后可重新运行家园日常。", detail=not result)
        if not result:
            suffix = "（已检测到今日有巨陨星！）" if outcome == "found" else ""
            self.rt.log(f"家园日常有步骤未完成{suffix}，请查看上方异常提示。")
        return result

    def save_meteor(self, outcome, day, text):
        try:
            self.account.record_giant_meteor(outcome, day=day, text=text)
        except (OSError, ValueError) as error:
            self.rt.log(f"巨陨星检测结果未能保存：{error}")

    def _record_home_report(self, result, outcome, day):
        meteor_note = (
            "今日发现巨陨星" if outcome == "found"
            else "今日未发现巨陨星" if outcome == "not_found"
            else "巨陨星待确认"
        )
        try_record_adventure_entry(
            ROOT,
            self.rt,
            category="daily",
            task="home",
            title="家园日常",
            detail=meteor_note,
            runs=1,
            meta={"meteor": outcome},
            status="completed" if result else "partial",
            upsert_key="home_daily",
            day=day,
        )
