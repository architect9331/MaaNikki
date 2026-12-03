"""Shared foreground startup for ordinary routes and developer tests."""
from task_control import task_time as time

from navigation.models import NavigationError


def focus_game(runtime, inputs):
    if runtime.stopped:
        raise NavigationError("任务已停止。")
    from task_control import active_session
    session = active_session()
    if session is not None and session.started:
        inputs.check()
        return
    runtime.log("正在自动聚焦已连接的游戏窗口。", detail=True)
    if not inputs.foreground():
        # Windows: Seize activates the connected window on an Alt key-up, which
        # avoids the old cursor warp to the top-left during scene startup.
        # macOS: a global key-up does not activate the app, so activate it directly.
        runtime.invalidate_frame()
        if not inputs.focus_game():
            raise NavigationError("未能自动聚焦游戏，请检查窗口连接和前台输入设置。")
    deadline, stable_since = time.monotonic()+3, None
    while time.monotonic() < deadline and not runtime.stopped:
        now = time.monotonic()
        if inputs.foreground():
            stable_since = now if stable_since is None else stable_since
            if now-stable_since >= .3:
                break
        else:
            stable_since = None
        time.sleep(.05)
    inputs.check()
    if stable_since is None or time.monotonic()-stable_since < .3:
        raise NavigationError("未能确认游戏已自动聚焦，请检查窗口连接和权限。")
