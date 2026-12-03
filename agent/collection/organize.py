"""Full warehouse organization as one guarded step of the realm collection mode."""
from datetime import datetime

import cv2

from client_config import logs_dir
from daily.settings import ROOT
from file_io import write_json
from task_control import TaskStopped
from .organization import BlessingOrganizer
from .scanner import RescanSlot
from .storage import InventoryStore


def organize_inventory(rt, catalog, *, allow_unlock=False, read_only=False):
    """Return whether a complete baseline was published; only a stop raises."""
    folder = logs_dir(ROOT) / "blessing-lock" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    folder.mkdir(parents=True, exist_ok=True)
    locker = None
    store = None
    inventory_saved = False
    try:
        store = InventoryStore(ROOT, catalog, rt)
        locker = BlessingOrganizer(rt, catalog, folder, allow_unlock=allow_unlock, read_only=read_only)
        locker.baseline_store = store
        locker.run()
        snapshot = locker.capture_inventory()
        snapshot, published = store.save_scan(snapshot, folder, source="locking")
        inventory_saved = True
        write_json(folder / "inventory.json", snapshot)
        locker.report["inventory"] = {"published": published, "path": store.reference(store.path),
                                       "snapshot": "inventory.json", "reason": snapshot["scan"]["reason"]}
        if not published:
            locker.report.update(complete=False, reason="锁定整理已完成，但普通仓库数量核对未通过")
        locker.save()
        operations = locker.report["operations"]
        added = sum(op["status"] == "confirmed" and op["kind"] == "lock" for op in operations)
        removed = sum(op["status"] == "confirmed" and op["kind"] == "unlock" for op in operations)
        status = "祝福闪光整理完成" if published else "整理结束，仓库数量核对异常"
        rt.log(f"{status}：头部、手部、脚部共新增锁定 {added} 个，解锁 {removed} 个。"
               f"报告：{folder / 'locking.json'}。",
               ui_text=f"{status}：新增锁定 {added} 个，解锁 {removed} 个。")
        rt.log(f"统一库存 JSON：{store.reference(store.path if published else store.last_scan_path)}。"
               + ("可供后续任务复用。" if published else "数量核对未通过，未覆盖原有完整库存，下次运行会重新整理。"),
               detail=True)
        return {"published": published, "folder": folder,
                "warehouse_full": bool(getattr(locker, "initial_capacity", None)
                                       and locker.initial_capacity[0] >= locker.initial_capacity[1]),
                "reason": None if published else snapshot["scan"]["reason"] or "仓库数量核对未通过"}
    except TaskStopped:
        if locker is not None:
            locker.report.update(complete=False,
                                 reason="用户停止；已提交但未确认的操作请检查报告，重新运行会重新核对已有锁定")
        raise
    except (RescanSlot, OSError, ValueError, KeyError, TypeError, RuntimeError, cv2.error) as error:
        reason = "前台变化使整理位置失效" if isinstance(error, RescanSlot) else str(error)
        if not rt.stopped:
            rt.diagnostic("blessing_lock", reason)
        if locker is not None:
            locker.report.update(complete=False, reason=reason)
            try:
                locker.image("interrupted.jpg", rt.capture())
            except (OSError, RuntimeError, cv2.error):
                pass  # Saving the operation history must survive capture failure.
        rt.log(f"祝福闪光整理未完成：{reason}。操作记录：{folder}。",
               ui_text=f"祝福闪光整理未完成：{reason}。")
        return {"published": False, "folder": folder, "reason": reason,
                "warehouse_full": bool(locker is not None and getattr(locker, "initial_capacity", None)
                                       and locker.initial_capacity[0] >= locker.initial_capacity[1])}
    finally:
        if locker is not None:
            try:
                if store is not None and not inventory_saved:
                    partial = locker.inventory_snapshot if locker.inventory_snapshot is not None else locker.snapshot
                    partial["scan"].update(complete=False, traversed=False,
                                           reason="锁定整理或普通仓库数量核对未完成")
                    for state in partial["scan"]["slots"].values():
                        state["complete"] = False
                    if isinstance(partial.get("locks"), dict):
                        partial["locks"]["complete"] = False
                    partial, _ = store.save_scan(partial, folder, source="locking")
                    write_json(folder / "inventory.json", partial)
                    locker.report["inventory"] = {
                        "published": False, "path": store.reference(store.last_scan_path),
                        "snapshot": "inventory.json", "reason": partial["scan"]["reason"]}
            except (OSError, ValueError, KeyError, TypeError) as error:
                rt.log(f"部分库存保存失败：{error}。")
            try:
                locker.save()
            except (OSError, ValueError, TypeError) as error:
                rt.log(f"锁定报告保存失败：{error}。")
