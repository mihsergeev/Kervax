"""Маскирование секретов: адреса мониторов в ответах для учетки только для просмотра и строки,
которые присылают helper'ы ноды (команды кронов, строки логов, ошибки задач и воркеров)."""

import html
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
    r"([^a-z0-9_-]eyj)[a-z0-9_-]{1,600}\.eyj[a-z0-9_-]{1,600}\.[a-z0-9_-]{1,600}",
)]
_AWS = re.compile(r"(AKIA|ASIA)[0-9A-Z]{16}")
_PRIVKEY = re.compile(r"(-----begin [a-z ]*private key-----)[^*-]+(?:-----end [a-z ]*private key-----)?", re.I)
_URL_USER = re.compile(r"""(://[^/ :@"']*:)[^/ ,]+@""")
# адрес с отрезанным концом (строку обрезали до "@"). Порт - не пароль, если за ним не многоточие;
# $PORT, {port} и *** - тоже. Только для текстов подов (_mask, pod):
# helper'ы такой конец не узнают, а в команде крона ssh://host:group/a и /b стали бы одним ключом заглушки
_URL_CUT = re.compile(r"""(://[^/ :@"'\[]*:)(?![$%{<*]|port(?:$|[/\s])|[0-9]{1,5}(?:$|[^\w.…]|\.(?:$|[^.])))[^ "'@]+""")
_SCHEME = re.compile(r"[a-z][a-z0-9+.-]{0,20}$", re.I)
# docker://nginx:latest - образ и тег, file://C:/x - путь: пароля там нет
_URL_NO_PASS = re.compile(r"(?:docker.*|oci|containerd|cri-o|podman|image|file)$", re.I)
# у адреса сайта двоеточие и до пяти цифр - порт, и когда строку обрезали (http://x:8080...)
_URL_SITE = re.compile(r"(?:https?|wss?|tcp[46]?|udp[46]?|grpc)$", re.I)
_PORT_HEAD = re.compile(r"[0-9]{1,5}(?!\w)")
_QUERY = re.compile(r"""([?&][a-z0-9_.%-]*(?:token|key|secret|password|passwd|pass|passphrase|pwd|auth|signature|sig"""
                    r"""|credential|credentials)=)[^&# "']+""", re.I)
_HOOKS = (re.compile(r"""(hooks\.slack\.com/(?:services|workflows|triggers)/)[^ "'?#]+""", re.I),
          re.compile(r"""(discord(?:app)?\.com/api/webhooks/)[^ "'?#]+""", re.I))
# у cookie всегда имя=значение: "invalid cookie: name is empty" - текст ошибки
_COOKIE = re.compile(r"""([^a-z0-9_-](?:set-)?cookie *: *)[^ "'=;]+=[^"']*""", re.I)
# в заголовке команды (curl -H "Cookie: X") секрет и без "="
_COOKIE_HEAD = re.compile(r"""( (?:-H|--header)(?: +|=)?\\?["']?(?:set-)?cookie *: *)[^ "'][^"']*""", re.I)
# что прежняя маска оставляла от -b "a=1; sid=X": она кончала команду на ; внутри кавычек
_COOKIE_LEFT = re.compile(r"""( (?:-b|--cookie)(?: +|=)\*\*\*)(?:; *[^ ;="']+=[^ ;"']*)*; *[^ ;="']+=[^ ;"']+;? *["']""")
# user:пароль@tcp(db:3306)/app - адрес базы у драйвера MySQL для Go, схемы :// у него нет
_DSN_NET = re.compile(r"@(?:tcp|udp|unix)[46]?\(", re.I)
_BEARER = re.compile(r"((?:bearer|basic) +)([a-z0-9._~+/-]+=*)", re.I)
# команда curl до ; | & - знаки внутри кавычек (-b "a=1; b=2", -d "a\"b;c") ее не кончают. Кавычка с \ внутри и
# без пары - до конца строки: иначе каждый следующий curl искал бы ей пару заново
_MC = r"""(?:"[^"\\]*"|"[^"\\]*(?:\\.[^"\\]*)+(?:"|\\?$)|'[^']*'|[^;|&"'])*(?:["'][^;|&]*)?"""
_CURL = (
    # -u user:pass curl и wget
    (r"(?:curl|wget)", r"""( (?:-u|-U|--user|--proxy-user)(?: +|=)?["']?[^ :"']*:)[^ "']+""", None),
    # -b cookie у curl (без "=" - файл с cookie)
    (r"curl", r"( (?:-b|--cookie)(?: +|=))" + _MVD, r" (?:-b|--cookie)(?: +|=)[^=]*$"),
)
# (программа, флаг с паролем: группа 1 остается, исключение) - флаги с регистром как написаны
_SEGMENTS = tuple((re.compile(_MB + p + " " + (_MC if "curl" in p else "[^;|&]*"), re.I), re.compile(r), re.compile(x) if x else None) for p, r, x in (
    # -p<пароль> клиентов MySQL (-P и -port - порт)
    (r"(?:mysql[a-z_-]*|mariadb[a-z_-]*|mydumper|myloader)", r"( -p)" + _MV, r" -port"),
    # -a <пароль> redis-cli, valkey-cli, keydb-cli
    (r"(?:redis|valkey|keydb)-cli", r"( -a +)" + _MVD, None),
    *_CURL,
    (r"(?:mongo[a-z]*|(?:docker|podman|nerdctl|buildah) +login)", r"( -p +)" + _MVD, None),
    (r"(?:zip|unzip|zipcloak)", r"( -P +)" + _MVD, None),
    (r"7z[ar]?", r"( -p)" + _MV, None),
    # openssl pass: - в кавычках вокруг pass: закрывающая кавычка остается (группа 2)
    (r"openssl", r"""( -pass(?:in|out)? +"pass:)[^"]*(")""", None),
    (r"openssl", r"""( -pass(?:in|out)? +'pass:)[^']*(')""", None),
    (r"openssl", r"""( -pass(?:in|out)? +["']?pass:)""" + _MV, None),
    (r"openssl", r"( -[kK] +)" + _MVD, r""" -[kK] +["']?(?:env|file|fd):"""),
    (r"(?:smbclient|rpcclient|smbcacls|smbget)", r"""( (?:-U|--user)(?: +|=)["']?[^ %"']*%)[^ "']+""", None),
    (r"lftp", r"""( -u +["']?[^ ,"']*,)[^ "']+""", None),
    (r"ldap[a-z]*", r"( -w *)" + _MVD, None),
    # htpasswd -b файл пользователь пароль, -nb пользователь пароль
    (r"htpasswd", r"( -[a-mo-zA-Z]*b[a-mo-zA-Z]* +[^ ]+ +[^ ]+ +)" + _MV, None),
    (r"htpasswd", r"( -[a-zA-Z]*(?:n[a-zA-Z]*b|b[a-zA-Z]*n)[a-zA-Z]* +[^ ]+ +)" + _MV, None),
))
_SSHPASS = re.compile("(" + _MB + r"sshpass +-p *)" + _MV)
_FLAG = re.compile(r"( --?[a-z0-9-]*(?:pass|passwd|password|passphrase|pwd|secret|token|apikey|api-key|access-key|secret-key"
                   r"|private-key|auth|credential|credentials) +)" + _MVD, re.I)
# --no-password, --ask-pass и --skip-password (флаги без значения), --bypass x, путь, файл ключа, env:/file:/fd: (где лежит пароль), уже скрытое pass:***
_FLAG_KEEP = re.compile(r"""^ --?no-|^ --?(?:ask|skip)-|^ --?[a-z0-9-]*bypass |key +["']?[~.]| +["']?(?:/|(?:env|file|fd):|pass:\*)""")
# key = value. Ключ - целое слово (перед ним не буква, не цифра и не _.-): без этой границы поиск
# перебирал каждое начало внутри длинного слова, и строка разбиралась секундами.
# Секретный ли ключ, решает _kv_key - как mkv() в awk helper'ов
_KV = re.compile(
    r"""(?<![a-z0-9_.\\-])([\\]?["']?[a-z0-9_.-]+)([\\]?["']?[ ]*(?:=>|[=:])[ ]*((?:bearer|basic|token|digest) +)?)"""
    r"""([\\]?"[^"]*"?|[\\]?'[^']*'?|[^ "',;&]+)""", re.I)
_W = (r"pass|passwd|password|passwords|passphrase|pwd|secret|secrets|token|apikey|api[_-]key|credential|credentials"
      r"|authorization|dsn")
_KV_WORD = re.compile(r"(?:" + _W + r"|key|auth)[0-9]*(?:[_.-][a-z0-9_.-]*)?$")
_KV_STRONG = re.compile(r"(?:" + _W + r"|secret[_-]?key|access[_-]?key|private[_-]?key)[0-9]*(?:[_.-][a-z0-9_.-]*)?$")
_MAX_TEXT = 600  # helper'ы присылают до 300 символов
_MAX_ITEMS = 500  # строк с текстом на блок helper'а: у лишних текст стирается, сама строка остается
# и символов на блок: злая строка в 600 символов разбирается до 2 мс, 2500 таких - 5 с приема. У
# каждого блока свой бюджет: длинные команды кронов не стирают строки логов, ошибки задач и воркеров
_MAX_CHARS = 100_000
_KV_NOT = re.compile(r"^(?:file|path|dir|type|name|count|len|length|min|max|ttl|timeout|expires|expiry|expiration|url|uri"
                     r"|endpoint|header|stdin|env|mode|policy|limit|size|hint|prompt|reset|required|enabled|changed|version"
                     r"|format|id|ids|field|column|pattern|rotation|age)$")
_KV_EMPTY = re.compile(r"^(?:yes|no|on|off|true|false|null|none|nil|loaded)$")  # privateKey: loaded from disk
_CNTRL = re.compile(r"[\x00-\x1f\x7f]")
_TAIL_WORD = re.compile(r" +[A-Za-z0-9][A-Za-z0-9_.~+/-]*=*")
_QUOTE_TAIL = {c: re.compile(r"\*\*\* [^ %s]+%s(?=[ ,;)]|$)" % (c, c)) for c in ('"', "'")}
_CUT_SIGN = re.compile(r"[^A-Za-z0-9][A-Za-z0-9]*$")
# vault login <token>: первое слово после флагов, если это не key=value
_VAULT = re.compile("(" + _MB + r"""vault +login(?: +-[^ ]+)* +)[^- ="'][^ ="']*(?= |$)""")
# echo <...> | sudo -S и printf <...> | sudo -S: все, что печатает echo (после его флагов) или
# printf, | в кавычках тоже; sudo -S ... <<< <пароль>: here-string
_SUDO_FLAGS = r"sudo +(?:-[A-Za-z]+ +(?:[a-z_][a-z0-9_-]* +)?)*(?:-[A-Za-z]*S[A-Za-z]*|--stdin)"
_SUDO_S = re.compile("(" + _MB + r"(?:echo +(?:-[neE]+ +)*|printf +))"
                     r"""(?:"[^"]*"|'[^']*'|[^|;&"'])*(?:"[^"]*"|'[^']*'|[^|;&"' ])"""
                     r"(?= *[|] *" + _SUDO_FLAGS + "(?: |$))")
# here-string: после <<< в команде sudo с -S или --stdin (в той же команде - после последнего | ; &)
_HERE_SEP = re.compile(r"[|;&][^|;&]*$")
_HERE_SUDO = re.compile(_MB + "sudo ")
_HERE_FLAG = re.compile(r" (?:-[A-Za-z]*S[A-Za-z]*|--stdin) ")
# все до ; | & вне кавычек или до конца строки, незакрытая кавычка - до конца строки
_HERE_VAL = re.compile(r"""(?:"[^"]*"|'[^']*'|[^|;&"'])*(?:"[^"]*|'[^']*)?""")
# response= заголовка Authorization: Digest: хеш, которым проверяют пароль; response= в другом
# месте лога - не он
_DIGEST = re.compile(r"""authorization["']? *[:=] *["']?digest """, re.I)
_DIGEST_RESP = re.compile(r"[^|;&]*[ ,]response *= *", re.I)
_DIGEST_WORD = re.compile(r"""[^ ,"']+""")


def _dsn(s: str) -> str:
    """Пароль - от первого ":" слова до "@tcp(": в нем самом бывают и @, и :, и /."""
    out, pos = [], 0
    for m in _DSN_NET.finditer(s):
        b = s[pos:m.start()]
        c = b.find(":", max(map(b.rfind, " \"'")) + 1)
        if 0 <= c < len(b) - 1 and not b.endswith(":***"):
            b = b[:c + 1] + "***"
        out += b, m.group()
        pos = m.end()
    return "".join(out) + s[pos:]


def _url_cut(m: re.Match) -> str:
    sch = _SCHEME.search(m.string[max(0, m.start() - 21):m.start()])
    s = sch.group() if sch else ""
    if _URL_NO_PASS.match(s) or (_URL_SITE.match(s) and _PORT_HEAD.match(m.group()[len(m.group(1)):])):
        return m.group()
    return m.group(1) + "***"


def _bearer(m: re.Match) -> str:
    v, after = m.group(2), m.string[m.end():m.end() + 1]
    if len(v) >= 8 and not re.match(r"[A-Za-z0-9]", after) and (
            re.search(r"[0-9+/=]", v) or len(re.findall(r"[A-Z]", v)) >= 2):
        return m.group(1) + "***"
    return m.group(0)


def _tokenish(w: str) -> bool:
    """Похоже на токен, как в mtail(): от 8 знаков (без = в конце) и 20 знаков, цифра, + = или две
    заглавные; с / - только base64 с + или = в конце (bin/x-2024.sh - путь)."""
    q = w.rstrip("=")
    return not (len(q) < 8 or ("/" in w and not ("+" in w or w.endswith("="))) or not (
        len(q) >= 20 or re.search(r"[0-9+=]", w) or len(re.findall(r"[A-Z]", w)) >= 2))


def _kv_key(m: re.Match) -> str | None:
    """Ключ key = value в нижнем регистре, если его значение - секрет, иначе None. "auth: x" -
    только когда x похоже на токен (auth: failed, auth: none остаются); значение Digest - его
    параметры (username=, realm=), response= скрыл _digest()."""
    sep, val = m.group(2), m.group(4)
    k = re.sub(r"[^a-z0-9_.-]", "", m.group(1).lower()).lstrip("-")
    eq = "=" in sep
    weak = not eq and k.endswith("auth") and not _KV_STRONG.search(k)
    if (not _KV_WORD.search(k) or _KV_NOT.match(re.split(r"[_.-]", k)[-1]) or k == "pwd" or (k == "pass" and not eq)
            or (not weak and not _KV_STRONG.search(k) and (not eq or (k != "key" and not re.search(r"[_.-]key$", k)
                                                                      and not k.endswith("auth"))))):
        return None
    if m.group(3) and m.group(3).lower().startswith("digest") and "=" in val:
        return None
    if weak and val != "***" and ("*" in val or not _tokenish(val)):
        return None
    return k


def _tail(line: str, a: str, k: str, sep: str) -> tuple[str, int] | None:
    """Что могло остаться от секрета после слова, взятого в значение (маска старых helper'ов тоже
    брала одно слово), как mtail() в awk: остаток значения в кавычках, когда кавычки строки не
    парные (password: *** two" -> password: ***"), следующее слово после заголовка Authorization
    (оно целиком - учетные данные: в значение ушло "Bearer"), после "token:" и других auth-ключей -
    похожее на токен слово (после других ключей дальше команда), после "key =***" - значение в
    кавычках, которое шло после "=>" (старая маска взяла в значение ">"). (что поставить после ***,
    сколько текста заменить) или None."""
    if re.fullmatch(r"""[\\]?["']? +=""", sep) and (mt := re.match(r""" +(?:"[^"]*"|'[^']*')""", a)):
        return "", mt.end()
    for c in ('"', "'"):
        mt = re.match(" [^%s]+%s" % (c, c), a)
        if mt and len(mt.group()) <= 200 and line.count(c) % 2:
            return c, len(mt.group())
    tok = re.sub(r"[^=:>]", "", sep) == ":" and k.endswith("token")
    mt = _TAIL_WORD.match(a) if "auth" in k or tok else None
    if not mt:
        return None
    n = mt.end()
    w = mt.group().lstrip(" ")
    if a[n:n + 1] not in ("", " ", '"', "'", ",", ";"):
        return None
    q = w.rstrip("=")
    # путь (bin/x-2024.sh) не токен: с / только base64 с + или = в конце
    if not k.endswith("authorization") and (len(q) < 8 or (
            not tok and "/" in w and not ("+" in w or w.endswith("="))) or not (
            len(q) >= 20 or re.search(r"[0-9+=]", w) or len(re.findall(r"[A-Z]", w)) >= 2)):
        return None
    return a[:n - len(w)] + "***", n


# После двоеточия стоит не значение, а что с ним не так: ответ сервера ("oauth token: 401 Unauthorized") или
# проверка поля в Kubernetes ("spec.password: Required value"). Только готовые фразы целиком: похожее - скрываем
_SAID = re.compile(
    r"(?:(?:4[0-9][0-9]|5[0-9][0-9]) (?:Bad Request|Unauthorized|Payment Required|Forbidden|Not Found|Method Not Allowed"
    r"|Not Acceptable|Proxy Authentication Required|Request Timeout|Conflict|Gone|Precondition Failed|Too Many Requests"
    r"|Unprocessable (?:Entity|Content)|Internal Server Error|Not Implemented|Bad Gateway|Service Unavailable"
    r"|Gateway Timeout)|Required value|Internal error)(?=[,.;:)\]}\"']*(?: |$))|(?:Forbidden|Too long|Too many): ")
# а эти фразы называют и само значение: оно закрывается, фраза остается
_SAID_VALUE = re.compile(
    r"""((?:Invalid|Duplicate|Unsupported) value: |Not found: )("(?:\\.|[^"\\])*+(?:"|\\?\Z)|'[^']*+'?|[{\[].*[}\]]|(?:(?!: ).)++)""", re.S)


def _kv_all(s: str, pod: bool = False) -> str:
    out, pos = [], 0
    while m := _KV.search(s, pos):
        k, val = _kv_key(m), m.group(4)
        if pod and k is not None and m.group(2) == ": " and _SAID.match(s, m.start(4)):
            out.append(s[pos:m.start(4)])
            pos = m.start(4)
            continue
        if pod and k is not None and m.group(2) == ": " and (v := _SAID_VALUE.match(s, m.start(4))):
            out.append(s[pos:v.start(2)] + ('"***"' if v.group(2).startswith('"') else "***"))
            pos = v.end()
            continue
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
        t = None if m.group(3) else _tail("".join(out) + s[pos:], s[pos:], k, m.group(2))
        if t is not None:
            out.append(t[0])
            pos += t[1]
    out.append(s[pos:])
    return "".join(out)


def _segment(seg: re.Match, rx: re.Pattern, keep: re.Pattern | None) -> str:
    return rx.sub(lambda m: m.group(0) if keep is not None and keep.match(m.group(0))
                  else m.group(1) + "***" + (m.group(2) if rx.groups > 1 else ""), seg.group(0))


def _digest(s: str) -> str:
    out, pos = [], 0
    while m := _DIGEST.search(s, pos):
        out.append(s[pos:m.end()])
        pos = m.end()
        r = _DIGEST_RESP.match(s, pos)
        if not r:
            continue
        out.append(s[pos:r.end()])
        pos = r.end()
        if s.startswith('"', pos):
            q = s.find('"', pos + 1)
            out.append('"***"' if q >= 0 else '"***')
            pos = q + 1 if q >= 0 else len(s)
        elif w := _DIGEST_WORD.match(s, pos):
            out.append("***")
            pos = w.end()
    out.append(s[pos:])
    return "".join(out)


def _quote_tail(s: str) -> str:
    """Что маска старых helper'ов оставила от значения в кавычках после флага: остаток слова до
    кавычки, когда кавычки строки не парные (mysql -p*** 2x" db -> mysql -p***" db), как mqt()."""
    for c, rx in _QUOTE_TAIL.items():
        if s.count(c) % 2 and (m := rx.search(s)):
            s = s[:m.start() + 3] + c + s[m.end():]
    return s


def _here(s: str) -> str:
    """sudo -S ... <<< <пароль>: по кускам до каждого <<<, как mhere в awk (регулярка на всю
    строку в mawk медленная)."""
    out = []
    while (p := s.find("<<<")) >= 0:
        b, a = s[:p], s[p + 3:]
        g = " " + b
        if m := _HERE_SEP.search(g):
            g = " " + g[m.start() + 1:]
        h = bool((m := _HERE_SUDO.search(g)) and _HERE_FLAG.search(g[m.end() - 1:] + " "))
        sp = len(a) - len(a.lstrip(" "))
        w = _HERE_VAL.match(a, sp).group().rstrip(" ") if h else ""
        if w:
            out.append(b + "<<<" + a[:sp] + "***")
            s = a[sp + len(w):]
        else:
            out.append(b + "<<<")
            s = a
    return "".join(out) + s


# Сообщения и строки лога пода: там рядом с ключом чаще текст ошибки, чем команда. Те же правила, что у
# агента 2.83 (logNotSecret, logSecretList): "flag --token is required" и --pass 1 - не пароль, а
# ["--password","X"] и [--password X] - пароль. В командах кронов так нельзя: по их маске живут ключи заглушек
_NOT_SECRET = re.compile(
    r"^(?:[0-9]{1,2}|(?:is|are|was|were|has|have|had|must|should|may|can|cannot|can't|could|will|would|do|does|did"
    r"|doesn't|isn't|wasn't|not|or|and|but|to|for|from|with|without|in|on|of|at|by|the|an|as|if|when|because|instead"
    r"|via|given|provided|specified|required|requires|needs|missing|expected|deprecated|unsupported|option|flag"
    r"|argument|parameter|value)[.,:;!?)\]]*)$", re.I)
_FLAG_LIST = tuple(re.compile(
    r"(%s--?(?:[a-z0-9-]{0,40}-)?(?:password|passwd|pass|passphrase|pwd|requirepass|masterauth|secret|token|api-key"
    r"|apikey|access-key|secret-key)\\?%s *, *\\?%s)(?!--)([^%s]*[^%s\\])" % (q, q, q, q, q), re.I) for q in ("'", '"'))
_FLAG_BRACKET = re.compile(r"([\[(\"'=`])(--?[a-z0-9-]+ )")


def mask_pod_text(text: Any) -> Any:
    """mask_secrets для сообщения и строки лога пода."""
    return _mask(text, pod=True)


def mask_secrets(text: Any) -> Any:
    """Строка helper'а без секретов: user:pass@ в адресе (и адрес, обрезанный до @), token=/key=/sig= в query, Bearer и Basic,
    *PASSWORD*=, *SECRET*=, *TOKEN*=, *_KEY=, *PASSPHRASE* (env-префикс, export, конфиг, JSON), флаг
    пароля со значением через пробел, -p у клиентов MySQL и Mongo и docker login, -a у redis-cli,
    -u user:pass и -b у curl, Cookie:, sshpass -p, zip -P, 7z -p, openssl pass:, smbclient -U,
    lftp -u, ldapsearch -w, htpasswd -b, vault login <токен>, echo/printf <пароль> | sudo -S и
    sudo -S <<< <пароль>, response= заголовка Authorization: Digest, вебхуки Slack и Discord, ключи AWS, приватные ключи, токены
    GitHub, GitLab, Slack, OpenAI, Stripe, Telegram и JWT, след маски старых helper'ов. Строка длиннее
    _MAX_TEXT теряет слово, на котором обрезана (одно слово без пробела - до последнего знака, без
    знаков - целиком становится ***). Не строка - как есть.

    Используется миграциями 0158, 0159, 0161 и 0163 (ключи заглушек кронов, сохраненные отчеты) - не
    переименовывать и не удалять."""
    return _mask(text)


def _flag(m: re.Match, pod: bool) -> str:
    val = m.group(0)[len(m.group(1)):]
    if _FLAG_KEEP.search(m.group(0).lower()) or (pod and _NOT_SECRET.match(val)):
        return m.group(0)
    # закрывает не значение, а то, в чем стоит ключ: [--password X]
    end = val[-1] if pod and len(val) > 1 and val[-1] in "])" and not re.search(r"[\[(]", val) else ""
    return m.group(1) + "***" + end


def _mask(text: Any, pod: bool = False, limit: int = _MAX_TEXT) -> Any:
    if not isinstance(text, str) or not text:
        return text
    s = text[:limit + 1]
    s = _CNTRL.sub(" ", s)
    if len(text) > limit:
        i = s.rfind(" ")
        if i < 0 and (m := _CUT_SIGN.search(s)):
            i = m.start()
        s = s[:i + 1] if i >= 0 else "***"
    s = " " + s
    s = _PRIVKEY.sub(r"\1***", s)
    s = _URL_USER.sub(r"\1***@", s)
    if pod:
        s = _URL_CUT.sub(_url_cut, s)
    s = _dsn(s)
    s = _QUERY.sub(r"\1***", s)
    for rx in _HOOKS:
        s = rx.sub(r"\1***", s)
    s = _COOKIE_HEAD.sub(r"\1***", _COOKIE.sub(r"\1***", s))
    s = _COOKIE_LEFT.sub(r"\1", s)
    s = _BEARER.sub(_bearer, s)
    for rx in _TOKENS:
        s = rx.sub(r"\1***", s)
    s = _AWS.sub(r"\1***", s)
    for prog, rx, keep in _SEGMENTS:
        s = prog.sub(lambda seg, rx=rx, keep=keep: _segment(seg, rx, keep), s)
    s = _SSHPASS.sub(r"\1***", s)
    s = _here(_SUDO_S.sub(r"\1***", _VAULT.sub(r"\1***", s)))
    if pod:  # перед ключом бывает не только пробел
        for rx in _FLAG_LIST:
            s = rx.sub(r"\1***", s)
        s = _FLAG_BRACKET.sub("\\1\0 \\2", s)
    s = _FLAG.sub(lambda m: _flag(m, pod), s)
    if pod:
        s = s.replace("\0 ", "")
    s = _quote_tail(_kv_all(_digest(s), pod))
    return s.strip(" ")


_SAME_SCHEME = re.compile(r"(?<![a-z0-9_-])(?:bearer|basic|token|digest) +\*\*\*", re.I)


def same_mask(text: str) -> str:
    """Строка с маской в одном виде, для сравнения ключей: команда крона, скрытая маской старого
    helper'а и потом панелью (так ее ключ переписала миграция 0158), и та же команда, скрытая
    маской нового helper'а, расходятся в мелочах - "Authorization: *** ***" против "Authorization:
    Bearer ***", кавычки вокруг ***, остаток значения после него ("***,foo", "***&x=1"), "key =***"
    против "key => ***". Здесь кавычек нет совсем (непарная кавычка после маски дала бы маске
    повода съесть еще слово), схема перед *** тоже ***, остаток после *** убран, "=>" и пробелы
    вокруг "=" перед *** - просто "=", пробелы схлопнуты, после "Cookie: ***" ничего (без кавычек
    маска cookie съела бы и остальное). Повторный вызов, как и mask_secrets поверх, ничего не
    меняет. Ключ задачи крона - точная команда (cron_watch.jobs), этот вид - только сопоставить
    сохраненный ключ с задачей, когда она одна такая (cron_watch.resolve). Используется миграциями
    0158 и 0159 - не переименовывать, не удалять и не менять: по нему находятся ключи 0158."""
    s = re.sub(r"""\\?["']""", "", text)
    s = _SAME_SCHEME.sub("*** ***", s)
    s = re.sub(r"\*\*\*[,;&)}\]][^ ]*", "***", s)
    s = re.sub(r" *=>? *\*\*\*", "=***", s)
    s = re.sub(r"(?i)((?:^|[^a-z0-9_-])(?:set-)?cookie *: *\*\*\*).*", r"\1", s)
    return re.sub(" {2,}", " ", s).strip(" ")


# response= Digest-заголовка, который старая маска уже превратила в "Authorization: *** ***..."
_KEY_DIGEST = re.compile(r"""(authorization["']? *[:=] *["']?\*\*\* [^|;&]*?[ ,]response *= *)[^ ,|;&]+""", re.I)
# Digest-заголовок целиком (нынешняя маска оставляет слово Digest и username, старая - нет) - в один вид
_KEY_DIGEST_ALL = re.compile(r"""(authorization)["']? *[:=] *["']?(?:\*\*\*|digest) [^|;&]*?[ ,]response *= *\*\*\*""",
                             re.I)


# то же в ключе без кавычек (миграция 0158): где кончалась команда curl, по нему не узнать, поэтому -u и -b
# ищем до конца строки, а слова имя=значение после -b *** - остаток cookie
_KEY_CURL = tuple((re.compile("(?:^|" + _MB + ")" + p + " .*", re.I), re.compile(r), re.compile(x) if x else None)
                  for p, r, x in _CURL)
_KEY_COOKIE = re.compile(r"( (?:-b|--cookie)[ =]\*\*\*)(?: [^ ;=|&-][^ ;=|&]*=[^ ;]*;?)+")

_KEY_PASSES = 8


def cron_key_form(text: str) -> str:
    """Вид ключа крона для сопоставления (cron_watch.same_key): same_mask поверх mask_secrets.
    Ключ 0158 записан маской 1.8.217 - пароль echo | sudo -S, токен vault login, auth: и прочее, что
    маска узнала позже, в нем открытым текстом; здесь его прячет нынешняя маска, и ключ сходится с
    задачей нового helper'а. response= Digest-заголовка, у которого старая маска съела слово Digest,
    - тоже ***, а заголовок от Digest до response= - "authorization=*** response=***" с обеих
    сторон: так старый ключ сходится с задачей, где маска оставила Digest и username. Без кавычек маска иногда находит еще что спрятать: шаг повторяется, пока строка не
    перестанет меняться (не больше _KEY_PASSES раз), так что повторный вызов ничего не меняет.
    Используется миграцией 0159 - не переименовывать, не удалять и не менять."""
    s = str(text)
    for _ in range(_KEY_PASSES):
        t = same_mask(mask_secrets(s))
        for prog, rx, keep in _KEY_CURL:
            t = prog.sub(lambda seg, rx=rx, keep=keep: _segment(seg, rx, keep), t)
        t = _KEY_DIGEST.sub(r"\1***", _KEY_COOKIE.sub(r"\1", same_mask(t)))
        t = same_mask(_KEY_DIGEST_ALL.sub(r"\1=*** response=***", t))
        if t == s:
            break
        s = t
    return s


# поля отчета, где helper'ы присылают текст с ноды: блок extras -> (путь до списка строк, None -
# список, поля строки с текстом)
_HELPER_TEXTS = {
    "cron": (("jobs",), (("cmd",),)),
    "logerr": (("sources",), (("last",),)),
    "queues": (("brokers",), (("failed", "err"),)),
    "workers": (("daemons", None, "progs"), (("log",), ("desc",))),
}


def _mask_fields(item: Any, fields: tuple, left: list[int], mask=mask_secrets) -> None:
    """Тексты строки через маску; строка с непустым текстом тратит единицу left[0], каждый текст -
    свою длину (до _MAX_TEXT) из left[1] (оба - бюджет блока). Кончился бюджет - текст стирается: сама строка (задача,
    демон, программа) остается, и алерт про нее придет, только без текста с ноды."""
    nodes = []
    for f in fields:
        node = item
        for k in f[:-1]:
            node = node.get(k) if isinstance(node, dict) else None
        if isinstance(node, dict) and node.get(f[-1]) not in (None, ""):
            if not isinstance(node[f[-1]], str):  # текст не строкой панель все равно покажет через str()
                node[f[-1]] = str(node[f[-1]])
            nodes.append((node, f[-1]))
    if not nodes:
        return
    left[0] -= 1
    for node, k in nodes:
        left[1] -= min(len(node[k]), _MAX_TEXT + 1)
        node[k] = mask(node[k]) if left[0] >= 0 and left[1] >= 0 else ""


def _walk(node: Any, path: tuple, fields: tuple, left: list[int], mask=mask_secrets) -> None:
    """Строки списка по пути: масками не больше left[0] строк с текстом на весь блок, у остальных
    текст стирается - злая нода не займет прием разбором тысяч строк."""
    lst = node.get(path[0]) if isinstance(node, dict) else None
    if not isinstance(lst, list):
        return
    for item in lst:
        if len(path) > 1:  # (список, None, вложенный список)
            _walk(item, path[2:], fields, left, mask)
        else:
            _mask_fields(item, fields, left, mask)


# чем кончился прошлый запуск пода (kube.pods[].last): сообщение, строка лога, ответ пробы
_POD_LAST = ("msg", "log", "pmsg")


def clean_pod_last(last: Any) -> Any:
    """Прошлый запуск пода без секретов (новый словарь). Используется миграцией 0161 - не
    переименовывать и не удалять."""
    if not isinstance(last, dict):
        return last
    return {k: mask_pod_text(v) if k in _POD_LAST else v for k, v in last.items()}


# Тексты ошибок, где бы в отчете ни стояли: докер, не запустивший контейнер (в тексте бывает его команда),
# под, Flux, база, GPU и остальные helper'ы
_ERR_FIELDS = frozenset({"err", "error", "msg", "message", "reason", "nvrm", "stderr"})


def _mask_errors(rep: dict) -> None:
    """Бюджет один на отчет: блоков нода может прислать сколько угодно. Кончился - *** вместо текста: пустая
    ошибка значила бы, что ее нет."""
    left, seen = [4 * _MAX_ITEMS, 2 * _MAX_CHARS], {}
    stack: list = [rep]
    while stack:
        x = stack.pop()
        if isinstance(x, list):
            stack.extend(v for v in x if isinstance(v, (dict, list)))
            continue
        for k, v in x.items():
            if isinstance(v, (dict, list)):
                stack.append(v)
            elif k in _ERR_FIELDS and v and isinstance(v, str):
                if v not in seen:  # у подов одной беды текст один
                    left[0] -= 1
                    left[1] -= min(len(v), _MAX_TEXT + 1)
                    seen[v] = mask_pod_text(v) if left[0] >= 0 and left[1] >= 0 else "***"
                x[k] = seen[v]


# без чего из этого _mask ничего не найдет: подстроки ищутся в десятки раз быстрее самих правил
_HINTS = ("pass", "pwd", "secret", "token", "key", "auth", "cred", "dsn", "bearer", "basic", "digest", "cookie", "sig",
          "akia", "asia", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_", "glpat", "xox", "sk-", "sk_", "rk_", "kvx_",
          "hooks", "eyj", "sudo", "vault", "://", "@")
_HINT = re.compile(r" -[a-z]|[0-9]{6}:")


def may_hide(text: str) -> bool:
    """Стоит ли прогонять текст через маску. Для миграции 0164 - не переименовывать и не удалять."""
    low = text.lower()
    return any(x in low for x in _HINTS) or _HINT.search(low) is not None


_TEXT_PARTS = re.compile(r"(<[^<>]{1,1000}>|\n)")


def mask_message(text: Any, markup: bool = False) -> Any:
    """Готовый текст алерта: каждая строка через маску, разбивка и теги (markup) на месте. Для миграции 0164 -
    не переименовывать и не удалять."""
    if not isinstance(text, str) or not may_hide(text):
        return text
    parts = _TEXT_PARTS.split(text) if markup else re.split(r"(\n)", text)
    for i in range(0, len(parts), 2):  # нечетные - теги и переводы строк
        s = html.unescape(parts[i]) if markup else parts[i]
        if not may_hide(s):
            continue
        new = _mask(s, pod=True, limit=5000)
        if new != _CNTRL.sub(" ", s).strip(" "):
            new = s[:len(s) - len(s.lstrip(" "))] + new + s[len(s.rstrip(" ")):]
            parts[i] = html.escape(new, quote=False) if markup else new
    return "".join(parts)


def clean_helper_report(rep: dict) -> None:
    """На приеме отчета агента: тексты helper'ов cron, logerr, queues и workers без секретов -
    helper старой версии на ноде прятал не все. Прошлый запуск подов: агент до 2.83 слал его как
    есть. И все тексты ошибок (_ERR_FIELDS). Используется миграциями 0159, 0161 и 0164 - не переименовывать
    и не удалять."""
    if isinstance(rep, dict):
        _walk(rep.get("kube"), ("pods",), tuple(("last", f) for f in _POD_LAST), [_MAX_ITEMS, _MAX_CHARS],
              mask_pod_text)
        _mask_errors(rep)
    extras = rep.get("extras") if isinstance(rep, dict) else None
    if not isinstance(extras, dict):
        return
    for block, (path, fields) in _HELPER_TEXTS.items():
        _walk(extras.get(block), path, fields, [_MAX_ITEMS, _MAX_CHARS])
