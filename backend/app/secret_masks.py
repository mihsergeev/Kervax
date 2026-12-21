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
# JWT с начала слова и с ограничением длины частей: без них строка из "eyj" подряд разбиралась за
# квадрат длины
_TOKENS = [re.compile(r, re.I) for r in (
    r"([^a-z0-9_]gh[pousr]_)" + _A + "{20,}",
    r"([^a-z0-9_]github_pat_)[a-z0-9_]{20,}",
    r"([^a-z0-9_-]glpat-)[a-z0-9_-]{20,}",
    r"([^a-z0-9_-]xox[abposr]-)[a-z0-9-]{10,}",
    r"([^a-z0-9_-]sk-)[a-z0-9_-]{20,}",
    r"([^a-z0-9_][rs]k_(?:live|test)_)" + _A + "{16,}",
    r"(kvx_)[a-z0-9_-]{16,}",
    r"([^0-9][0-9]{6,}:)[a-z0-9_-]{30,}",
    r"([^a-z0-9_-]eyj)[a-z0-9_-]{1,512}\.eyj[a-z0-9_-]{1,512}\.[a-z0-9_-]{1,512}",
)]
_AWS = re.compile(r"(AKIA|ASIA)[0-9A-Z]{16}")
_PRIVKEY = re.compile(r"(-----begin [a-z ]*private key-----)[^*-]+(?:-----end [a-z ]*private key-----)?", re.I)
_URL_USER = re.compile(r"""(://[^/ :@"']*:)[^/ "']+@""")
_QUERY = re.compile(r"""([?&][a-z0-9_.%-]*(?:token|key|secret|password|passwd|pass|passphrase|pwd|auth|signature|sig"""
                    r"""|credential|credentials)=)[^&# "']+""", re.I)
_HOOKS = (re.compile(r"""(hooks\.slack\.com/(?:services|workflows|triggers)/)[^ "'?#]+""", re.I),
          re.compile(r"""(discord(?:app)?\.com/api/webhooks/)[^ "'?#]+""", re.I))
_COOKIE = re.compile(r"""([^a-z0-9_-](?:set-)?cookie *: *)[^ "'][^"']*""", re.I)
_BEARER = re.compile(r"((?:bearer|basic) +)([a-z0-9._~+/-]+=*)", re.I)
# (программа, флаг с паролем: группа 1 остается, исключение) - флаги с регистром как написаны
_SEGMENTS = tuple((re.compile(_MB + p + r" [^;|&]*", re.I), re.compile(r), re.compile(x) if x else None) for p, r, x in (
    # -p<пароль> клиентов MySQL (-P и -port - порт)
    (r"(?:mysql[a-z_-]*|mariadb[a-z_-]*|mydumper|myloader)", r"( -p)" + _MV, r" -port"),
    # -a <пароль> redis-cli, valkey-cli, keydb-cli
    (r"(?:redis|valkey|keydb)-cli", r"( -a +)" + _MVD, None),
    # -u user:pass curl и wget
    (r"(?:curl|wget)", r"""( (?:-u|-U|--user|--proxy-user)(?: +|=)?["']?[^ :"']*:)[^ "']+""", None),
    # -b cookie у curl (без "=" - файл с cookie)
    (r"curl", r"( (?:-b|--cookie)(?: +|=))" + _MVD, r" (?:-b|--cookie)(?: +|=)[^=]*$"),
    (r"(?:mongo[a-z]*|(?:docker|podman|nerdctl|buildah) +login)", r"( -p +)" + _MVD, None),
    (r"(?:zip|unzip|zipcloak)", r"( -P +)" + _MVD, None),
    (r"7z[ar]?", r"( -p)" + _MV, None),
    (r"openssl", r"""( -pass(?:in|out)? +["']?pass:)[^ "']+""", None),
    (r"openssl", r"( -[kK] +)" + _MVD, None),
    (r"(?:smbclient|rpcclient|smbcacls|smbget)", r"""( (?:-U|--user)(?: +|=)["']?[^ %"']*%)[^ "']+""", None),
    (r"lftp", r"""( -u +["']?[^ ,"']*,)[^ "']+""", None),
    (r"ldap[a-z]*", r"( -w +)" + _MVD, None),
    # htpasswd -b файл пользователь пароль, -nb пользователь пароль
    (r"htpasswd", r"( -[a-mo-zA-Z]*b[a-mo-zA-Z]* +[^ ]+ +[^ ]+ +)" + _MV, None),
    (r"htpasswd", r"( -[a-zA-Z]*(?:n[a-zA-Z]*b|b[a-zA-Z]*n)[a-zA-Z]* +[^ ]+ +)" + _MV, None),
))
_SSHPASS = re.compile("(" + _MB + r"sshpass +-p *)" + _MV)
_FLAG = re.compile(r"( --?[a-z0-9-]*(?:pass|passwd|password|passphrase|pwd|secret|token|apikey|api-key|access-key|secret-key"
                   r"|private-key|auth|credential|credentials) +)" + _MVD, re.I)
# --no-password, --bypass x, путь, файл ключа, env:/file:/fd: (где лежит пароль), уже скрытое pass:***
_FLAG_KEEP = re.compile(r"""^ --?no-|^ --?[a-z0-9-]*bypass |key +["']?[~.]| +["']?(?:/|(?:env|file|fd):|pass:\*)""")
# key = value. Ключ - целое слово (перед ним не буква, не цифра и не _.-): без этой границы поиск
# перебирал каждое начало внутри длинного слова, и строка разбиралась секундами.
# Секретный ли ключ, решает _kv_key - как mkv() в awk helper'ов
_KV = re.compile(
    r"""(?<![a-z0-9_.\\-])([\\]?["']?[a-z0-9_.-]+)([\\]?["']?[ ]*(?:=>|[=:])[ ]*((?:bearer|basic|token|digest) +)?)"""
    r"""([\\]?"[^"]*"?|[\\]?'[^']*'?|[^ "',;&]+)""", re.I)
_W = (r"pass|passwd|password|passwords|passphrase|pwd|secret|secrets|token|apikey|api[_-]key|credential|credentials"
      r"|authorization|dsn")
_KV_WORD = re.compile(r"(?:" + _W + r"|key|auth)[0-9]*(?:[_.-][a-z0-9_.-]*)?$")
_KV_STRONG = re.compile(r"(?:" + _W + r"|access[_-]key|private[_-]key)[0-9]*(?:[_.-][a-z0-9_.-]*)?$")
_MAX_TEXT = 600  # helper'ы присылают до 300 символов
_MAX_ITEMS = 500  # строк с текстом на блок helper'а: лишние отбрасываются
_KV_NOT = re.compile(r"^(?:file|path|dir|type|name|count|len|length|min|max|ttl|timeout|expires|expiry|expiration|url|uri"
                     r"|endpoint|header|stdin|env|mode|policy|limit|size|hint|prompt|reset|required|enabled|changed|version"
                     r"|format|id|ids|field|column|pattern|rotation|age)$")
_KV_EMPTY = re.compile(r"^(?:yes|no|on|off|true|false|null|none|nil)$")
_CNTRL = re.compile(r"[\x00-\x1f\x7f]")
_TAIL_WORD = re.compile(r" +[A-Za-z0-9][A-Za-z0-9_.~+/-]*=*")


def _bearer(m: re.Match) -> str:
    v, after = m.group(2), m.string[m.end():m.end() + 1]
    if len(v) >= 8 and not re.match(r"[A-Za-z0-9]", after) and (
            re.search(r"[0-9+/=]", v) or len(re.findall(r"[A-Z]", v)) >= 2):
        return m.group(1) + "***"
    return m.group(0)


def _kv_key(m: re.Match) -> str | None:
    """Ключ key = value в нижнем регистре, если его значение - секрет, иначе None."""
    sep = m.group(2)
    k = re.sub(r"[^a-z0-9_.-]", "", m.group(1).lower()).lstrip("-")
    eq = "=" in sep
    if (not _KV_WORD.search(k) or _KV_NOT.match(re.split(r"[_.-]", k)[-1]) or k == "pwd" or (k == "pass" and not eq)
            or (not _KV_STRONG.search(k) and (not eq or (k != "key" and not re.search(r"[_.-]key$", k)
                                                          and not k.endswith("auth"))))):
        return None
    return k


def _tail(line: str, a: str, k: str) -> tuple[str, int] | None:
    """Что могло остаться от секрета после слова, взятого в значение (маска старых helper'ов тоже
    брала одно слово), как mtail() в awk: остаток значения в кавычках, когда кавычки строки не
    парные (password: *** two" -> password: ***"), или похожее на токен слово после auth-ключа
    (Authorization: *** <токен> - в значение ушло "Bearer"; после других ключей дальше команда).
    (что поставить после ***, сколько текста заменить) или None."""
    for c in ('"', "'"):
        mt = re.match(" [^%s]+%s" % (c, c), a)
        if mt and len(mt.group()) <= 200 and line.count(c) % 2:
            return c, len(mt.group())
    mt = _TAIL_WORD.match(a) if "auth" in k else None
    if not mt:
        return None
    n = mt.end()
    w = mt.group().lstrip(" ")
    if a[n:n + 1] not in ("", " ", '"', "'", ",", ";"):
        return None
    q = w.rstrip("=")
    # путь (bin/x-2024.sh) не токен: с / только base64 с + или = в конце
    if len(q) < 8 or ("/" in w and not ("+" in w or w.endswith("="))) or not (
            len(q) >= 20 or re.search(r"[0-9+=]", w) or len(re.findall(r"[A-Z]", w)) >= 2):
        return None
    return a[:n - len(w)] + "***", n


def _kv_all(s: str) -> str:
    out, pos = [], 0
    while m := _KV.search(s, pos):
        k, val = _kv_key(m), m.group(4)
        # "using password: NO" у MySQL - пароля не было; ***... - уже скрыт
        bare = re.sub(r"""[\\"')}]""", "", val.lower())
        if k is None or (val != "***" and (_KV_EMPTY.match(bare) or bare.startswith("***"))):
            # --header='Authorization: token x': ключ header не секрет, а в значении - секрет
            out.append(s[pos:m.start(4)])
            pos = m.start(4)
            continue
        q = re.match(r"""[\\]?["']""", val)
        q = q.group(0) if q else ""
        if q:
            close = q if len(val) > len(q) and val.endswith(q) else ""
            out.append(s[pos:m.start()] + m.group(1) + m.group(2) + q + "***" + close)
            pos = m.end()
            continue
        # слово значения, скрытое сейчас или раньше: что могло остаться от секрета после него
        out.append(s[pos:m.start()] + m.group(1) + m.group(2) + "***")
        pos = m.end()
        t = None if m.group(3) else _tail("".join(out) + s[pos:], s[pos:], k)
        if t:
            out.append(t[0])
            pos += t[1]
    out.append(s[pos:])
    return "".join(out)


def _segment(seg: re.Match, rx: re.Pattern, keep: re.Pattern | None) -> str:
    return rx.sub(lambda m: m.group(0) if keep is not None and keep.match(m.group(0)) else m.group(1) + "***",
                  seg.group(0))


def mask_secrets(text: Any) -> Any:
    """Строка helper'а без секретов: user:pass@ в адресе, token=/key=/sig= в query, Bearer и Basic,
    *PASSWORD*=, *SECRET*=, *TOKEN*=, *_KEY=, *PASSPHRASE* (env-префикс, export, конфиг, JSON), флаг
    пароля со значением через пробел, -p у клиентов MySQL и Mongo и docker login, -a у redis-cli,
    -u user:pass и -b у curl, Cookie:, sshpass -p, zip -P, 7z -p, openssl pass:, smbclient -U,
    lftp -u, ldapsearch -w, htpasswd -b, вебхуки Slack и Discord, ключи AWS, приватные ключи, токены
    GitHub, GitLab, Slack, OpenAI, Stripe, Telegram и JWT, след маски старых helper'ов. Строка длиннее
    _MAX_TEXT теряет слово, на котором обрезана. Не строка - как есть."""
    if not isinstance(text, str) or not text:
        return text
    s = text[:_MAX_TEXT + 1]
    s = _CNTRL.sub(" ", s)
    if len(text) > _MAX_TEXT:
        s = s[:s.rfind(" ") + 1]
    s = " " + s
    s = _PRIVKEY.sub(r"\1***", s)
    s = _URL_USER.sub(r"\1***@", s)
    s = _QUERY.sub(r"\1***", s)
    for rx in _HOOKS:
        s = rx.sub(r"\1***", s)
    s = _COOKIE.sub(r"\1***", s)
    s = _BEARER.sub(_bearer, s)
    for rx in _TOKENS:
        s = rx.sub(r"\1***", s)
    s = _AWS.sub(r"\1***", s)
    for prog, rx, keep in _SEGMENTS:
        s = prog.sub(lambda seg, rx=rx, keep=keep: _segment(seg, rx, keep), s)
    s = _SSHPASS.sub(r"\1***", s)
    s = _FLAG.sub(lambda m: m.group(0) if _FLAG_KEEP.search(m.group(0).lower()) else m.group(1) + "***", s)
    s = _kv_all(s)
    return s.strip(" ")


# поля отчета, где helper'ы присылают текст с ноды: блок extras -> (путь до списка строк, None -
# список, поля строки с текстом)
_HELPER_TEXTS = {
    "cron": (("jobs",), (("cmd",),)),
    "logerr": (("sources",), (("last",),)),
    "queues": (("brokers",), (("failed", "err"),)),
    "workers": (("daemons", None, "progs"), (("log",), ("desc",))),
}


def _mask_fields(item: Any, fields: tuple) -> None:
    for f in fields:
        node = item
        for k in f[:-1]:
            node = node.get(k) if isinstance(node, dict) else None
        if isinstance(node, dict) and f[-1] in node:
            node[f[-1]] = mask_secrets(node[f[-1]])


def _walk(node: Any, path: tuple, fields: tuple, left: list[int]) -> None:
    """Строки списка по пути: не больше left[0] на весь блок, лишние отбрасываются - злая нода не
    займет прием разбором тысяч строк."""
    lst = node.get(path[0]) if isinstance(node, dict) else None
    if not isinstance(lst, list):
        return
    if len(path) > 1:  # (список, None, вложенный список)
        n = 0
        for item in lst:
            if left[0] <= 0:
                break
            _walk(item, path[2:], fields, left)
            n += 1
        del lst[n:]
        return
    del lst[max(left[0], 0):]
    left[0] -= len(lst)
    for item in lst:
        _mask_fields(item, fields)


def clean_helper_report(rep: dict) -> None:
    """На приеме отчета агента: тексты helper'ов cron, logerr, queues и workers без секретов -
    helper старой версии на ноде прятал не все."""
    extras = rep.get("extras") if isinstance(rep, dict) else None
    if not isinstance(extras, dict):
        return
    for block, (path, fields) in _HELPER_TEXTS.items():
        _walk(extras.get(block), path, fields, [_MAX_ITEMS])
