"""eCan's own action registry, called directly and through a browser-use 0.x controller."""
import pytest
from pydantic import BaseModel

from agent.ec_skills.browser_use_extension import browser_actions as ba, extension_tools_service  # noqa: F401 -- its actions


class Say(BaseModel):
    text: str


@pytest.fixture
def actions(monkeypatch):
    mine = ba.BrowserActions()

    @mine.action("says it", param_model=Say)
    async def say(params: Say, browser_session: ba.BrowserSession) -> ba.ActionResult:
        return ba.ActionResult(extracted_content=f"{params.text} on {browser_session}")

    @mine.action("adds")
    def add(a: int, b: int = 2, file_system=None):
        return a + b

    monkeypatch.setattr(ba, "custom_controller", mine)
    monkeypatch.setattr(ba, "_bu0", [])
    return mine.registry.registry.actions


async def test_called_directly(actions):
    r = await actions["say"].function(params=Say(text="hi"), browser_session="tab", page_url="ignored")
    assert r.extracted_content == "hi on tab"
    assert await actions["add"].function(a=1) == 3
    assert await actions["add"].function(params=actions["add"].param_model(a=1, b=5)) == 6
    with pytest.raises(ValueError, match="requires browser_session"):
        await actions["say"].function(params=Say(text="hi"))
    with pytest.raises(ValueError):
        actions["add"].param_model(a=1, c=3)


async def test_through_a_bu0_controller(actions):
    from browser_use.agent.views import ActionResult
    c = ba.bu0_controller()
    r = await c.registry.execute_action("say", {"text": "hi"}, browser_session=None or _Session())
    assert isinstance(r, ActionResult) and r.extracted_content == "hi on tab"
    assert {"say", "click"} <= set(c.registry.registry.actions)
    c.registry.create_action_model()

    @ba.custom_controller.action("later")
    async def later():
        return ba.ActionResult(error="no")
    assert "later" in ba.bu0_controller().registry.registry.actions and ba.bu0_controller() is c


class _Session:
    cdp_client = None

    def __str__(self):
        return "tab"


def test_every_action_the_old_controller_had():
    names = set(ba.custom_controller.actions)
    assert {"upload_file", "click_text", "select_option", "download_file", "print_labels"} <= names
    c = ba.bu0_controller()
    assert names <= set(c.registry.registry.actions)
    c.registry.create_action_model().model_json_schema()


async def test_bu0_agent_files_are_utf8(tmp_path, monkeypatch):
    """A Chinese Windows writes GBK unless told otherwise, and fails on emoji."""
    from pathlib import Path
    from agent.ec_skills.browser_use_extension.browser_actions import bu0_controller
    bu0_controller()
    from browser_use.filesystem.file_system import MarkdownFile
    real = Path.write_text
    monkeypatch.setattr(Path, "write_text", lambda self, text, encoding=None: real(self, text, encoding=encoding or "gbk"))
    file = MarkdownFile(name="note", content="\U0001f339 \u4f60\u597d")
    file.sync_to_disk_sync(tmp_path)
    assert (tmp_path / "note.md").read_text(encoding="utf-8") == file.content
    await file.sync_to_disk(tmp_path)
