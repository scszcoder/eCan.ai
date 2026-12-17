"""An edit to one step inside a loop keeps that step's other settings.

hosonshop, 2026-12-13: "update the hosonshop step's systemPrompt" came back as a patch of
the loop's blocks list; the list replaced the old one and the step lost its browser
profile, model and prompt, falling back to defaults.
"""
from agent.skill_editor import code_agent
from agent.skill_editor.schemas import Flowgram


def _flowgram():
    step = {"id": "browser_step", "type": "browser-automation",
            "config": {"inputsValues": {"browserProfileId": {"type": "constant", "content": "etsy_0"},
                                        "modelName": {"type": "constant", "content": "gpt-6-luna"},
                                        "systemPrompt": {"type": "template", "content": "old"}}}}
    loop = {"id": "loop_a", "type": "loop", "config": {"loopMode": "loopFor", "loopCountExpr": "1"},
            "blocks": [{"id": "bs", "type": "block-start"}, step, {"id": "be", "type": "block-end"}]}
    return Flowgram.model_validate({"nodes": [{"id": "start", "type": "start"}, loop, {"id": "end", "type": "end"}],
                                    "edges": [{"sourceNodeID": "start", "targetNodeID": "loop_a"},
                                              {"sourceNodeID": "loop_a", "targetNodeID": "end"}]})


def _step_values(original, diff):
    fg = object.__new__(code_agent.CodeAgent)._apply_edit_diff(original, diff).model_dump()
    loop = next(n for n in fg["nodes"] if n["id"] == "loop_a")
    step = next(b for b in loop["blocks"] if b["id"] == "browser_step")
    return step["config"]


def _new_prompt():
    return {"config": {"inputsValues": {"systemPrompt": {"type": "template", "content": "new"}}}}


def test_patch_through_the_loop_blocks_keeps_other_settings():
    iv = _step_values(_flowgram(), {"modified_nodes": {"loop_a": {"blocks": [{"id": "browser_step", **_new_prompt()}]}}})
    assert (iv["systemPrompt"], iv["browserProfileId"], iv["modelName"]) == ("new", "etsy_0", "gpt-6-luna")


def test_patch_by_the_inner_step_id():
    iv = _step_values(_flowgram(), {"modified_nodes": {"browser_step": _new_prompt()}})
    assert (iv["systemPrompt"], iv["browserProfileId"]) == ("new", "etsy_0")


def _disk_form_flowgram():
    # As loaded from a saved skill: settings in config.inputsValues, saved prompt pr-old.
    iv = {"browserProfileId": {"type": "constant", "content": "etsy_0"},
          "modelName": {"type": "constant", "content": "gpt-6-luna"},
          "maxSteps": {"type": "constant", "content": 150},
          "promptSelection": {"content": "pr-old"},
          "systemPrompt": {"type": "template", "content": "old system"}}
    step = {"id": "browser_step", "type": "browser-automation", "config": {"title": "browser_step", "inputsValues": iv}}
    loop = {"id": "loop_a", "type": "loop", "config": {"loopMode": "loopFor", "loopCountExpr": "1"},
            "blocks": [{"id": "bs", "type": "block-start"}, step, {"id": "be", "type": "block-end"}]}
    return Flowgram.model_validate({"nodes": [{"id": "start", "type": "start"}, loop, {"id": "end", "type": "end"}],
                                    "edges": [{"sourceNodeID": "start", "targetNodeID": "loop_a"},
                                              {"sourceNodeID": "loop_a", "targetNodeID": "end"}]})


def test_saved_settings_survive_and_edited_prompt_runs(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(code_agent, "_get_my_prompts_dir", lambda: tmp_path)
    old = {"id": "pr-old", "title": "browser_step_prompt", "sections": [
        {"type": "instructions", "items": ["old system"]}, {"type": "goals", "items": ["the task"]}]}
    (tmp_path / "browser_step_prompt.json").write_text(json.dumps(old), encoding="utf-8")

    fg = object.__new__(code_agent.CodeAgent)._apply_edit_diff(_disk_form_flowgram(), {"modified_nodes": {
        "loop_a": {"blocks": [{"id": "browser_step", **_new_prompt()}]}}}).model_dump()
    step = next(b for n in fg["nodes"] if n["id"] == "loop_a" for b in n["blocks"] if b["id"] == "browser_step")
    cfg = step["config"]
    assert (cfg["browserProfileId"], cfg["modelName"], cfg["maxSteps"]) == ("etsy_0", "gpt-6-luna", 150)
    assert "inputsValues" not in cfg

    # The runtime reads the saved prompt, so the edit lands in a copy the step now points at.
    new_id = cfg["promptSelection"]
    assert new_id not in ("pr-old", "pr-935241")
    copy = next(json.loads(p.read_text(encoding="utf-8")) for p in tmp_path.glob("*.json") if new_id in p.name)
    sections = {s["type"]: s["items"] for s in copy["sections"]}
    assert sections == {"instructions": ["new"], "goals": ["the task"]}
    assert json.loads((tmp_path / "browser_step_prompt.json").read_text(encoding="utf-8")) == old


def test_a_step_id_is_not_a_node_type_mention():
    from agent.skill_editor.skill_editor_agent import SkillEditorAgent
    agent = object.__new__(SkillEditorAgent)
    ctx = {"nodes": [{"id": "code_record_images"}]}
    assert not agent._is_node_config_request("In code_record_images, also set prompt_refs upload_files", ctx)
    assert agent._is_node_config_request("change the code node's timeout", ctx)


def test_code_scripts_survive_their_copies_in_inputs_values():
    # An earlier save left {title, script} copies in a code step's inputsValues; lifting the
    # script copy as plain text once replaced every code step's script with the template.
    script = {"language": "python", "content": "def main(state, **kw):\n    return state\n"}
    code = {"id": "code_x", "type": "code", "config": {"title": "code_x", "script": script,
            "inputsValues": {"title": {"type": "constant", "content": "code_x"}, "script": script}}}
    fg = Flowgram.model_validate({"nodes": [{"id": "start", "type": "start"}, code, {"id": "other", "type": "code"},
                                            {"id": "end", "type": "end"}],
                                  "edges": [{"sourceNodeID": "start", "targetNodeID": "code_x"},
                                            {"sourceNodeID": "code_x", "targetNodeID": "other"},
                                            {"sourceNodeID": "other", "targetNodeID": "end"}]})
    out = object.__new__(code_agent.CodeAgent)._apply_edit_diff(fg, {"modified_nodes": {"other": {"config": {"x": 1}}}})
    node = next(n for n in out.model_dump()["nodes"] if n["id"] == "code_x")
    assert node["config"]["script"]["content"] == script["content"]


def test_a_patch_in_data_form_is_applied():
    # The model may patch {"data": {"script": ...}}; it was dropped because config kept the old one.
    fg = Flowgram.model_validate({"nodes": [
        {"id": "start", "type": "start"},
        {"id": "code_x", "type": "code", "config": {"script": {"language": "python", "content": "old"}}},
        {"id": "end", "type": "end"}],
        "edges": [{"sourceNodeID": "start", "targetNodeID": "code_x"}, {"sourceNodeID": "code_x", "targetNodeID": "end"}]})
    out = object.__new__(code_agent.CodeAgent)._apply_edit_diff(
        fg, {"modified_nodes": {"code_x": {"data": {"script": {"language": "python", "content": "new"}}}}})
    node = next(n for n in out.model_dump()["nodes"] if n["id"] == "code_x")
    assert node["config"]["script"]["content"] == "new"


def test_new_code_sent_as_code_replaces_the_script():
    fg = Flowgram.model_validate({"nodes": [
        {"id": "start", "type": "start"},
        {"id": "code_x", "type": "code", "config": {"script": {"language": "python", "content": "old"}}},
        {"id": "end", "type": "end"}],
        "edges": [{"sourceNodeID": "start", "targetNodeID": "code_x"}, {"sourceNodeID": "code_x", "targetNodeID": "end"}]})
    out = object.__new__(code_agent.CodeAgent)._apply_edit_diff(
        fg, {"modified_nodes": {"code_x": {"config": {"code": "new", "language": "python"}}}})
    node = next(n for n in out.model_dump()["nodes"] if n["id"] == "code_x")
    assert node["config"]["script"]["content"] == "new" and node["config"]["code"] == "new"


def test_an_unfenced_edit_reply_is_read():
    # hosonshop, 2026-12-14: a plain {"action": "edit_flowgram", "diff": ...} reply has neither a
    # ```json fence nor a "flowgram"/"nodes" key, so the edit was dropped and reported as done.
    reply = '{\n "action": "edit_flowgram",\n "message": "m",\n "diff": {"modified_nodes": {"code_x": {"config": {"x": 1}}}}\n}'
    agent = object.__new__(code_agent.CodeAgent)
    agent._fix_disconnected_nodes = lambda data, task_context=None: data
    data = agent._parse_flowgram_from_response(reply, task_context="")
    assert data["diff"] == {"modified_nodes": {"code_x": {"config": {"x": 1}}}}
