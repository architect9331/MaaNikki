from __future__ import annotations

import copy
import json
from pathlib import Path
from client_config import (
    active_controller,
    active_instance,
    mxu_config,
    read_json,
    supports_foreground_inputs,
    task_options,
)


ROOT = Path(__file__).resolve().parents[2]
TASKS = ROOT / "tasks"


def foreground_inputs() -> bool:
    return supports_foreground_inputs(active_controller(ROOT))


def saved_task(name: str) -> dict | None:
    saved = active_instance(ROOT)
    task = None
    if saved is not None:
        task = next((item for item in saved[1].get("tasks", []) if item.get("taskName") == name), None)
    if task is None:
        config = mxu_config(ROOT) or {}
        for instance in config.get("instances", []):
            if not isinstance(instance, dict):
                continue
            task = next((item for item in instance.get("tasks", []) if item.get("taskName") == name), None)
            if task is not None:
                break
    if task is None:
        return None
    definition = {}
    for path in TASKS.glob("*.json"):
        data = read_json(path)
        if any(item.get("name") == name for item in data.get("task", [])):
            definition = data
            break
    return task_options(task, definition.get("option", {}))


def option_overrides(task: dict, definition: dict, extra_roots=()) -> dict:
    result = {}
    definitions = definition.get("option", {})
    stored = {}

    def remember(options):
        for item in options:
            stored[item["name"]] = item
            remember(item.get("sub_options", []))
    remember(task.get("option", []))

    def merge(value):
        for node, fields in value.items():
            target = result.setdefault(node, {})
            for field, item in copy.deepcopy(fields).items():
                if (
                    field == "custom_action_param"
                    and isinstance(target.get(field), dict)
                    and isinstance(item, dict)
                ):
                    target[field].update(item)
                else:
                    target[field] = item

    def visit(name):
        option = definitions.get(name, {})
        saved = stored.get(name, {})
        inputs = option.get("inputs", [])
        values = {v["name"]: saved.get("data", {}).get(v["name"], v.get("default", "")) for v in inputs}
        raw = json.dumps(option.get("pipeline_override", {}), ensure_ascii=False)
        for item in inputs:
            token, value = "{" + item["name"] + "}", str(values[item["name"]])
            if item.get("pipeline_type") == "int":
                if not value.isdigit():
                    raise ValueError("保存的数字设置无效")
                raw = raw.replace(json.dumps(token), str(int(value)))
            else:
                raw = raw.replace(token, json.dumps(value, ensure_ascii=False)[1:-1])
        merge(json.loads(raw))
        cases = option.get("cases", [])
        if not cases:
            return
        if option.get("type") == "checkbox":
            selection = saved.get("selected_cases", option.get("default_case", []))
            chosen = [c for c in cases if c["name"] in selection]
        else:
            index = saved.get("index")
            if not isinstance(index, int) or not 0 <= index < len(cases):
                index = next((i for i, c in enumerate(cases) if c["name"] == option.get("default_case")), 0)
            chosen = [cases[index]]
        for case in chosen:
            merge(case.get("pipeline_override", {}))
            for child in case.get("option", []):
                visit(child)
    task_def = next((item for item in definition.get("task", []) if item.get("name") == task.get("name")),
                    definition.get("task", [{}])[0])
    for name in dict.fromkeys([*task_def.get("option", []), *extra_roots]):
        visit(name)
    return result


def realm_settings() -> tuple[str, dict]:
    task = saved_task("realm_challenge")
    if task is None:
        task = {"name": "realm_challenge", "option": []}
    definition = json.loads((TASKS / "Energy.json").read_text(encoding="utf-8"))
    overrides = option_overrides(task, definition, ("JihuaTarget", "JihuaMaterialMode", "JihuaMaterials", "BlessTarget", "MonsterTarget"))
    next_nodes = overrides.get("MaaNikki_RealmEnergy", {}).get("next", ["MaaNikki_Bless"])
    names = {"MaaNikki_Jihua": "jihua", "MaaNikki_Bless": "bless", "MaaNikki_Monster": "monster"}
    return names.get(next_nodes[0], "bless"), overrides
