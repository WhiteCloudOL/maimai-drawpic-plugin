"""宿主任务组与具体模型的 SDK 路由。"""

from typing import Dict

from ..domain.configuration.types import LLM_TASK_NAMES


def resolve_llm_route(selection: str, *, default_task: str) -> Dict[str, str]:
    if selection == "vlm":
        return {"task_name": "vlm"}
    task = selection.removeprefix("task:")
    if selection != task and task in LLM_TASK_NAMES:
        return {"task_name": task}
    return {"task_name": default_task, "model_name": selection.removeprefix("model:")}
