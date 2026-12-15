"""Route editor actions: recording a run and executing a user route."""
from maa.custom_action import CustomAction
from registration import agent_action
from daily.jusen_dock_farm import JusenDockFarmRun
from daily.minigame_bling import MinigameBlingRun
from daily.route_studio import OpenWorldCollectRun, RouteRecorder, UserRouteRun
from daily.runtime import parameters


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
