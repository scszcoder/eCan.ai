"""A spreadsheet attached to a chat message is kept on this computer and described to the skill builder."""
import base64
import os

from agent.skill_editor.local_files import describe_local_files, save_attachments


def _att(name, data):
    return {"name": name, "content": "data:text/csv;base64," + base64.b64encode(data).decode()}


def test_attached_sheet_is_saved_and_described(tmp_path):
    folder = str(tmp_path / "John Doe" / "s1")                 # a user folder with a space in it
    paths = save_attachments([_att("chips.csv", b"part,qty\nSTM32F103,100\n")], folder)
    text = describe_local_files(["use the attached list"], paths)
    assert text.startswith("## LOCAL FILES") and paths[0] in text and "STM32F103" in text


def test_names_cannot_leave_the_folder_and_bad_entries_are_skipped(tmp_path):
    folder = str(tmp_path / "s1")
    paths = save_attachments([_att("..\\..\\evil.csv", b"x"), _att("..", b"x"), {"name": "a.csv", "content": "C:/x"}, None], folder)
    assert len(paths) == 1 and os.path.dirname(os.path.abspath(paths[0])) == os.path.abspath(folder)


def test_no_files_no_block():
    assert save_attachments(None, "unused") == [] and describe_local_files(iter(["hello"])) == ""
