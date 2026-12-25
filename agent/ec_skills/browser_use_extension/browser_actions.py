"""eCan's own registry of page and tool actions, without browser-use.

Actions are declared with ``@custom_controller.action(...)`` and take their parameters plus any of the
names in ``CONTEXT``. Chat code calls them straight from the registry. A browser-use 0.x agent gets the
same actions through ``bu0_controller()``, beside 0.x's own page actions.
"""
from __future__ import annotations

import asyncio
import functools
import inspect
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable, Optional

from pydantic import BaseModel, ConfigDict, create_model, model_validator

# What an action may ask for by name; the caller supplies it.
CONTEXT = {"context", "browser_session", "page_url", "cdp_client", "page_extraction_llm", "available_file_paths",
           "has_sensitive_data", "file_system", "extraction_schema"}
# Annotation for such a parameter: a 0.x BrowserSession or a StoreBrowser; a 0.x FileSystem.
BrowserSession = Any
FileSystem = Any


class ActionResult(BaseModel):
    """What an action reports back. Same fields and rule as browser-use 0.x's."""
    is_done: Optional[bool] = False
    success: Optional[bool] = None
    error: Optional[str] = None
    attachments: Optional[list[str]] = None
    images: Optional[list[dict[str, Any]]] = None
    long_term_memory: Optional[str] = None
    extracted_content: Optional[str] = None
    include_extracted_content_only_once: bool = False
    metadata: Optional[dict] = None
    include_in_memory: bool = False

    @model_validator(mode="after")
    def _success_needs_done(self):
        if self.success is True and self.is_done is not True:
            raise ValueError("success=True can only be set when is_done=True")
        return self


@dataclass
class Action:
    name: str
    description: str
    function: Callable
    param_model: type[BaseModel]
    terminates_sequence: bool = False
    domains: Optional[list[str]] = None


class _Params(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")


class BrowserActions:
    def __init__(self) -> None:
        # The path callers use on a browser-use controller: x.registry.registry.actions
        self.registry = SimpleNamespace(registry=SimpleNamespace(actions={}), action=self.action)

    @property
    def actions(self) -> dict[str, Action]:
        return self.registry.registry.actions

    def action(self, description: str, param_model: Optional[type[BaseModel]] = None,
               terminates_sequence: bool = False, domains: Optional[list[str]] = None) -> Callable:
        def register(func: Callable) -> Callable:
            call, model = _keyword_only(func, param_model)
            self.actions[func.__name__] = Action(func.__name__, description, call, model, terminates_sequence, domains)
            return call
        return register


def _keyword_only(func: Callable, model: Optional[type[BaseModel]]) -> tuple[Callable, type[BaseModel]]:
    """*func* as ``call(params=<model>, browser_session=..., ...)``; context it does not take is ignored."""
    declared = list(inspect.signature(func).parameters.values())
    if any(p.kind is p.VAR_KEYWORD for p in declared):
        raise ValueError(f"Action {func.__name__!r} must name its parameters, not take **kwargs")
    whole = declared[0].name if model and declared and declared[0].name not in CONTEXT else None
    own = [p for p in declared if p.name not in CONTEXT and p.name != whole]
    if model is None:
        model = create_model(f"{func.__name__}_Params", __base__=_Params, **{
            p.name: (str if p.annotation is p.empty else p.annotation, ... if p.default is p.empty else p.default)
            for p in own})

    @functools.wraps(func)
    async def call(*, params: Optional[BaseModel] = None, **given: Any) -> Any:
        if params is None:
            if whole:
                raise ValueError(f"{func.__name__}() missing required 'params' argument")
            params = model(**{p.name: given[p.name] for p in own if p.name in given})
        args = []
        for p in declared:
            if p.name == whole:
                args.append(params)
                continue
            value = given.get(p.name) if p.name in CONTEXT else getattr(params, p.name, None)
            if value is None and p.name in CONTEXT:
                if p.default is p.empty:
                    raise ValueError(f"Action {func.__name__} requires {p.name} but none provided.")
                value = given.get(p.name, p.default)
            args.append(value)
        if inspect.iscoroutinefunction(func):
            return await func(*args)
        return await asyncio.to_thread(func, *args)

    call.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
        [inspect.Parameter("params", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=Optional[model])]
        + [p.replace(kind=inspect.Parameter.KEYWORD_ONLY) for p in declared if p.name in CONTEXT]
        + [inspect.Parameter("kwargs", inspect.Parameter.VAR_KEYWORD)])
    return call, model


custom_controller = BrowserActions()
_bu0: list = []


def bu0_controller() -> Any:
    """browser-use 0.x's controller with eCan's actions in it, for a 0.x agent."""
    from browser_use import Controller
    from browser_use.agent.views import ActionResult as Bu0Result
    from browser_use.tools.registry.views import RegisteredAction
    from agent.ec_skills.browser_use_extension import extension_tools_service  # noqa: F401 -- declares the actions

    if not _bu0:
        from agent.ec_skills.browser_use_extension.utf8_files_patch import install
        install()
        _bu0.append((Controller(), {}))
    controller, added = _bu0[0]

    def converted(call: Callable) -> Callable:
        @functools.wraps(call)
        async def run(**kw: Any) -> Any:
            result = await call(**kw)
            return Bu0Result(**result.model_dump(exclude_defaults=True)) if isinstance(result, ActionResult) else result
        return run

    # Every time: a hook bundle loaded since then has brought more actions.
    for name, a in list(custom_controller.actions.items()):
        if added.get(name) is not a:
            controller.registry.registry.actions[name] = RegisteredAction(
                name=name, description=a.description, function=converted(a.function), param_model=a.param_model,
                terminates_sequence=a.terminates_sequence, domains=a.domains)
            added[name] = a
    return controller
