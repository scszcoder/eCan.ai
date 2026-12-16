"""Sign a browser step into a site with a login file the owner gave.

hosonshop, 2026-12-13: the owner keeps the site's user name and password in a text file
(site.txt) and wants the skill to sign in with it. A skill names the file per site:
``state["prompt_refs"]["login_files"] = {"hosonshop.com": "C:/.../site.txt"}``. The
file is read only here, when the browser step starts, and its values go to browser-use
as secrets for that domain only: the model sees just the placeholders ``login_user``
and ``login_password``, and the password never enters the skill state or the logs.
"""
import re
from typing import Any, Dict, Optional
from urllib.parse import urlparse

USER_KEYS = ("user", "login", "account", "email", "账号", "用户")
PASSWORD_KEYS = ("pwd", "pass", "密码")


def read_login_file(path: str) -> Optional[Dict[str, str]]:
    """{"login_user", "login_password"} from lines like "user name: x" / "pwd: y", or None."""
    try:
        text = open(path, encoding="utf-8").read()
    except (OSError, UnicodeDecodeError):
        return None
    found: Dict[str, str] = {}
    for line in text.splitlines():
        parts = re.split(r"[:：=]", line, maxsplit=1)
        if len(parts) != 2:
            continue
        key, value = parts[0].strip().lower(), parts[1].strip()
        if not value or key.startswith("http"):
            continue
        if "login_password" not in found and any(k in key for k in PASSWORD_KEYS):
            found["login_password"] = value
        elif "login_user" not in found and any(k in key for k in USER_KEYS):
            found["login_user"] = value
    return found if len(found) == 2 else None


def _domain(site: str) -> str:
    host = urlparse(site if "//" in site else f"https://{site}").hostname or ""
    return host[4:] if host.startswith("www.") else host


def login_secrets(state: Any) -> Dict[str, Dict[str, str]]:
    """browser-use ``sensitive_data``: {"*.<domain>": {...}} for each readable login file."""
    pr = state.get("prompt_refs") if isinstance(state, dict) else None
    files = pr.get("login_files") if isinstance(pr, dict) else None
    secrets: Dict[str, Dict[str, str]] = {}
    for site, path in (files or {}).items() if isinstance(files, dict) else ():
        domain = _domain(str(site))
        login = read_login_file(str(path)) if domain else None
        if login:
            secrets[f"*.{domain}"] = login
    return secrets
