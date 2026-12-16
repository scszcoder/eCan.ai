"""A browser step signs in with the login file a skill names, as browser-use secrets."""
from agent.ec_skills.browser_node.site_login import login_secrets, read_login_file


def _site_file(tmp_path, text):
    p = tmp_path / "site.txt"
    p.write_text(text, encoding="utf-8")
    return str(p)


def test_owner_site_file_format(tmp_path):
    # The owner's hosonshop site.txt: URL line, then "user name:" / "pwd:" lines.
    path = _site_file(tmp_path, "https://hosonshop.com/alpha/#/orderManagement\n"
                                "user name: admin1\npwd: Pa:ss9@\n")
    assert read_login_file(path) == {"login_user": "admin1", "login_password": "Pa:ss9@"}


def test_secrets_are_scoped_to_the_site(tmp_path):
    path = _site_file(tmp_path, "账号：a\n密码：b\n")
    state = {"prompt_refs": {"login_files": {"https://www.hosonshop.com/alpha/": path}}}
    assert login_secrets(state) == {"*.hosonshop.com": {"login_user": "a", "login_password": "b"}}


def test_no_login_without_a_complete_file(tmp_path):
    assert login_secrets({"prompt_refs": {"login_files": {"x.com": _site_file(tmp_path, "user: a\n")}}}) == {}
    assert login_secrets({"prompt_refs": {"login_files": {"x.com": str(tmp_path / "missing.txt")}}}) == {}
    assert login_secrets({"prompt_refs": {}}) == {}
