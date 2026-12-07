"""Credential-bearing checks require a server assigned by a panel user."""

from urllib.parse import urlsplit

from app.deps import user_sections


def token_site_groups(user) -> list[str] | None:
    if "sites" not in user_sections(user):
        return []
    return list(user.site_groups) if user.site_groups else None


def site_group_allowed(groups: list[str] | None, check) -> bool:
    return groups is None or (check.group_name or "") in groups


def requires_trusted_server(check) -> bool:
    if getattr(check, "http_headers", "") or (getattr(check, "auth_method", "") == "basic" and (
            getattr(check, "auth_user", "") or getattr(check, "auth_pass", ""))):
        return True
    target = (check.target or "").strip()
    try:
        url = urlsplit(target if "://" in target else "//" + target)
    except ValueError:
        return True
    paths = getattr(check, "extra_paths", None) or []
    return bool("@" in url.netloc or url.query or any(isinstance(p, str) and "?" in p for p in paths))


def web_services(raw) -> list[dict]:
    """web_services из отчета агента в том виде, в каком их читают все: элементы - словари, kind и
    source - строки, sites - список строк. Отчет одной ноды с {"sites": 5} или {"sites": [1]}
    иначе ронял привязку локальных проверок на каждом тике и отвечал 500 в мастере мониторов для
    всего парка. Нормализуется при приеме отчета; читатели все равно идут через report_sites."""
    out = []
    for w in raw if isinstance(raw, list) else []:
        if not isinstance(w, dict):
            continue
        x = dict(w)
        for k in ("kind", "source"):
            if k in x and not isinstance(x[k], str):
                x[k] = ""
        if "sites" in x:
            x["sites"] = [s for s in x["sites"] if isinstance(s, str)] if isinstance(x["sites"], list) else []
        out.append(x)
    return out


def report_sites(rep) -> list[tuple[dict, str]]:
    """Пары (веб-сервер, домен как прислал агент) из отчета; кривое пропускается."""
    raw = rep.get("web_services") if isinstance(rep, dict) else None
    return [(w, s) for w in web_services(raw) for s in w.get("sites") or []]


def target_host(target: str) -> str:
    if not isinstance(target, str):
        return ""
    target = target.strip()
    try:
        return (urlsplit(target if "://" in target else "//" + target).hostname or "").rstrip(".")
    except ValueError:
        return ""


def trusted_server(check) -> int | None:
    # Only the user's explicit dependency, never a server picked from agent inventory.
    return check.parent_server_id if check.parent_mode == "server" else None


def server_allowed(check, server) -> bool:
    return not requires_trusted_server(check) or (
        trusted_server(check) == server.id and site_group_allowed(server.token_site_groups, check)
    )


def uses_agent(check) -> bool:
    return bool(check.probe_local and (trusted_server(check) or not requires_trusted_server(check)))


def explain_panel_fallback(check, outcome) -> None:
    if check.probe_local and not uses_agent(check) and outcome.status == "down":
        outcome.message += " · для проверки с учетными данными изнутри укажите сервер в зависимостях монитора"
