"""save_element_screenshot can picture an element named by CSS selector.

hosonshop 来图定制, 2026-12-14: the phone-case design is a <canvas> inside
.tui-image-editor; it is not interactive, so it has no index in the element list.
The model asked for {"selector": ".tui-image-editor", "path": ...} and every call
was rejected for the missing index, so no preview was ever saved.
"""
import asyncio
import base64

import pytest
from pydantic import ValidationError

from agent.ec_skills.browser_use_extension import extension_tools_service as svc
from agent.ec_skills.browser_use_extension.extension_tools_views import SaveElementScreenshotAction

PNG = base64.b64encode(b"\x89PNG fake").decode()


class _Send:
    def __init__(self, box):
        self.box, self.calls = box, []
        self.Runtime, self.Page = self, self

    async def evaluate(self, params, session_id=None):
        self.calls.append(("evaluate", params["expression"]))
        return {"result": {"value": self.box}}

    async def captureScreenshot(self, params, session_id=None):
        self.calls.append(("shot", params["clip"]))
        return {"data": PNG}


class _Session:
    def __init__(self, box):
        self.send = _Send(box)
        cdp = type("C", (), {})()
        cdp.cdp_client = type("X", (), {"send": self.send})()
        cdp.session_id = "s1"
        self.cdp = cdp

    async def get_or_create_cdp_session(self, target_id=None, focus=True):
        return self.cdp


def _run(params, box):
    session = _Session(box)
    result = asyncio.run(svc.save_element_screenshot.__wrapped__(params, session)
                         if hasattr(svc.save_element_screenshot, "__wrapped__")
                         else svc.save_element_screenshot(params, session))
    return result, session.send.calls


def test_a_selector_is_pictured(tmp_path):
    out = tmp_path / "x_effect_1.png"
    params = SaveElementScreenshotAction(selector=".tui-image-editor", path=str(out))
    result, calls = _run(params, {"x": 10, "y": 20, "w": 300, "h": 600})
    assert result.error is None, result.error
    assert out.read_bytes().startswith(b"\x89PNG")
    assert ".tui-image-editor" in calls[0][1]
    assert calls[1][1] == {"x": 10, "y": 20, "width": 300, "height": 600, "scale": 1}
    # A site header hidden for the picture is shown again afterwards.
    assert "ecanShotHidden" in calls[0][1] and "data-ecan-shot-hidden" in calls[2][1]


def test_a_selector_that_matches_nothing_is_reported(tmp_path):
    params = SaveElementScreenshotAction(selector=".nope", path=str(tmp_path / "a.png"))
    result, _ = _run(params, None)
    assert "no element matches .nope" in result.error


def test_index_or_selector_is_required():
    with pytest.raises(ValidationError):
        SaveElementScreenshotAction(path="C:/a.png")
    assert SaveElementScreenshotAction(index=3, path="C:/a.png").index == 3
