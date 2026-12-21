"""Schedule independent inventory processing and resource acquisition."""
from collections import Counter

import cv2

from task_control import TaskStopped
from .scanner import RescanSlot
from .supply import CollectionSupply
from .decompose import DuplicateDecomposer, LowRarityDecomposer, SurplusDecomposer
from .regions import REGION_LABELS, blessing_source_region, region_rank


class FiveStarPursuit:
    def __init__(self, inventory, *, decompose_duplicates=False, auto_bling=True, chance_priority=True,
                 share_statistics=False, farm_only=False, skip_prefix_scan=False, reserve_bling=0,
                 focus_sets=None, power_mode=False, max_farm_runs=None, region_order=None,
                 rainbow_reserve=0):
        self.inventory = inventory
        # 自选 or region filter: only these blessing sets weigh realm choice and decide completion.
        self.focus_sets = set(focus_sets) if focus_sets is not None else None
        self.region_order = list(region_order) if region_order else None
        self.power_mode = bool(power_mode)
        self.rainbow_reserve = 0 if self.power_mode else max(0, int(rainbow_reserve or 0))
        self.rt = inventory.rt
        self.decompose_duplicates = decompose_duplicates
        self.auto_bling = auto_bling
        self.chance_priority = chance_priority
        self.farm_only = bool(farm_only)
        self.skip_prefix_scan = bool(skip_prefix_scan)
        self.reserve_bling = max(0, int(reserve_bling or 0))
        self.max_farm_runs = max(1, int(max_farm_runs)) if max_farm_runs is not None else None
        inventory.chance_priority = chance_priority
        inventory.share_statistics = share_statistics
        inventory.power_mode = self.power_mode
        inventory.focus_sets = self.focus_sets
        inventory.rainbow_reserve = self.rainbow_reserve
        inventory.read_only = self.farm_only
        inventory.reserve_bling = self.reserve_bling
        self.supply = CollectionSupply(self.rt, inventory)

    def make_room(self):
        """A full warehouse blocks farming, though the last batch may overflow it.

        Returns whether farming can go ahead. A decomposition failure before
        submission only skips today's farming; a submitted batch stays pending.
        """
        stock = self.inventory
        if not stock.warehouse_full():
            return True
        # New drops must be read and queued before auto-fill could reach them.
        stock.process_inventory()
        if self.decompose_duplicates:
            try:
                # 4★-and-below drops go first: the auto-fill never takes locked copies.
                LowRarityDecomposer(stock).run()
                if stock.warehouse_full():
                    if stock.queued_rolls():
                        # Embryos still await upgrades: the five-star auto-fill would
                        # take them too, so pick only copies of fully collected parts.
                        if (stock.pending is None
                                and not (stock.organization.get("recovery") or {}).get("slots")):
                            SurplusDecomposer(stock).run()
                    else:
                        DuplicateDecomposer(stock).run()
            except TaskStopped:
                raise
            except (RuntimeError, ValueError, KeyError, TypeError, RescanSlot, cv2.error) as error:
                if stock.pending is not None:
                    raise
                stock.report["duplicate_decomposition"] = {"complete": False, "reason": str(error)}
                self.rt.diagnostic("blessing_duplicates", str(error))
                self.rt.log(f"重复闪光分解未完成：{error}。", ui_text=f"重复闪光分解未完成：{error}。")
        if not stock.warehouse_full():
            return True
        message = ("祝福闪光仓库已满且本次未能腾出空间，今天不刷本。" if self.decompose_duplicates else
                   "祝福闪光仓库已满，今天不刷本。请开启「爆仓时分解重复祝福闪光」或手动分解。")
        stock.report["warehouse_full"] = True
        self.rt.log(message, ui_text=message)
        return False

    def acquire(self, kind, source=None, *, alternatives=(), max_runs=None):
        self.inventory.report["phase"] = "realm_supply"
        outcome = self.supply.run(kind, source, alternatives=alternatives, max_runs=max_runs)
        self.inventory.report["supply_result"] = outcome
        self.inventory.verified.clear()
        if outcome["status"] == "reward_confirmed":
            self.inventory.organization["decomposition_pending"] = True
            spent = max(0, int(outcome["energy_before"]) - int(outcome["energy_after"]))
            runs = max(1, spent // 40)
            self.inventory.organization["unverified_farm_runs"] = (
                int(self.inventory.organization.get("unverified_farm_runs", 0) or 0) + runs
            )
        self.inventory.checkpoint()
        if outcome["status"] == "reward_confirmed":
            spent = outcome["energy_before"] - outcome["energy_after"]
            self.rt.log(f"本轮刷取完成：{outcome['source']}，消耗 {spent} 点活跃能量；新增胚子待升级后计入满级颜色收藏。",
                        ui_text=f"刷取完成：{outcome['source']}，消耗 {spent} 点活跃能量。")
        elif outcome["status"] == "energy_exhausted":
            self.rt.log("活跃能量不足，本次只处理已有闪光。")
        return outcome["status"] == "reward_confirmed"

    def spend_on_bling(self):
        """A bling shortage leaves embryos waiting: more embryos cannot help today."""
        stock = self.inventory
        if self.reserve_bling > 0:
            self.rt.log(
                f"当前噗灵扣除保留数（{self.reserve_bling}）后不够升级已有胚子，今天的活跃能量改刷噗灵。",
                ui_text="可用噗灵不足（已扣除保留数），今天改刷噗灵。",
            )
        else:
            self.rt.log("噗灵不够升级已有胚子，今天的活跃能量改刷噗灵。", ui_text="噗灵不足，今天改刷噗灵。")
        stock.report["phase"] = "realm_bling"
        outcome = self.supply.bling()
        stock.report["bling_supply"] = outcome
        if outcome["status"] == "bling_confirmed":
            stock.organization["bling_refill"] = {
                "before": stock.organization.get("bling"),
                "energy": outcome["energy_before"] - outcome["energy_after"]}
        stock.checkpoint()
        return outcome["status"] != "not_spent"

    def focus_parts(self, progress):
        parts = progress["parts"]
        return parts if self.focus_sets is None else [part for part in parts if part["name"] in self.focus_sets]

    def target_complete(self):
        progress = self.inventory.progress()
        parts = self.focus_parts(progress)
        if self.power_mode:
            owned = self.inventory.owned_colors()
            return all(self.inventory.part_complete(part["name"], part["slot"], owned=owned) for part in parts)
        if self.rainbow_reserve <= 0:
            if self.focus_sets is None:
                return progress["complete"]
            return all(not part["missing_colors"] for part in parts)
        missing_normal = sum(1 for part in parts for c in part["missing_colors"] if c != "彩")
        missing_rainbow = sum(1 for part in parts for c in part["missing_colors"] if c == "彩")
        return missing_normal == 0 and missing_rainbow <= self.rainbow_reserve

    def _complete_message(self, *, no_energy: bool = False) -> str:
        suffix = "，请选择其他幻境；本次不消耗活跃能量" if no_energy else "，可选择其他幻境"
        if self.power_mode:
            return f"本地图鉴内五星种类已收齐{suffix}"
        if self.rainbow_reserve > 0:
            parts = self.focus_parts(self.inventory.progress())
            rem_rainbow = sum(1 for part in parts for c in part["missing_colors"] if c == "彩")
            if rem_rainbow > 0:
                return f"普通色已全齐，剩余最后 {rem_rainbow} 个彩色已按直彩预留（{self.rainbow_reserve} 个）视为完成{suffix}"
        if self.focus_sets is not None:
            return f"所选范围五星颜色已收齐{suffix}"
        return f"本地图鉴内五星颜色已收齐{suffix}"

    def spend_energy(self):
        stock = self.inventory
        owned = stock.owned_colors()
        value = Counter()
        for part in self.focus_parts(stock.progress()):
            if self.chance_priority:
                weight = stock.marginal_new_colour_chance(
                    part["name"], part["slot"], embryos=part.get("embryos", 0), owned=owned
                )
            elif self.power_mode:
                weight = 0 if (stock.part_complete(part["name"], part["slot"], owned=owned) or part.get("embryos", 0) > 0) else 1
            else:
                weight = len(part["missing_colors"])
            value[part["source"]] += weight
        # Stable sorting keeps catalog order for equal values.
        positive = [source for source in value if value[source] > 0]
        sources = sorted(
            positive,
            key=lambda source: (region_rank(blessing_source_region(source), self.region_order), -value[source]),
        )
        if not sources:
            return
        stock.report["realm_candidates"] = [
            {"rank": index + 1, "source": source, "value": round(value[source], 4)}
            for index, source in enumerate(sources)]
        stock.save()
        region_note = (
            "，地区顺位：" + " → ".join(REGION_LABELS.get(r, r) for r in self.region_order)
            if self.region_order
            else ""
        )
        if self.farm_only:
            self.rt.log(
                f"五星只刷胚子幻境顺位（按已收颜色与仓库胚子折算期望新色{region_note}）："
                + " → ".join(f"{source}（{value[source]:.2f}）" for source in sources)
                + "。按顺位选择能快速挑战的副本，消耗剩余活跃能量刷取胚子。",
                detail=True,
            )
        else:
            unit = "预期新色" if self.chance_priority else "缺色数"
            self.rt.log(f"五星追全幻境顺位（{unit}{region_note}）：" + " → ".join(
                f"{source}（{value[source]:.2f}）" for source in sources)
                + "。按顺位选择能快速挑战的副本，用剩余活跃能量挑战一批，然后升级。",
                detail=True)
        return self.acquire("bless", sources[0], alternatives=sources[1:], max_runs=self.max_farm_runs)

    def _run_farm_only(self, *, mode="farm_only"):
        stock = self.inventory
        stock.prepare(mode, recover=not self.skip_prefix_scan)
        if self.skip_prefix_scan and (
            stock.pending is not None or (stock.organization.get("recovery") or {}).get("slots")
        ):
            stock.report.update(phase="recovery_pending", reason="存在待核对仓库恢复状态，日常跳过扫描改走默认")
            stock.save()
            return False
        if self.target_complete():
            stock.report.update(complete=True, phase="complete",
                                reason=self._complete_message(no_energy=True),
                                inventory={"reused": True})
            self.rt.log(stock.report["reason"])
            stock.save()
            return True
        if self.skip_prefix_scan:
            full = False if stock.has_estimated_room(self.max_farm_runs or 1) else stock.warehouse_full()
        else:
            prev_cap = (stock.organization.get("capacity") or [None])[0]
            full = stock.warehouse_full()
            curr_cap = (stock.organization.get("capacity") or [None])[0]
            if stock.open():
                if type(prev_cap) is int and type(curr_cap) is int and curr_cap < prev_cap:
                    self.rt.log("检测到仓库数量减少（可能已手动升级或分解），正在核对含待升级胚子的部位。")
                    for slot in ("头部", "手部", "脚部"):
                        if any(row.get("rarity") == 5 and not row.get("maximum") and not row.get("locked")
                               for row in stock.organization["slots"].get(slot, [])):
                            if slot not in stock.report.get("recovered_slots", []):
                                stock.rebuild_slot(slot)
                        else:
                            stock.discover_prefixes()
                            break
                else:
                    stock.discover_prefixes()
                stock.organization["decomposition_pending"] = False
                stock.checkpoint()
        if full:
            message = ("祝福闪光仓库已满，只刷胚子模式下不自动分解或升级，今天不刷本。请清理仓库后再运行。"
                       if not self.skip_prefix_scan
                       else "祝福闪光仓库已满，本次不刷取，等待后续全收集或手动清理后处理。")
            stock.report["warehouse_full"] = True
            self.rt.log(message, ui_text=message)
            return stock.finish("祝福闪光仓库已满，今天不刷本")
        if self.target_complete():
            return stock.finish(self._complete_message())
        embryos_acquired = bool(self.spend_energy())
        if embryos_acquired and not self.skip_prefix_scan and stock.open():
            stock.discover_prefixes()
            stock.warehouse_full()
            stock.organization["decomposition_pending"] = False
            stock.checkpoint()
        stock.batch_result("farm_only_complete", embryos_acquired=embryos_acquired)
        if self.skip_prefix_scan:
            msg = ("已完成本次快速刷取胚子，新增胚子留待五星闪光全收集时统一处理"
                   if embryos_acquired else "本次未提交祝福闪光挑战")
        else:
            msg = ("本轮胚子刷取已完成并更新仓库记录，升级与锁定请自行安排"
                   if embryos_acquired else "活跃能量不足，已更新仓库胚子记录")
        return stock.finish(msg)

    def run(self):
        if self.farm_only:
            return self._run_farm_only()
        stock = self.inventory
        stock.prepare("full_collection")
        if self.target_complete():
            stock.report.update(complete=True, phase="complete",
                                reason=self._complete_message(no_energy=True),
                                inventory={"reused": True})
            self.rt.log(stock.report["reason"])
            stock.save()
            return True
        if stock.organization.get("decomposition_pending") or any(
                row["rarity"] <= 4 and row["level"] == 0 and not row["locked"] and row["mutable"]
                for rows in stock.organization.get("slots", {}).values() for row in rows):
            LowRarityDecomposer(stock).run()
        # One decision per day. Existing embryos go first; only what they leave decides.
        outcome = stock.process_inventory() if stock.queued_rolls() else None
        already_complete = bool(outcome and self.target_complete())
        # Double-reward runs must not divert blessing attempts into Jihua bling.
        short = (
            not already_complete
            and (outcome or {}).get("status") == "bling_shortage"
            and self.auto_bling
            and self.max_farm_runs is None
        )
        bling_acquired = False
        if short:
            bling_acquired = self.spend_on_bling()
            if not bling_acquired:
                self.rt.log("素材激化未消耗活跃能量（可能缺少材料），今天继续刷胚子。",
                            ui_text="素材激化未执行，改刷胚子。")
                short = False
        embryos_acquired = False
        if not already_complete and not short and "recovered_reward" not in stock.report and self.make_room():
            embryos_acquired = bool(self.spend_energy())
        if stock.organization.get("decomposition_pending"):
            # Clear low-rarity drops before reading acquisition order. The
            # decomposer updates old position hints; process_inventory then
            # discovers the surviving prefix once, before five-star auto-fill.
            LowRarityDecomposer(stock).run()
        # Process newly acquired drops/bling, or run once when no prior pass ran.
        if outcome is None or bling_acquired or embryos_acquired:
            outcome = stock.process_inventory()
        bling_shortage_reason = (
            f"当前噗灵扣除升级费用后将低于保留噗灵数（保留 {self.reserve_bling}），已停止升级并保存进度"
            if self.reserve_bling > 0
            and (outcome.get("bling") or 0) >= (outcome.get("cost") or 0)
            else "升级噗灵不足，已保存进度；可切换普通幻境挑战刷噗灵，补充后继续"
        )
        reasons = {
            "collection_complete": "本地图鉴内五星颜色已收齐，可选择其他幻境",
            "bling_shortage": bling_shortage_reason,
            "materials_shortage": "升级材料不足，已保存进度；下次刷取后优先继续当前闪光",
            "no_embryos": "本轮可升级的缺色五星已处理，保存进度",
        }
        if self.target_complete():
            return stock.finish(self._complete_message())
        return stock.finish(reasons[outcome["status"]])
