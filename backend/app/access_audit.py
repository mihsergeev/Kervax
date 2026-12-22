"""Доступы: кто может войти на сервер и пользуется ли этим.

Данные - helper changes-setup 0.5: пользователи с shell (uid, пароль задан/заблокирован/пустой -
без хэша), последний вход по SSH, ключи с длиной, кому sudo без пароля, и "seen_since" - с какого
момента helper видит входы.

Последний вход: lastlog видит только сессии с терминалом, а ansible, CI и scp ходят без него -
их учетки выглядели бы заброшенными. Поэтому helper ведет свой учет по журналу sshd (строки
Accepted пишутся для любого входа) и берет большее из двух. Сказать "не входили 90 дней" можно,
только если смотрели 90 дней: журнал (или учет helper'а) должен покрывать этот срок. Есть одно
послабление: если журнал покрывает хотя бы 2 недели, входов за них нет, а по терминалу последний
раз входили больше года назад (или никогда), учетка тоже заброшена - так находятся учетки
ушедших людей 2020-2021 годов с паролем и sudo без пароля.

Что делаем:
- вторая учетка с uid 0 или учетка с shell и пустым паролем - проблема, алерт access_risk;
- заброшенная учетка с доступом (есть ключи или пароль при включенном входе по паролю) и слабые
  ключи (DSA, RSA короче 2048 бит) - пункт в "Требует действий".
Точечный мут - "access:<пользователь>", весь пункт - "access_audit".

uid 0 пускает PermitRootLogin: no - никак, prohibit-password - только по ключу. Без этого root с
паролем на ноде с PermitRootLogin no считался доступной заброшенной учеткой.

У заброшенной учетки - шаги "как отключить" (fix): после них панель доступа не видит (пароль
заблокирован, файлы ключей переименованы), и пункт уходит сам. Срок учетки (usermod -e 1) helper
не передает, он для надежности: SSH не пустит и по ключу из другого места. root срок не ставят:
истекшая root ломает ее cron и su (PAM account), только passwd -l.
"""
from __future__ import annotations

import re
import shlex
from datetime import datetime, timedelta

from app import changes as srv_changes
from app import compose_cmd, ssh_audit, tg_fmt
from app.models import Server

MUTE_PREFIX = "access:"
MUTE_ALL = "access_audit"
STALE = timedelta(days=90)
SHORT_LOOK = timedelta(days=14)
OLD_TERMINAL = timedelta(days=365)


def _num(v) -> int | None:
    """Целое из отчета. None - непонятное: за 0 его принимать нельзя, это uid root и "не входили"."""
    if isinstance(v, str) and re.fullmatch(r"[0-9]{1,10}", v):
        v = int(v)
    return v if type(v) is int and 0 <= v < 2**32 else None


def _list(d: dict, k: str, odd: list[str], kind: type = dict, what: str = "") -> list:
    """Список из отчета без чужих элементов. Что-то выброшено - имя поля в odd."""
    v = d.get(k)
    out = [x for x in v if isinstance(x, kind)] if isinstance(v, list) else []
    if out != (v if v is not None else []):
        odd.append(what or k)
    return out


# тип ключа, как его пишет ssh-keygen -l: RSA, ED25519-SK, ECDSA-CERT. Не список: новый тип - не поломка
_KEY_TYPE = re.compile(r"[A-Z][A-Z0-9-]{1,31}")


def _weak(k: dict) -> bool:
    t, b = str(k.get("t") or "").upper(), _num(k.get("b", 0))
    return t == "DSA" or (t == "RSA" and (b is None or 0 < b < 2048))


def _odd_type(k: dict) -> bool:
    """Тип ключа непонятен: слабый он или нет, сказать нельзя."""
    return "t" in k and not (isinstance(k["t"], str) and _KEY_TYPE.fullmatch(k["t"]))


def _nopasswd(snap: dict, odd: list[str]) -> set[str]:
    """Пользователи с sudo без пароля: прямые правила и группы sudo/wheel/admin из правил %группа."""
    sudo = snap.get("sudo") if snap.get("sudo") is not None else {}
    groups = sudo.get("groups") if isinstance(sudo, dict) and sudo.get("groups") is not None else {}
    if not isinstance(sudo, dict) or not isinstance(groups, dict):
        odd.append("sudo")
        sudo, groups = sudo if isinstance(sudo, dict) else {}, {}
    out = set()
    for who in _list(sudo, "nopasswd", odd, str, "sudo"):
        if who.startswith("%"):
            out |= set(_list(groups, who[1:], odd, str, "sudo"))
        else:
            out.add(who)
    return out


# задан, заблокирован, пустой, helper не прочитал shadow
_PW = ("P", "L", "NP", "")


def _users(snap: dict, odd: list[str]) -> list[dict]:
    """Учетки из отчета. uid - None, если непонятный: такая учетка может быть и вторым root."""
    out = []
    for u in _list(snap, "users", odd):
        name, uid, last, pw = u.get("n"), _num(u.get("uid")), _num(u.get("last", 0)), u.get("pw", "")
        if not isinstance(name, str) or not name:
            odd.append("users")
            continue
        odd += [f"{k} у {name[:40]}" for k, bad in (("uid", uid is None), ("last", last is None),
                                                    ("pw", pw not in _PW)) if bad]
        # "?" - непонятен: для доступа считаем, что задан, иначе учетка с доступом выглядела бы закрытой
        out.append({"n": name, "uid": uid, "last": last, "pw": pw if pw in _PW else "?"})
    return out


def _odd(snap: dict) -> list[str]:
    """Что в снимке о доступах непонятно: по этим полям панель судить не может."""
    odd: list[str] = []
    _users(snap, odd)
    _nopasswd(snap, odd)
    if any(not isinstance(k.get("u"), str) for k in _list(snap, "keys", odd)):
        odd.append("keys")
    odd += [f"тип ключа у {str(k.get('u'))[:40]}" for k in _list(snap, "keys", []) if _odd_type(k)]
    if _num(snap.get("seen_since", 0)) is None:
        odd.append("seen_since")
    ssh = snap.get("ssh")
    if isinstance(ssh, dict):
        # по ним ssh_audit судит о входе по паролю и переборе: непонятное там читается как "нет"
        odd += [f"ssh.{k}" for k in ("pass", "kbd", "pam", "methods", "root", "rootpass", "rootkbd", "guard")
                if not isinstance(ssh.get(k, ""), str)]
        odd += [f"ssh.{k}" for k in ("fail", "accp") if _num(ssh.get(k, 0)) is None]
        _list(ssh, "fail_top", odd, dict, "ssh.fail_top")
        ports = ssh.get("ports", [])
        if not isinstance(ports, list) or len(ssh_audit.port_list(ssh)) != len(ports):
            odd.append("ssh.ports")
    elif ssh is not None:
        odd.append("ssh")
    return list(dict.fromkeys(odd))


def accounts(srv: Server, now: datetime) -> tuple[list[dict], int] | None:
    """Учетки с shell: [{"name", "uid", "pw", "last", "keys", "weak", "nopasswd", "access", "stale"}]
    и seen_since; None - helper старше 0.5. uid и last - None, если в отчете они непонятны."""
    snap = srv_changes.snapshot(srv.last_report or {})
    if not snap or "seen_since" not in snap:
        return None
    since = _num(snap["seen_since"]) or 0
    ssh = ssh_audit.block(srv.last_report or {})
    pass_login = bool(ssh and ssh_audit.password_login(ssh))
    root_key = not ssh or str(ssh.get("root") or "") != "no"
    root_pass = bool(ssh and ssh_audit.root_password(ssh))
    keys: dict[str, list[dict]] = {}
    for k in _list(snap, "keys", []):
        if k.get("u"):
            keys.setdefault(str(k["u"]), []).append(k)
    nopw = _nopasswd(snap, [])
    ts = now.timestamp()
    look = ts - since if since else 0
    out = []
    for u in _users(snap, []):
        name, uid, last, pw = u["n"], u["uid"], u["last"], u["pw"]
        ks = keys.get(name, [])
        # uid непонятен - по обоим правилам: доступ скорее показать лишний, чем спрятать
        access = (uid != 0 and (bool(ks) or (pw in ("P", "?") and pass_login))) or (
            uid in (0, None) and ((bool(ks) and root_key) or (pw in ("P", "?") and root_pass)))
        unused = last is not None and last < ts - STALE.total_seconds() and (
            look >= STALE.total_seconds()
            or (look >= SHORT_LOOK.total_seconds() and last < ts - OLD_TERMINAL.total_seconds()))
        out.append({"name": name, "uid": uid, "pw": pw, "last": last, "keys": len(ks),
                    "weak": [f"{k.get('t')}-{k.get('b')}{' ' + str(k['c']) if k.get('c') else ''}" for k in ks if _weak(k)],
                    "nopasswd": name in nopw, "access": access, "stale": access and unused})
    return out, since


def problems(srv: Server) -> list[tuple[int, str]]:
    """(уровень, текст) для алерта access_risk: второй root, пустой пароль, непонятные данные."""
    snap = srv_changes.snapshot(srv.last_report or {})
    if not snap:
        return []
    out = []
    for u in _users(snap, []):
        name = u["n"]
        if u["uid"] == 0 and name != "root":
            out.append((2, f"учетка {name} с uid 0 - это второй root"))
        if u["pw"] == "NP":
            out.append((2, f"у учетки {name} пустой пароль: войти можно без пароля"))
    if odd := _odd(snap):
        more = f" и еще {len(odd) - 3}" if len(odd) > 3 else ""
        out.append((1, f"данные о доступах в отчете непонятны ({', '.join(odd[:3])}{more}): второй root или "
                       "лишний доступ мог не попасть в список, проверьте на сервере"))
    return out


_ROOT_RE = re.compile(r"^учетка (\S+) с uid 0 ")
_EMPTY_RE = re.compile(r"^у учетки (\S+) пустой пароль")
_ODD_RE = re.compile(r"^данные о доступах в отчете непонятны \((.+)\): ")


def tg_short(items: list[tuple[int, str]]) -> tuple[str, list[str]] | None:
    """Алерт access_risk (вход - problems()): "Второй root", "uid 0 у backup, пустой пароль у test"."""
    if not items:
        return None
    roots = [m.group(1) for _l, t in items if (m := _ROOT_RE.match(t))]
    empty = [m.group(1) for _l, t in items if (m := _EMPTY_RE.match(t))]
    if roots:
        fact = f"uid 0 у {tg_fmt.names(roots)}" + (f", пустой пароль у {tg_fmt.names(empty)}" if empty else "")
        return "Второй root", [fact]
    if empty:
        return ("Пустой пароль у учетки" if len(empty) == 1 else "Пустой пароль у учеток"), [tg_fmt.names(empty)]
    if odd := next((m.group(1) for _l, t in items if (m := _ODD_RE.match(t))), None):
        return "Данные о доступах непонятны", [odd]
    return "Опасный доступ", []


def advice(srv: Server, now: datetime) -> dict | None:
    """Для "Требует действий": имена заброшенных учеток с доступом и учеток со слабыми ключами,
    без заглушенных. Подробности (что за доступ, когда входили) - в view для карточки."""
    mutes = set(srv.alert_mutes or [])
    if MUTE_ALL in mutes:
        return None
    acc = accounts(srv, now)
    if acc is None:
        return None
    rows = [a for a in acc[0] if MUTE_PREFIX + a["name"] not in mutes]
    stale = [a["name"] for a in rows if a["stale"]]
    weak = [a["name"] for a in rows if a["weak"]]
    return {"stale": stale, "weak": weak} if stale or weak else None


def _key_files(snap: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for k in _list(snap, "keys", []):
        if k.get("u") and k.get("f") and str(k["f"]) not in out.get(str(k["u"]), []):
            out.setdefault(str(k["u"]), []).append(str(k["f"]))
    return out


# Файлы ключей учетки $u: их список скрипт берет на ноде из sshd (AuthorizedKeysFile, как helper), а не
# из отчета - путь из отчета увел бы mv от root в чужой файл. Каталог ключей обычно принадлежит самой
# учетке, и между проверкой и mv она может подменить его симлинком. Поэтому переименовывает сама
# учетка (runuser): дальше ее же прав симлинк не уведет. От root - только если каталог и все его предки
# без симлинков и доступны на запись одному root (/root/.ssh, /etc/ssh/keys): подменить там некому
STOP_KEYS = "СТОП: файл ключей ниже не переименован и работает, каталог открыт не только root или не пускает учетку, уберите его руками"
STOP_BACK = "СТОП: файл ключей ниже не возвращен, каталог открыт не только root или не пускает учетку, верните его руками"
STOP_BUSY = "СТОП: файл ключей ниже уже есть, он новее отключенного: сведите их руками, отключенный остался рядом с .disabled в имени"
STOP_LOCK = "СТОП: учетка не заблокирована, ошибка выше, ключи не тронуты"
NO_KEYS = "НЕ НАЙДЕНО: файлов ключей этой учетки нет"
KEYS_LEFT = "НЕ ЗАКРЫТО: sshd все еще берет ключи этой учетки из файлов ниже, уберите ее ключи оттуда руками"
KEYS_COMMON = "этот файл ключей может быть общим для нескольких учеток, не тронут:"
KEYS_SHARED = "СТОП: ничего не изменено, файл ключей ниже читают и другие учетки (их имена рядом), вход закрылся бы и им: уберите из него ключи этой учетки руками"
KEYS_ADDR = "НЕ ПРОВЕРЕНО для входа с других адресов: в настройках sshd есть Match по адресу, хосту или порту, проверьте там AuthorizedKeysFile сами"
# off ФАЙЛ - в .disabled. Прежний .disabled остается с датой в имени: откат возвращает последнее отключение
# common ПУТЬ - путь без %u, %U и %h, хоть из общих настроек sshd, хоть из Match: в файле могут быть ключи
# не одной учетки, убрать его - закрыть вход всем
# rivals - у кого еще из учеток с shell sshd читает те же файлы (настоящие пути): два uid 0 с домом /root
# byaddr - есть ли в настройках sshd (с Include) Match, который зависит не от учетки: ее вход мы спрашиваем
# только с 127.0.0.1
# left - что sshd читает для этой учетки сейчас, в $r
_KEYS_FN = """only_root() {
  [ "$(readlink -f -- "$1")" = "$1" ] || return 1
  d=$1
  while :; do
    case "$(stat -c '%u %A' -- "$d")" in "0 d"????w*|"0 d"???????w*) return 1 ;; "0 d"*) ;; *) return 1 ;; esac
    [ "$d" = / ] && return 0
    d=$(dirname -- "$d")
  done
}
move() {
  if only_root "$(dirname -- "$1")"; then mv -T -- "$1" "$2"
  elif [ "$i" != 0 ]; then runuser -u "$u" -- mv -T -- "$1" "$2"
  else return 1; fi
}
off() {
  if [ -e "$1.disabled" ]; then move "$1.disabled" "$1.disabled.$(date +%F-%H%M%S)" || return 1; fi
  move "$1" "$1.disabled"
}
common() {
  case $(printf %s "$1" | sed 's/%%//g') in *%[uUh]*) return 1 ;; /*) return 0 ;; *) return 1 ;; esac
}
rivals() {
  mv=$(for p in $list; do
    ! common "$p" || continue
    f=$(full "$p")
    [ ! -f "$f" ] || readlink -f -- "$f"
  done)
  [ -n "$mv" ] || return 0
  getent passwd | while IFS=: read -r a _ n _ _ d s; do
    case $s in *nologin|*/false|*/sync|*/halt|*/shutdown) continue ;; esac
    [ "$a" != "$1" ] || continue
    u=$a i=$n h=$d k=$(ask -C "user=$a,host=localhost,addr=127.0.0.1,laddr=127.0.0.1,lport=22")
    for p in ${k:-.ssh/authorized_keys .ssh/authorized_keys2}; do
      f=$(readlink -f -- "$(full "$p")" || true)
      ! printf '%s\\n' "$mv" | grep -qxF -- "$f" || echo "$f: $a"
    done
  done
}
conf() {
  [ -f "$1" ] || return 0
  cat -- "$1"
  echo
  sed -n 's/^[[:space:]]*[Ii][Nn][Cc][Ll][Uu][Dd][Ee][[:space:]=]*//p' "$1" | tr -d '"' | while read -r g; do
    for g in $g; do
      case $g in /*) ;; *) g=/etc/ssh/$g ;; esac
      set +f
      for x in $g; do conf "$x"; done
      set -f
    done
  done
}
byaddr() { conf /etc/ssh/sshd_config | grep -qiE '^[[:space:]]*match[[:space:]=](.*[[:space:]"])?(address|host|localaddress|localport|rdomain)([[:space:]"=]|$)'; }
left() {
  r=
  for p in $mine; do
    f=$(full "$p")
    [ ! -s "$f" ] || r="$r$f
"
  done
  [ -z "$r" ]
}
list="$all $mine"
[ "$all" != "$mine" ] || list=$all
[ -n "$all$mine" ] || list=".ssh/authorized_keys .ssh/authorized_keys2"
n=0"""


def _keys_cmd(name: str, back: bool, before: str) -> str:
    """Скрипт root: before (блокировка или ее снятие), потом ключи учетки в *.disabled (back - обратно). Что
    уже сделано, скрипт пишет сразу: на СТОП дальше должно быть видно, что учетка уже заблокирована."""
    guard, verdict = compose_cmd.guard, compose_cmd.verdict
    show, pw = 'echo "$f"', before.startswith("passwd")  # у root закрыт только пароль
    bad = "НЕ СДЕЛАНО: учетка не разблокирована, ошибка выше"
    checks = [f"u={shlex.quote(name)}", *ssh_audit.KEYS_FN.split("\n"), *_KEYS_FN.split("\n")]
    if back:
        first = [verdict(before, "сделано: пароль разблокирован", bad) if pw else verdict(before, "сделано: учетка разблокирована", bad)] if before else []
        loop = ['  [ -f "$f.disabled" ] || continue', "  " + guard('[ ! -e "$f" ]', STOP_BUSY, show),
                "  " + guard('move "$f.disabled" "$f"', STOP_BACK, show), """  echo "$f.disabled" '->' "$f\""""]
        last = [guard('[ "$n" -gt 0 ]', NO_KEYS)]
    else:
        shared = ["r=$(rivals \"$u\")", guard('[ -z "$r" ]', KEYS_SHARED, "printf '%s\\n' \"$r\"")]
        first = shared + [guard(before, STOP_LOCK), 'echo "сделано: пароль заблокирован"' if pw else 'echo "сделано: учетка заблокирована"'] if before else shared
        loop = ['  [ -f "$f" ] || continue', f'  if common "$p"; then echo "{KEYS_COMMON}"; {show}; continue; fi',
                "  " + guard('off "$f"', STOP_KEYS, show), """  echo "$f" '->' "$f.disabled\""""]
        # Match в настройках sshd дает учетке свои файлы: успех - только когда ни одного действующего не осталось
        last = [guard('[ -n "$mine" ]', ssh_audit.KEYS_UNKNOWN), guard("left", KEYS_LEFT, 'printf "%s" "$r"'),
                guard('[ "$n" -gt 0 ]', NO_KEYS), guard("! byaddr", KEYS_ADDR), 'echo "готово: рабочих файлов ключей у учетки не осталось"']
    return compose_cmd.as_root([*first, "for p in $list; do", '  f=$(full "$p")', *loop, "  n=$((n+1))", "done", *last], checks)


def disable_fix(a: dict, files: list[str], root_pass: bool, alone: bool) -> list[dict]:
    """Как отключить заброшенную учетку a (из accounts): [{"id", "arg", "cmd"?, "alt"?, "undo"?}].
    files - ее файлы ключей из отчета (есть ли что переименовать; сами пути скрипт находит на ноде),
    root_pass - пускает ли SSH root по паролю, alone - больше входить некем.
    Отключение - один шаг acc_off*/acc_root_*: блокировка и ключи одной командой, перед ним
    у обычной учетки проверка acc_check; откат (undo) и удаление (alt) фронт прячет под свертку."""
    name = a["name"]
    if alone:
        return [{"id": "acc_alone", "arg": name}]
    if not ssh_audit.NAME_OK.match(name) or a["uid"] is None or a["pw"] == "?":
        return []  # uid непонятен: шаги для root и для обычной учетки разные. Пароль - откат снял бы чужую блокировку
    lock = a["pw"] == "P"
    steps = []
    if a["uid"] == 0:
        # пароль root для консоли не трогаем, если по SSH паролем root и так не пускают
        lock = lock and root_pass
        off, undo = (f"passwd -l {name}", f"passwd -u {name}") if lock else ("", "")
        sid = "acc_root_off" if lock and files else "acc_root_lock" if lock else "acc_root_keys"
    else:
        steps.append({"id": "acc_check", "arg": name, "cmd": (
            f"ps -u {name} -o pid,lstart,args\nsudo crontab -l -u {name}\nls /var/lib/systemd/linger/\n"
            f"grep -rlxF 'User={name}' /etc/systemd/system /lib/systemd/system")})
        # -L только у заданного пароля: у заблокированного -U потом не снимется
        off, undo = f"usermod {'-L ' if lock else ''}-e 1 {name}", f"usermod {'-U ' if lock else ''}-e '' {name}"
        sid = "acc_off" if files else "acc_off_nokeys"
    if not off and not files:
        return steps
    # ключи переименовываются, а не удаляются: вернуть - mv обратно. Скрипт под set -e: ключи не
    # трогаются, если блокировка не прошла, а при откате возвращаются и тогда, когда -U отказал
    steps.append({"id": sid, "arg": name, "cmd": _keys_cmd(name, False, off) if files else f"sudo {off}"})
    steps.append({"id": "acc_undo", "undo": True, "arg": name,
                  "cmd": _keys_cmd(name, True, undo) if files else f"sudo {undo}"})
    if a["uid"] != 0:
        steps.append({"id": "acc_delete", "alt": True, "arg": name, "cmd": f"sudo userdel {name}"})
    return steps


def view(srv: Server, now: datetime) -> dict | None:
    """Для карточки: учетки, с какого момента видны входы, заглушенные; у заброшенных - fix."""
    acc = accounts(srv, now)
    if acc is None:
        return None
    mutes = set(srv.alert_mutes or [])
    files = _key_files(srv_changes.snapshot(srv.last_report or {}) or {})
    ssh = ssh_audit.block(srv.last_report or {})
    root_pass = bool(ssh and ssh_audit.root_password(ssh))
    cut = now.timestamp() - STALE.total_seconds()
    rows = []
    for a in acc[0]:
        row = {**a, "muted": MUTE_PREFIX + a["name"] in mutes}
        if a["stale"] and not row["muted"]:
            # последнюю учетку, через которую входят, отключать нельзя: не войдет никто
            alone = not any(b["access"] and b["name"] != a["name"] and (b["last"] or 0) >= cut for b in acc[0])
            row["fix"] = disable_fix(a, files.get(a["name"], []), root_pass, alone)
        rows.append(row)
    return {"accounts": rows, "seen_since": acc[1]}
