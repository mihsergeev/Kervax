"""Маскирование секретов: адреса мониторов в ответах для учетки только для просмотра и строки,
которые присылают helper'ы ноды (команды кронов, строки логов, ошибки задач и воркеров)."""

import re
from typing import Any
from urllib.parse import unquote_plus, urlsplit, urlunsplit


_SECRET_PARAM = re.compile(r"(?i)(token|key|secret|pass|pwd|auth|sig|signature|session|sid|code|hash|jwt)")
_PROBE_URL = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)


def mask_target(target: str) -> str:
    """Прячет user:pass@ и значения секретных query-параметров, включая кодированные имена."""
    t = target or ""
    try:
        parts = urlsplit(t if "://" in t else "//" + t)
    except ValueError:
        # Неразбираемый адрес не должен возвращать пароль лишь из-за ошибки URL-парсера.
        return "***"
    netloc = parts.netloc
    if "@" in netloc:
        netloc = "***@" + netloc.rsplit("@", 1)[1]
    query = parts.query
    if query:
        query = "&".join(
            (k + "=***") if (sep and _SECRET_PARAM.search(unquote_plus(k))) else (k + sep + v)
            for k, sep, v in (x.partition("=") for x in query.split("&")))
    if (netloc, query) == (parts.netloc, parts.query):
        return t
    out = urlunsplit(parts._replace(netloc=netloc, query=query))
    return out if "://" in t else out.removeprefix("//")


def mask_probe_urls(message: str) -> str:
    """Keep the host and path of a request error without its credentials or query."""
    def redact(match: re.Match) -> str:
        target = match.group().split("#", 1)[0]
        address, query, _ = target.partition("?")
        return mask_target(address) + ("?***" if query else "")

    return _PROBE_URL.sub(redact, message)


# --- строки helper'ов: cron-setup, logerr-setup, queues-setup, workers-setup -----------------------
# Те же правила, что функция mask() в awk самих helper'ов (блок "secret mask" в agent/*-setup.sh):
# новые helper'ы прячут секрет на ноде, панель повторяет то же на приеме для отчетов старых версий.
# Имя ключа или флага остается, значение - ***. Повторный проход ничего не меняет.

_Q = r"""(?:"[^"]*"?|'[^']*'?"""
_MV = _Q + r"""|[^ "']+)"""  # значение: в кавычках (незакрытая - до конца) или слово
_MVD = _Q + r"""|[^ "'-][^ "']*)"""  # то же, но не флаг
_MB = r"""[ /"'=(;|&]"""  # что стоит перед именем программы
_A = "[a-z0-9]"
_TOKENS = [re.compile(r, re.I) for r in (
    r"([^a-z0-9_]gh[pousr]_)" + _A + "{20,}",
    r"([^a-z0-9_]github_pat_)[a-z0-9_]{20,}",
    r"([^a-z0-9_-]glpat-)[a-z0-9_-]{20,}",
    r"([^a-z0-9_-]xox[abposr]-)[a-z0-9-]{10,}",
    r"([^a-z0-9_-]sk-)[a-z0-9_-]{20,}",
    r"([^a-z0-9_][rs]k_(?:live|test)_)" + _A + "{16,}",
    r"(kvx_)[a-z0-9_-]{16,}",
    r"([^0-9][0-9]{6,}:)[a-z0-9_-]{30,}",
    r"(eyj)[a-z0-9_-]+\.eyj[a-z0-9_-]+\.[a-z0-9_-]+",
)]
_AWS = re.compile(r"(AKIA|ASIA)[0-9A-Z]{16}")
_PRIVKEY = re.compile(r"(-----begin [a-z ]*private key-----)[^*-]+(?:-----end [a-z ]*private key-----)?", re.I)
_URL_USER = re.compile(r"""(://[^/ :@"']*:)[^/ "']+@""")
_QUERY = re.compile(r"""([?&][a-z0-9_.%-]*(?:token|key|secret|password|passwd|pass|pwd|auth|signature|sig|credential|credentials)=)"""
                    r"""[^&# "']+""", re.I)
_BEARER = re.compile(r"((?:bearer|basic) +)([a-z0-9._~+/-]+=*)", re.I)
_SEGMENTS = (
    # -p<пароль> клиентов MySQL (-P и -port - порт)
    (re.compile(_MB + r"(?:mysql[a-z_-]*|mariadb[a-z_-]*|mydumper|myloader) [^;|&]*", re.I),
     re.compile(r"( -p)" + _MV), re.compile(r" -port")),
    # -a <пароль> redis-cli, valkey-cli, keydb-cli
    (re.compile(_MB + r"(?:redis|valkey|keydb)-cli [^;|&]*", re.I), re.compile(r"( -a +)" + _MVD), None),
    # -u user:pass curl и wget
    (re.compile(_MB + r"(?:curl|wget) [^;|&]*", re.I),
     re.compile(r"""( (?:-u|-U|--user|--proxy-user)(?: +|=)?["']?[^ :"']*:)[^ "']+"""), None),
)
_SSHPASS = re.compile("(" + _MB + r"sshpass +-p *)" + _MV)
_FLAG = re.compile(r"( --[a-z0-9-]*(?:pass|passwd|password|pwd|secret|token|apikey|api-key|access-key|secret-key|private-key|auth"
                   r"|credential|credentials) +)" + _MVD, re.I)
_FLAG_KEEP = re.compile(r"""^ --no-| +["']?/|key +["']?[~.]""")
# key = value. Ключ - целое слово (перед ним не буква, не цифра и не _.-): без этой границы поиск
# перебирал каждое начало внутри длинного слова, и строка в 2000 символов разбиралась секундами.
# Секретный ли ключ, решает _kv - как mkv() в awk helper'ов
_KV = re.compile(
    r"""(?<![a-z0-9_.\\-])([\\]?["']?[a-z0-9_.-]+)([\\]?["']?[ ]*(?:=>|[=:])[ ]*(?:(?:bearer|basic|token|digest) +)?)"""
    r"""([\\]?"[^"]*"?|[\\]?'[^']*'?|[^ "',;&]+)""", re.I)
_KV_WORD = re.compile(r"(?:pass|passwd|password|pwd|secret|token|apikey|api[_-]key|key|credential|credentials|authorization|auth"
                      r"|dsn)(?:[_.-][a-z0-9_.-]*)?$")
_KV_STRONG = re.compile(r"(?:pass|passwd|password|pwd|secret|token|apikey|api[_-]key|access[_-]key|private[_-]key|credential"
                        r"|credentials|authorization|dsn)(?:[_.-][a-z0-9_.-]*)?$")
_MAX_TEXT = 2000
_KV_NOT = re.compile(r"^(?:file|path|dir|type|name|count|len|length|min|max|ttl|timeout|expires|expiry|expiration|url|uri"
                     r"|endpoint|header|stdin|env|mode|policy|limit|size|hint|prompt|reset|required|enabled|changed|version"
                     r"|format|id|ids|field|column|pattern|rotation|age)$")
_KV_EMPTY = re.compile(r"^(?:yes|no|on|off|true|false|null|none|nil)$")


def _bearer(m: re.Match) -> str:
    v, after = m.group(2), m.string[m.end():m.end() + 1]
    if len(v) >= 8 and not re.match(r"[A-Za-z0-9]", after) and (
            re.search(r"[0-9+/=]", v) or len(re.findall(r"[A-Z]", v)) >= 2):
        return m.group(1) + "***"
    return m.group(0)


def _kv(m: re.Match) -> str | None:
    """Замена для key = value; None - не секрет (значение смотрится дальше, как в mkv() helper'ов)."""
    key, sep, val = m.group(1).lower(), m.group(2).lower(), m.group(3)
    k = re.sub(r"[^a-z0-9_.-]", "", key).lstrip("-")
    if not _KV_WORD.search(k):
        return None
    last = re.split(r"[_.-]", k)[-1]
    eq = "=" in sep
    if (_KV_NOT.match(last) or k == "pwd" or (k == "pass" and not eq)
            or (not _KV_STRONG.search(k) and (not eq or (k != "key" and not re.search(r"[_.-]key$", k)
                                                          and not k.endswith("auth"))))):
        return None
    # "using password: NO" у MySQL - пароля не было; *** - уже скрыт
    bare = re.sub(r"""[\\"')}]""", "", val.lower())
    if _KV_EMPTY.match(bare) or bare.startswith("***"):
        return None
    q = re.match(r"""[\\]?["']""", val)
    q = q.group(0) if q else ""
    close = q if q and len(val) > len(q) and val.endswith(q) else ""
    return m.group(1) + m.group(2) + q + "***" + close


def _kv_all(s: str) -> str:
    out, pos = [], 0
    while m := _KV.search(s, pos):
        rep = _kv(m)
        if rep is None:
            # --header='Authorization: token x': ключ header не секрет, а в значении - секрет
            out.append(s[pos:m.start(3)])
            pos = m.start(3)
            continue
        out.append(s[pos:m.start()] + rep)
        pos = m.end()
    out.append(s[pos:])
    return "".join(out)


def mask_secrets(text: Any) -> Any:
    """Строка helper'а без секретов: user:pass@ в адресе, token=/key=/sig= в query, Bearer и Basic,
    *PASSWORD*=, *SECRET*=, *TOKEN*=, *_KEY= (env-префикс, export, конфиг, JSON), флаг пароля со
    значением через пробел, -p у клиентов MySQL, -a у redis-cli, -u user:pass у curl и wget,
    sshpass -p, ключи AWS, приватные ключи, токены GitHub, GitLab, Slack, OpenAI, Stripe, Telegram
    и JWT. Не строка - как есть."""
    if not isinstance(text, str) or not text:
        return text
    # helper'ы присылают до 300 символов; длиннее 2000 (чужой или сломанный отчет) не разбирается целиком
    s = " " + text[:_MAX_TEXT]
    s = _PRIVKEY.sub(r"\1***", s)
    s = _URL_USER.sub(r"\1***@", s)
    s = _QUERY.sub(r"\1***", s)
    s = _BEARER.sub(_bearer, s)
    for rx in _TOKENS:
        s = rx.sub(r"\1***", s)
    s = _AWS.sub(r"\1***", s)
    for prog, rx, keep in _SEGMENTS:
        s = prog.sub(lambda seg, rx=rx, keep=keep: rx.sub(
            lambda m: m.group(0) if keep is not None and keep.match(m.group(0)) else m.group(1) + "***", seg.group(0)), s)
    s = _SSHPASS.sub(r"\1***", s)
    s = _FLAG.sub(lambda m: m.group(0) if _FLAG_KEEP.search(m.group(0).lower()) else m.group(1) + "***", s)
    s = _kv_all(s)
    return s[1:]


# поля отчета, где helper'ы присылают текст с ноды: блок extras -> путь до строк
_HELPER_TEXTS = {
    "cron": (("jobs", None, "cmd"),),
    "logerr": (("sources", None, "last"),),
    "queues": (("brokers", None, "failed", "err"),),
    "workers": (("daemons", None, "progs", None, "log"), ("daemons", None, "progs", None, "desc")),
}


def _mask_path(node: Any, path: tuple) -> None:
    if not path:
        return
    head, rest = path[0], path[1:]
    if head is None:
        for item in node if isinstance(node, list) else ():
            _mask_path(item, rest)
    elif isinstance(node, dict) and head in node:
        if rest:
            _mask_path(node[head], rest)
        else:
            node[head] = mask_secrets(node[head])


def clean_helper_report(rep: dict) -> None:
    """На приеме отчета агента: тексты helper'ов cron, logerr, queues и workers без секретов -
    helper старой версии на ноде прятал не все."""
    extras = rep.get("extras") if isinstance(rep, dict) else None
    if not isinstance(extras, dict):
        return
    for block, paths in _HELPER_TEXTS.items():
        for path in paths:
            _mask_path(extras.get(block), path)
