"""Route editor actions: recording a run and executing a user route."""
from maa.custom_action import CustomAction
from registration import agent_action
from daily import beast_parade
from daily.runtime import Runtime, parameters
from daily.jusen_dock_farm import JusenDockFarmRun
from daily.minigame_bling import MinigameBlingRun
from daily.route_studio import OpenWorldCollectRun, RouteRecorder, UserRouteRun


@agent_action("nikki.beast_parade")
class BeastParadeAction(CustomAction):
    def run(self, context, argv):
        rt = Runtime(context)
        settings = parameters(context, argv.node_name)
        with rt.foreground_task("萌兽排排走"):
            return beast_parade.run(
                rt, navigate=settings.get("navigate", True), rounds=settings.get("rounds", 1),
                duration_seconds=settings.get("duration_seconds", beast_parade.DEFAULT_DURATION),
                first_click_delay=settings.get("first_click_delay", 0),
            )


@agent_action("nikki.route_record")
class RouteRecordAction(CustomAction):
    def run(self, context, argv):
        return RouteRecorder(context).record(parameters(context, argv.node_name))


@agent_action("nikki.route_run")
class RouteRunAction(CustomAction):
    def run(self, context, argv):
        return UserRouteRun(context).run_test(parameters(context, argv.node_name))


@agent_action("nikki.open_world_collect")
class OpenWorldCollectAction(CustomAction):
    def run(self, context, argv):
        return OpenWorldCollectRun(context).run_test(parameters(context, argv.node_name))


@agent_action("nikki.minigame_bling")
class MinigameBlingAction(CustomAction):
    def run(self, context, argv):
        return MinigameBlingRun(context).run(parameters(context, argv.node_name))


@agent_action("nikki.jusen_dock_farm")
class JusenDockFarmAction(CustomAction):
    def run(self, context, argv):
        return JusenDockFarmRun(context).run(parameters(context, argv.node_name))
