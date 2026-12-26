"""The independent host watchdog also stays concise and never dumps stage diagnostics."""
from pathlib import Path
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time

import pytest


@pytest.mark.parametrize('problem', ['stage', 'tick', 'channel', 'stale'])
def test_watchdog_short_alarm_persistent_debounce_and_recovery(tmp_path, problem):
    bash = shutil.which('bash')
    if not bash:
        pytest.skip('Bash is required')
    bindir = tmp_path/'bin'
    bindir.mkdir()
    capture, state, heartbeat = (tmp_path/name for name in ('sent.txt', 'state', 'heartbeat'))
    for name, body in {
        'curl': '#!/bin/sh\nfor arg in "$@"; do case "$arg" in text=*) printf "%s\\n" "${arg#text=}" >> "$CAPTURE";; esac; done\n'
                'printf "200 180"\n',
        'hostname': '#!/bin/sh\nprintf "panel-fixture\\n"\n',
    }.items():
        path = bindir/name
        path.write_text(body, encoding='utf-8', newline='\n')
        path.chmod(0o755)
    env = {**os.environ, 'PATH': str(bindir)+os.pathsep+os.environ['PATH'],
           'CAPTURE': capture.as_posix(), 'KERVAX_HEARTBEAT': heartbeat.as_posix(),
           'KERVAX_WD_STATE': state.as_posix(), 'KERVAX_WD_STRIKES': '1'}
    now = int(time.time())
    values = {'ts': now, 'alerts_ok': 1, 'tick': now, 'tick_max': 900,
              'stage_fail': '0', 'panel': 'x'*2000, 'tg_token': 'fixture', 'tg_chat': 'fixture'}
    if problem == 'stage': values['stage_fail'] = '20 '+('long diagnostic '*1000)
    if problem == 'tick': values['tick'] = now-2000
    if problem == 'channel': values['alerts_ok'] = 0
    if problem == 'stale': values['ts'] = now-2000
    def write():
        heartbeat.write_text(''.join(f'{key}={value}\n' for key, value in values.items()), encoding='utf-8')
    def run():
        p = subprocess.run([bash, str(Path(__file__).parents[2]/'ops/panel-watchdog.sh')],
                           env=env, capture_output=True, timeout=20)
        assert p.returncode == 0, p.stderr.decode(errors='replace')
    write()
    run()
    alarm = capture.read_text(encoding='utf-8').splitlines()
    assert len(alarm) == 1 and len(alarm[0]) < 150
    assert 'panel-fixture' in alarm[0] and 'long diagnostic' not in alarm[0]
    run()
    assert capture.read_text(encoding='utf-8').splitlines() == alarm
    values.update(ts=now, tick=now, alerts_ok=1, stage_fail='0')
    write()
    run()
    assert len(capture.read_text(encoding='utf-8').splitlines()) == 2
    assert 'back to normal' in capture.read_text(encoding='utf-8')


def test_watchdog_sends_again_what_no_channel_took(tmp_path):
    """One attempt used to be all: with the network down at that moment the alarm was never sent."""
    bash = shutil.which('bash')
    if not bash:
        pytest.skip('Bash is required')
    bindir = tmp_path/'bin'
    bindir.mkdir()
    curl = bindir/'curl'
    # no connection: the request did not leave the host
    curl.write_text('#!/bin/sh\n[ ! -e "$DOWN" ] || { printf "000 0"; exit 7; }\n'
                    'for a in "$@"; do case "$a" in text=*) printf "%s\\n" "${a#text=}" >> "$CAPTURE";; esac; done\nprintf "200 180"\n',
                    encoding='utf-8', newline='\n')
    curl.chmod(0o755)
    capture, down, heartbeat = (tmp_path/n for n in ('sent.txt', 'down', 'heartbeat'))
    env = {**os.environ, 'PATH': str(bindir)+os.pathsep+os.environ['PATH'], 'CAPTURE': capture.as_posix(),
           'DOWN': down.as_posix(), 'KERVAX_HEARTBEAT': heartbeat.as_posix(),
           'KERVAX_WD_STATE': (tmp_path/'state').as_posix(), 'KERVAX_WD_STRIKES': '2'}

    def run(age):
        heartbeat.write_text(f'ts={int(time.time())-age}\nalerts_ok=1\ntg_token=fixture\ntg_chat=1\n', encoding='utf-8')
        subprocess.run([bash, str(Path(__file__).parents[2]/'ops/panel-watchdog.sh')], env=env, check=True, timeout=20)
        return capture.read_text(encoding='utf-8').splitlines() if capture.exists() else []

    down.touch()
    for _ in range(3):
        assert run(5000) == []
    down.unlink()
    assert len(run(5000)) == 1
    assert len(run(5000)) == 1
    down.touch()
    assert len(run(0)) == 1
    down.unlink()
    sent = run(0)
    assert len(sent) == 2 and 'back to normal' in sent[1]


class Hook:
    """A real webhook on this host: keeps the texts it got and answers with `code`, or later than curl waits."""

    def __init__(self):
        hook = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                hook.got.append(json.loads(self.rfile.read(int(self.headers['Content-Length'])))['text'])
                if hook.code == 'slow':
                    time.sleep(3)
                    return
                self.send_response(hook.code)
                if hook.code == 302: self.send_header('Location', '/elsewhere')
                self.send_header('Content-Length', '0')
                self.end_headers()

            def log_message(self, *args): pass

        self.got, self.code = [], 200
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.handle_error = lambda *args: None
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def watchdog(tmp_path):
    """run(down, minute) with the real curl, a real webhook and a clock of its own; the state file is watchdog.state."""
    bash = shutil.which('bash')
    if sys.platform != 'linux' or not bash or not shutil.which('curl'):
        pytest.skip('Bash and curl are required')
    hook, bindir, heartbeat = Hook(), tmp_path/'bin', tmp_path/'heartbeat'
    bindir.mkdir()
    script = tmp_path/'watchdog.sh'     # the same script with a shorter wait for an answer
    text = (Path(__file__).parents[2]/'ops/panel-watchdog.sh').read_text(encoding='utf-8')
    assert text.count('--max-time 15') == 1
    script.write_text(text.replace('--max-time 15', '--max-time 1'), encoding='utf-8', newline='\n')
    (bindir/'date').write_text('#!/bin/sh\necho "$FAKE_NOW"\n', encoding='utf-8', newline='\n')
    (bindir/'date').chmod(0o755)
    hook.state, hook.port = tmp_path/'state', hook.server.server_address[1]

    def run(down, minute):
        now = 1800000000+minute*60
        heartbeat.write_text(f'ts={now-(5000 if down else 0)}\nalerts_ok=1\npanel=p\nwebhook=http://127.0.0.1:{hook.port}/x\n', encoding='utf-8')
        subprocess.run([bash, str(script)], check=True, timeout=30, env={
            **os.environ, 'PATH': str(bindir)+os.pathsep+os.environ['PATH'], 'FAKE_NOW': str(now), 'no_proxy': '*',
            'KERVAX_HEARTBEAT': str(heartbeat), 'KERVAX_WD_STATE': str(hook.state), 'KERVAX_WD_STRIKES': '2'})
        return len(hook.got)

    hook.run = run
    yield hook
    hook.server.shutdown()


@pytest.mark.parametrize('code', [500, 404, 302, 'slow'])
def test_watchdog_does_not_flood_a_webhook_that_takes_the_message_and_answers_with_an_error(watchdog, code):
    """Was: the same alarm on every run, and no recovery after it, because the alarm was never counted as sent."""
    watchdog.code = code
    assert [watchdog.run(True, 5*n) for n in range(12)] == [0, 1, 2, 3, 3, 3, 3, 3, 3, 3, 3, 3]
    assert watchdog.run(True, 74) == 3 and watchdog.run(True, 75) == 4 and watchdog.run(True, 80) == 4    # once an hour
    assert all('no heartbeat' in text for text in watchdog.got)
    # the recovery follows an alarm nobody confirmed, under the same limit
    assert [watchdog.run(False, 85+5*n) for n in range(5)] == [5, 6, 7, 7, 7]
    assert all('back to normal' in text for text in watchdog.got[4:])
    # a new failure is a new alarm, at once
    watchdog.code = 200
    assert [watchdog.run(True, 110+5*n) for n in range(4)] == [7, 8, 8, 8]
    assert watchdog.run(False, 130) == 9 and watchdog.run(False, 135) == 9
    assert watchdog.state.read_text().split() == ['ok', '0', '0', str(watchdog.state.read_text().split()[3])]


def test_watchdog_gives_up_an_unconfirmed_recovery_after_a_day(watchdog):
    assert watchdog.run(True, 0) == 0 and watchdog.run(True, 5) == 1
    watchdog.code = 500
    for hour in range(40): watchdog.run(False, 60+hour*60)
    assert len(watchdog.got) == 1+27
    assert watchdog.state.read_text().splitlines()[0] == 'ok'


def test_watchdog_sends_as_soon_as_the_network_is_back(watchdog):
    """A request that did not leave reached nobody: no limit for it, and no recovery of an alarm nobody saw."""
    port, watchdog.port = watchdog.port, 1
    assert [watchdog.run(True, 5*n) for n in range(8)] == [0]*8
    watchdog.port = port
    assert watchdog.run(True, 40) == 1
    watchdog.port = 1
    watchdog.run(False, 45)
    watchdog.port = port
    assert watchdog.run(False, 50) == 2 and 'back to normal' in watchdog.got[1]
    watchdog.port = 1
    assert [watchdog.run(True, 55), watchdog.run(True, 60), watchdog.run(False, 65)] == [2, 2, 2]
    watchdog.port = port
    assert watchdog.run(False, 70) == 2


@pytest.mark.parametrize('state,down,sent', [('problem\n7\n', True, 0), ('problem\n7\n', False, 1), ('ok\n1\n', True, 1),
                                             ('ok\n0\n', False, 0), ('', True, 0), ('x[$(id)]\n1\ny\n-1\n', True, 1)])
def test_watchdog_reads_the_state_file_of_two_lines(watchdog, state, down, sent):
    watchdog.state.write_text(state)
    assert watchdog.run(down, 0) == sent


# argv of a curl call, then the lines of its config from stdin (-K -) as cfg:<line>
CURL_STUB = ('#!/bin/sh\nprintf "%s\\n" "$@" >> "$ARGS"\n'
             'k=""; for a in "$@"; do [ "$k" = -K ] && [ "$a" = - ] && sed "s/^/cfg:/" >> "$ARGS"; k=$a; done\n'
             'printf "==\\n" >> "$ARGS"\nprintf "200 180"\n')


def _url(call):
    """The address of a curl call: only in its config on stdin, never in argv."""
    assert '--url' not in call and not any(a.startswith('http') for a in call), call
    urls = [a[len('cfg:url = "'):-1] for a in call if a.startswith('cfg:url = "') and a.endswith('"')]
    assert len(urls) == 1, call
    return urls[0]


def _watchdog_curl_calls(tmp_path, values, extra='', link=False, rc=0):
    """Run the watchdog against a failing heartbeat; return the argv of every curl call.
    link: the heartbeat path is a symlink to the written file."""
    bash = shutil.which('bash')
    if not bash:
        pytest.skip('Bash is required')
    bindir = tmp_path/'bin'
    bindir.mkdir()
    args, state, heartbeat = (tmp_path/name for name in ('args.txt', 'state', 'heartbeat'))
    curl = bindir/'curl'
    curl.write_text(CURL_STUB,
                    encoding='utf-8', newline='\n')
    curl.chmod(0o755)
    env = {**os.environ, 'PATH': str(bindir)+os.pathsep+os.environ['PATH'], 'ARGS': args.as_posix(),
           'KERVAX_HEARTBEAT': heartbeat.as_posix(), 'KERVAX_WD_STATE': state.as_posix(),
           'KERVAX_WD_STRIKES': '1'}
    values = {'ts': int(time.time()), 'alerts_ok': 0, 'panel': 'panel.example.test', **values}
    target = tmp_path/'heartbeat.real' if link else heartbeat
    target.write_text(''.join(f'{k}={v}\n' for k, v in values.items())+extra, encoding='utf-8')
    if link:
        heartbeat.symlink_to(target)
    p = subprocess.run([bash, str(Path(__file__).parents[2]/'ops/panel-watchdog.sh')],
                       env=env, capture_output=True, timeout=20)
    assert p.returncode == rc, p.stderr.decode(errors='replace')
    text = args.read_text(encoding='utf-8') if args.exists() else ''
    return [call.splitlines() for call in text.split('==\n') if call]


def test_watchdog_heartbeat_values_never_become_curl_options(tmp_path):
    """The heartbeat is written by the container, curl runs as root: "-K <heartbeat>" in webhook
    plus injected url=/output= lines used to make curl read the heartbeat as its config."""
    hb = (tmp_path/'heartbeat').as_posix()
    calls = _watchdog_curl_calls(tmp_path, {
        'tg_token': '123456:TEST-token', 'tg_chat': '-1001234567890',
        'tg_api': 'file:///etc/passwd', 'webhook': f'-K{hb}'},
        extra=f'url=file:///etc/passwd\noutput={(tmp_path/"pwned").as_posix()}\n')
    assert not [a for call in calls for a in call if (a.startswith('-K') and a != '-K') or hb in a]
    # -K only ever reads the config this script pipes in
    assert all(call[call.index('-K')+1] == '-' for call in calls if '-K' in call)
    assert len(calls) == 1, calls
    tg = calls[0]
    # a broken mirror address falls back to the default API; a negative chat id still works
    assert _url(tg) == 'https://api.telegram.org/bot123456:TEST-token/sendMessage'
    # the bot token is never in argv: /proc/<pid>/cmdline is open to every user of the host
    assert not [a for a in tg if 'TEST-token' in a and not a.startswith('cfg:')]
    assert 'chat_id=-1001234567890' in tg
    assert tg[tg.index('--proto')+1] == '=http,https'


def test_watchdog_sends_to_https_webhook_and_mirror_via_url(tmp_path):
    calls = _watchdog_curl_calls(tmp_path, {
        'tg_token': '123456:TEST-token', 'tg_chat': '@alerts_example', 'tg_api': 'http://[2001:db8::1]:8081',
        'webhook': 'https://hook.example.test/kervax'})
    urls = sorted(_url(call) for call in calls)
    assert urls == ['http://[2001:db8::1]:8081/bot123456:TEST-token/sendMessage', 'https://hook.example.test/kervax']
    assert all(call[call.index('--proto')+1] == '=http,https' for call in calls)
    # -q first: root's ~/.curlrc is not read; -g: no [1-99999] globbing in the address
    assert all(call[0] == '-q' and '-g' in call for call in calls)


def _alarm(calls):
    return [a[len('text='):] for call in calls for a in call if a.startswith('text=')]


def test_watchdog_heartbeat_numbers_never_run_code(tmp_path):
    """ts went into $(( )) as is: bash expands an array index there, so NOW[$(cmd)0] ran cmd as root.
    A broken ts is a broken heartbeat: the alarm still comes."""
    marker = tmp_path/'marker'
    calls = _watchdog_curl_calls(tmp_path, {
        'ts': f'NOW[$(touch {marker.as_posix()})0]', 'alerts_ok': 1,
        'tg_token': '123456:TEST-token', 'tg_chat': '-1001234567890'})
    assert not marker.exists()
    assert len(_alarm(calls)) == 1 and 'no heartbeat' in _alarm(calls)[0]


def test_watchdog_leading_zero_tick_still_alarms(tmp_path):
    """tick=08 is not octal: "value too great for base" used to cut the checks and mute the alarm."""
    calls = _watchdog_curl_calls(tmp_path, {
        'alerts_ok': 1, 'tick': '08', 'tick_max': 900, 'stage_fail': '0',
        'tg_token': '123456:TEST-token', 'tg_chat': '-1001234567890'})
    assert len(_alarm(calls)) == 1 and 'tick stuck' in _alarm(calls)[0]


def test_watchdog_symlinked_heartbeat_counts_as_missing(tmp_path):
    """A symlink is not read at all: the watchdog records the problem, and without credentials from
    the heartbeat it has nobody to send it to (as with a missing heartbeat)."""
    calls = _watchdog_curl_calls(tmp_path, {
        'alerts_ok': 1, 'tg_token': '123456:TEST-token', 'tg_chat': '-1001234567890'}, link=True, rc=1)
    assert calls == []
    assert (tmp_path/'state').read_text(encoding='utf-8').splitlines()[:2] == ['problem', '1']


@pytest.mark.parametrize('token,chat', [('-o/tmp/x', '-1001234567890'), ('123456:TEST-token', '-100 123'),
                                        ('123456:TEST-token', '-K/tmp/x'), ('123456:TEST-token', '-'),
                                        ('123:x"\noutput = "/tmp/x', '-1001234567890'), ('123:x\\', '-1001234567890')])
def test_watchdog_skips_unsafe_telegram_values(tmp_path, token, chat):
    calls = _watchdog_curl_calls(tmp_path, {'tg_token': token, 'tg_chat': chat})
    assert calls == []


def test_watchdog_heartbeat_from_the_future_alarms(tmp_path):
    """A negative age used to pass as a fresh heartbeat for as long as ts stayed ahead."""
    calls = _watchdog_curl_calls(tmp_path, {
        'ts': int(time.time()) + 3600, 'alerts_ok': 1,
        'tg_token': '123456:TEST-token', 'tg_chat': '-1001234567890'})
    assert len(_alarm(calls)) == 1 and 'in the future' in _alarm(calls)[0]


def test_watchdog_drops_webhook_with_control_characters(tmp_path):
    """A heartbeat written past the API (old value, restored backup): a webhook ending in \\r is not
    used, Telegram still gets the alarm."""
    calls = _watchdog_curl_calls(tmp_path, {
        'tg_token': '123456:TEST-token', 'tg_chat': '-1001234567890',
        'webhook': 'https://hook.example.test/kervax\r'})
    assert len(calls) == 1, calls
    assert _url(calls[0]) == 'https://api.telegram.org/bot123456:TEST-token/sendMessage'


# --- JSON вебхука, путь к пульсу, отсутствие пульса ---


TOOLS = ('date', 'dd', 'tr', 'grep', 'cut', 'sed', 'timeout', 'cat', 'head', 'tail')


def _isolated_run(tmp_path, values, python: bool, env_extra=None, heartbeat=True):
    """Watchdog с PATH только из нужных утилит: python3 есть или нет - по выбору теста."""
    bash = shutil.which('bash')
    if not bash or any(shutil.which(t) is None for t in TOOLS):
        pytest.skip('Bash and coreutils are required')
    bindir = tmp_path/'bin'
    bindir.mkdir()
    for tool in TOOLS:
        (bindir/tool).symlink_to(shutil.which(tool))
    if python:
        (bindir/'python3').symlink_to(sys.executable)
    for name, body in {
        'curl': CURL_STUB,
        'hostname': '#!/bin/sh\nprintf "panel-fixture\\n"\n',
        'logger': '#!/bin/sh\nprintf "%s\\n" "$*" >> "$SYSLOG"\n',
        'docker': '#!/bin/sh\ncase "$*" in *working_dir*) printf "%s\\n" "$PANEL_WD" ;; *) exit 1 ;; esac\n',
    }.items():
        (bindir/name).write_text(body, encoding='utf-8', newline='\n')
        (bindir/name).chmod(0o755)
    args, state, syslog = tmp_path/'args.txt', tmp_path/'state', tmp_path/'syslog'
    env = {'PATH': str(bindir), 'HOME': str(tmp_path), 'ARGS': args.as_posix(), 'SYSLOG': syslog.as_posix(),
           'KERVAX_WD_STATE': state.as_posix(), 'KERVAX_WD_STRIKES': '1', 'LC_ALL': 'C', **(env_extra or {})}
    hb = tmp_path/'heartbeat'
    env.setdefault('KERVAX_HEARTBEAT', hb.as_posix())
    if heartbeat:
        target = Path(env['KERVAX_HEARTBEAT']) if env['KERVAX_HEARTBEAT'] else hb
        target.parent.mkdir(parents=True, exist_ok=True)
        values = {'ts': int(time.time()), 'alerts_ok': 0, **values}
        target.write_text(''.join(f'{k}={v}\n' for k, v in values.items()), encoding='utf-8')
    if not env['KERVAX_HEARTBEAT']:
        del env['KERVAX_HEARTBEAT']
    p = subprocess.run([bash, str(Path(__file__).parents[2]/'ops/panel-watchdog.sh')],
                       env=env, capture_output=True, timeout=20)
    text = args.read_text(encoding='utf-8') if args.exists() else ''
    calls = [call.splitlines() for call in text.split('==\n') if call]
    return p, calls, (syslog.read_text(encoding='utf-8') if syslog.exists() else '')


@pytest.mark.parametrize('python', [True, False])
def test_watchdog_webhook_body_is_valid_json_with_control_characters(tmp_path, python):
    """The panel name comes from the heartbeat: escaping only \\ and " left \\r, \\t and ESC raw,
    and the webhook got broken JSON. With python3 every character is escaped, without it control
    characters are dropped."""
    p, calls, _ = _isolated_run(tmp_path, {
        'panel': 'pa"n\\el\t\x1b[31m\x01x\r', 'webhook': 'https://hook.example.test/kervax'}, python)
    assert p.returncode == 0, p.stderr.decode(errors='replace')
    assert len(calls) == 1, calls
    body = json.loads(calls[0][calls[0].index('--data')+1])
    assert list(body) == ['text'] and 'alert delivery failed' in body['text']
    if python:
        assert 'pa"n\\el\t\x1b[31m\x01x\r' in body['text']
    else:
        assert 'pa"n\\el[31mx' in body['text']


def test_watchdog_finds_the_heartbeat_of_the_panel_from_its_database_container(tmp_path):
    """Was: the default path /root/kervax/data/heartbeat, while quickstart installs into /opt/kervax
    and ops/deploy.sh into /app/kervax - a watchdog installed as documented never saw a heartbeat."""
    panel = tmp_path/'srv'/'panel'
    (panel/'data').mkdir(parents=True)
    (panel/'data'/'heartbeat').write_text(
        ''.join(f'{line}\n' for line in (f'ts={int(time.time())}', 'alerts_ok=0',
                                          'tg_token=123456:TEST-token', 'tg_chat=-1001234567890')),
        encoding='utf-8')
    p, calls, syslog = _isolated_run(tmp_path, {}, True, heartbeat=False,
                                     env_extra={'KERVAX_HEARTBEAT': '', 'PANEL_WD': panel.as_posix()})
    assert p.returncode == 0, p.stderr.decode(errors='replace')
    assert len(calls) == 1 and any('alert delivery failed' in a for a in calls[0]), calls
    assert syslog == ''


def test_watchdog_without_a_heartbeat_fails_loudly(tmp_path):
    """No heartbeat - no channel to alert through: the watchdog says so in syslog and exits non-zero
    instead of staying silent for good."""
    p, calls, syslog = _isolated_run(tmp_path, {}, True, heartbeat=False)
    assert p.returncode == 1
    assert calls == []
    assert 'no heartbeat' in syslog and 'kervax-watchdog' in syslog
    assert (tmp_path/'state').read_text(encoding='utf-8').splitlines()[:2] == ['problem', '1']


def test_watchdog_looks_in_the_usual_places_in_the_order_of_the_backup_scripts():
    """With no container label all three take the same panel: ops/deploy.sh's /app/kervax first."""
    import re
    ops = Path(__file__).parents[2]/'ops'
    orders = {name: re.findall(r'^\s*for d in (/[^;]+); do$', (ops/name).read_text(encoding='utf-8'), re.M)
              for name in ('panel-watchdog.sh', 'panel-pgdump.sh', 'panel-restore-test.sh')}
    assert orders['panel-watchdog.sh'] == orders['panel-pgdump.sh'] == orders['panel-restore-test.sh']
    assert orders['panel-watchdog.sh'] == ['/app/kervax /opt/kervax /root/kervax']
