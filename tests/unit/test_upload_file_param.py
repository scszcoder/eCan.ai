"""upload_file accepts the path under "file_path" too (hosonshop previews, 2026-12-13)."""
from agent.ec_skills.browser_use_extension.extension_tools_service import UploadFileAction


def test_file_path_is_taken_as_path():
    assert UploadFileAction.model_validate({"index": 4232, "file_path": "C:/a.jpg"}).path == "C:/a.jpg"
    assert UploadFileAction.model_validate({"index": 1, "path": "C:/b.jpg"}).path == "C:/b.jpg"
    assert "path" in UploadFileAction.model_json_schema()["properties"]
