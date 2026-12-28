"""Exercise the actual POSIX deployment runner, including failed snapshots and rollback.

Docker is a fault-injecting executable: filesystem changes, tar, flock, process exit
codes and status files are real. No test needs a production panel or credentials.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

import pytest


DEPLOY = Path(__file__).resolve().parents[2] / "ops/deploy.sh"
SCRIPT = Path(__file__).resolve().parents[2] / "ops/deploy-remote.sh"
TIMEOUT = 600  # a panel that does not answer is polled 60 times, each through a new process: minutes on a busy machine
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux POSIX deploy runner")


DOCKER = r'''#!/usr/bin/env python3
import json, os, pathlib, sys, time
a = sys.argv[1:]
s = pathlib.Path(os.environ['DEPLOY_FIXTURE_STATE'])
with (s/'calls').open('a') as f: f.write(json.dumps(a)+'\n')
mode = os.environ.get('DEPLOY_FIXTURE_MODE', '')
if a[0] == 'inspect':
    if 'slice .Name' in a[2]:
        image = 'local/caddy-cloudflare:1' if mode == 'caddy-refuses-own-build' else 'fixture/caddy-docker-proxy:latest'
        print('app-1|fixture/app:1|"sh" ["-c","until nc -z docker-proxy 2375; do sleep 1; done; exec app"]\n'
              'docker-api-1|fixture/socket-proxy:1|"/socket-proxy" ["-allowfrom=caddy-docker-proxy"]\n'
              'proxy-caddy-1|%s|"/bin/caddy" ["docker-proxy"]' % image
              if a[-1] == 'caddy-id' else '')
        sys.exit(0)
    if 'config-hash' in a[2]:
        print('db-hash')
        sys.exit(0)
    if mode.startswith('watch-') and a[-1] == 'kervax-backend-1' and '.Id' in a[2]:
        n = int((s/'up-count').read_text()) if (s/'up-count').exists() else 0
        ident = f'sha256:container-{n}'
        came_up = (s/'came-up').exists()
        if 'RestartCount' not in a[2]: print(ident); sys.exit(0)
        with (s/f'polls-{n}').open('a') as f: f.write('.')
        polls = (s/f'polls-{n}').stat().st_size
        loop = mode == 'watch-both-loop' or mode in ('watch-loop', 'watch-workers') and n == 1
        if mode == 'watch-old-loop' and polls < 40: print(f'sha256:container-{n-1} {90+polls} unhealthy')
        elif mode == 'watch-workers': print(ident, 0, 'starting')  # the container runs, uvicorn restarts its workers
        elif loop: print(ident, polls, 'unhealthy' if polls % 2 else 'starting')
        elif mode == 'watch-restarted': print(ident, 2, 'starting')
        elif mode == 'watch-slow-docker': print(ident, 0, 'healthy' if came_up else 'starting')
        elif mode == 'watch-late-migration': print(ident, min(polls, 3), 'starting')  # the fourth start migrates
        elif mode == 'watch-healthy': print(ident, 5, 'healthy')
        elif mode == 'watch-no-health': print(ident, polls)
        else: print(ident, 0, 'starting')
        sys.exit(0)
    if mode == 'watch-slow-docker' and 'Health.Status' in a[2]:  # asked again, by id
        print('healthy' if (s/'came-up').exists() else 'starting')
        sys.exit(0)
    if a[2] == '{{.State.StartedAt}}':
        from datetime import datetime, timezone
        print(datetime.fromtimestamp(time.time()-1, timezone.utc).isoformat())
        sys.exit(0)
    if a[-1] == 'kervax-scheduler-1' and mode != 'migrates' and not mode.startswith('late-'):
        if mode not in ('old-scheduler', 'foreign-scheduler') or (s/'scheduler-gone').exists(): sys.exit(1)
        print('["python","-m","app.scheduler_run"]' if mode == 'old-scheduler' else '["cron","-f"]')
        sys.exit(0)
    service = a[-1].removeprefix('kervax-').removesuffix('-1')
    print('fixture-'+service+':latest' if 'Config.Image' in a[2] else 'sha256:old-'+service)
elif a[:2] == ['image', 'inspect'] and (s/'gone').exists() and a[-1] in (s/'gone').read_text().split():
    print('Error response from daemon: No such image: '+a[-1], file=sys.stderr); sys.exit(1)
elif a[:2] == ['image', 'inspect']:
    if a[-1] == 'postgres:fixture' and mode in ('db-pull-fail', 'db-pulled'): sys.exit(0)
    print('sha256:older-image')
elif a[0] == 'ps':
    if mode.startswith('caddy-'): print('caddy-id')
    if (s/'running').exists(): print('other-app-1\n' + (s/'running').read_text())
elif a[0] in ('stop', 'start') and mode.startswith('late-') and 'kervax-backend-1' in a:
    if mode == 'late-stuck': sys.exit(1)
    (s/'running').write_text('\n'.join(a[1:]) if a[0] == 'start' else '')
    if mode.startswith('late-commit'): (s/'schema').write_text('0142')  # the migration ends before the process does
elif a[0] == 'tag':
    if mode == 'tag-fail' and a[-1].endswith(':prev'): sys.exit(23)
    tags = json.loads((s/'tags').read_text()) if (s/'tags').exists() else {}
    tags[a[2]] = a[1]
    (s/'tags').write_text(json.dumps(tags))
elif a[0] == 'compose':
    if 'config' in a and '--hash' in a:
        new = mode.startswith('db-') and pathlib.Path('app.txt').read_text() == 'new application'
        print('db ' + ('new-db-hash' if new else 'db-hash'))
    elif 'config' in a and '--images' in a:
        print('postgres:fixture')
    elif 'pull' in a:
        if mode == 'db-pull-fail': print('manifest unknown', file=sys.stderr); sys.exit(27)
    elif 'config' in a and mode.startswith('caddy-') and not (s/'asked').exists():
        print(json.dumps({'services':{'frontend':{'labels':{'caddy':'panel.example.test',
                          'caddy.handle_1.@denied.not.remote_ip':'::1/128  192.0.2.0/99'}}}}, indent=2))
    elif 'config' in a:
        print(json.dumps({'services':{'backend':{'environment':{'KERVAX_AGENT_SOURCE_GUARD':'1'}}}}))
    elif a[1:] == ['version', '--short']:
        print('2.20.2' if mode == 'compose-old' else '2.40.3+ds1-0ubuntu1')
    elif 'build' in a:
        (s/'built').touch()
        if mode == 'build-fail': sys.exit(24)
    elif 'up' in a:
        n = int((s/'up-count').read_text())+1 if (s/'up-count').exists() else 1
        (s/'up-count').write_text(str(n))
        (s/'health').write_text('1.8.81' if pathlib.Path('app.txt').read_text() == 'new application' else '1.8.80')
        print('Container fixture-frontend recreated', file=sys.stderr)
        if mode.startswith('watch-') and not (mode in ('watch-loop', 'watch-workers') and n > 1):
            # the docker CLI runs compose as a process of its own: a signal ends the CLI at once, compose a bit later
            import signal
            if os.fork():
                signal.signal(signal.SIGTERM, lambda *_: os._exit(130))
                sys.exit(os.waitstatus_to_exitcode(os.wait()[1]))
            polls = s/f'polls-{n}'
            count = lambda f, what='.': f.read_text().count(what) if f.exists() else 0
            def interrupted(*_):
                # it ends after three more pauses of the script, or once the rollback did not wait for it
                pauses = count(s/'calls', '["sleep", "1"]')
                while count(s/'calls', '["sleep", "1"]') < pauses+3 and int((s/'up-count').read_text()) == n: time.sleep(0.01)
                with (s/'calls').open('a') as f: f.write(json.dumps(['up-interrupted', n])+'\n')
                os._exit(130)
            signal.signal(signal.SIGTERM, interrupted)
            # the end comes by the number of polls, however slow the machine; by the clock only if nobody polls or it hangs
            began = time.time()
            while count(polls) < 50 and time.time() < began+(500 if polls.exists() else 60): time.sleep(0.02)
            os._exit(1 if mode in ('watch-loop', 'watch-workers', 'watch-both-loop', 'watch-no-health') else 0)
        if mode == 'up-fail' or mode == 'first-up-fail' and n == 1: sys.exit(25)
        if mode.startswith('late-'):  # the new backend is in its migration and does not answer
            services = a[a.index('--no-build')+1:]
            # the scheduler stays created until the backend is healthy
            if '-up' not in mode and n == 1 and 'scheduler' in services: services.remove('scheduler')
            (s/'running').write_text('\n'.join(f'kervax-{x}-1' for x in services))
            if n == 1:
                (s/'health').write_text('silent')
                sys.exit(0 if '-up' in mode else 25)
            if mode == 'late-abort-up-fail':
                (s/'running').write_text('')
                sys.exit(25)
            # compose stops the new backend here, if nobody did
            if mode.startswith('late-commit') and not (s/'downgraded').exists(): (s/'schema').write_text('0142')
            (s/'health').write_text('1.8.80' if not (s/'schema').exists() or (s/'schema').read_text() == '0141' else 'broken')
        if mode in ('changed-schema', 'rollback-db-fail', 'rollback-db-empty'):
            (s/'health').write_text('broken')
        if mode == 'migrates':  # the new release migrates and falls over, the old one runs only on its own schema
            new = pathlib.Path('app.txt').read_text() == 'new application'
            if new: (s/'schema').write_text('0142')
            (s/'health').write_text('1.8.80' if not new and (s/'schema').read_text() == '0141' else 'broken')
            (s/'restarting').write_text('backend' if new else '')
    elif 'stop' in a:
        if mode == 'migrates': (s/'restarting').write_text('')
        if mode.startswith('late-'): (s/'running').write_text('')
    elif 'run' in a:
        sys.stdin.read()  # an attached container takes what is typed after the command
        (s/'schema').write_text(a[-1])
        (s/'downgraded').touch()
        if mode == 'migrates' and (s/'restarting').read_text(): (s/'schema').write_text('0142')  # docker restarted the new backend meanwhile
elif a[0] == 'exec':
    if 'validate' in a:
        text = sys.stdin.read()
        if mode == 'caddy-cannot' or 'proxy-caddy-1' not in a: print('Error: open -: no such file or directory')
        elif 'panel.example.test {' in text and '192.0.2.0/99' in text:
            (s/'asked').touch()
            why = "loading: provision http.matchers.remote_ip: parsing CIDR expression '192.0.2.0/99': out of range"
            if mode in ('caddy-refuses', 'caddy-refuses-own-build'): print('Error: ' + why)
            if mode == 'caddy-refuses-json': print('{"level":"error","ts":1.5,"msg":"' + why + '"}')
    elif a[1] == 'kervax-scheduler-1' and a[2] == 'sed':
        print((s/'health').read_text() if (s/'health').exists() else '1.8.80')
    elif 'agent_source_guard' in a[-1]:
        print('0' if mode == 'agent-runtime-off' else '1')
    elif 'SELECT id,last_seen FROM servers' in a[-1]:
        if mode == 'agent-baseline-empty': print('[]')
        else:
            baseline=s/'agent-baseline-time'
            if not baseline.exists(): baseline.write_text(str(time.time()-5))
            seen=float(baseline.read_text()) if mode == 'agent-stalled' or not (s/'up-count').exists() else time.time()
            print(json.dumps([[101,seen]]))
    elif 'psql' in a:
        with (s/'pgpassword').open('a') as f: f.write(os.environ.get('PGPASSWORD', '-')+'\n')
        if mode == 'snapshot-db-fail' or mode == 'rollback-db-fail' and (s/'built').exists(): sys.exit(26)
        if mode == 'snapshot-db-empty' or mode == 'rollback-db-empty' and (s/'built').exists(): sys.exit(0)
        if mode == 'snapshot-db-multiple': print('0141\n0142')
        elif mode == 'migrates' or mode.startswith('late-'): print((s/'schema').read_text() if (s/'schema').exists() else '0141')
        else: print('0142' if mode == 'changed-schema' and (s/'built').exists() else '0141')
    else:
        version = (s/'health').read_text() if (s/'health').exists() else '1.8.80'
        if version == 'silent':
            with (s/'unanswered').open('a') as f: f.write('.')
            if mode != 'late-answer' or (s/'unanswered').stat().st_size < 3: sys.exit(1)
            version = '1.8.81'
        print(json.dumps({'version':version, 'db':'ok'}, separators=(',', ':')))
elif a[:3] == ['rm', '-f', 'kervax-scheduler-1']:
    (s/'scheduler-gone').touch()
elif a[0] == 'logs':
    if mode == 'snapshot-logs-fail': sys.exit(27)
    print('fixture service running')
    if mode in ('watch-workers', 'watch-restarted', 'watch-late-migration', 'watch-slow-docker') and a[-1] == 'sha256:container-1':
        polls = (s/'polls-1').stat().st_size
        dead = polls if mode == 'watch-workers' else 2 if mode == 'watch-restarted' else 3 * (polls != 40)  # once no log
        if mode == 'watch-slow-docker':  # the third fall is seen late: the backend came up while the log was read
            dead = 6 if polls < 40 else 9
            if polls >= 40: (s/'came-up').touch()
        for pid in range(dead): print(f'INFO:     Child process [{pid}] died', file=sys.stderr)
'''


TAR = r'''#!/usr/bin/env python3
import os, pathlib, sys
a = sys.argv[1:]
mode = os.environ.get('DEPLOY_FIXTURE_MODE', '')
if mode == 'snapshot-tar-fail' and a[0] == 'cf' and a[1].endswith('/prev-src.tar'):
    pathlib.Path(a[1]).write_bytes(b'partial archive')
    sys.exit(28)
if mode == 'unpack-fail' and a[0] == 'xf' and a[1].endswith('/src.tar'):
    pathlib.Path(a[-1], 'app.txt').write_text('partially unpacked')
    sys.exit(28)
if mode == 'agent-unpack-fail' and a[0] == 'xf' and a[1].endswith('/agent.tar'):
    pathlib.Path(a[-1], 'manifest.json').write_text('partially unpacked manifest')
    sys.exit(28)
os.execv(os.environ['DEPLOY_FIXTURE_TAR'], [os.environ['DEPLOY_FIXTURE_TAR']]+a)
'''


# A fake clock for `date +%s` only: each call advances it by DEPLOY_FIXTURE_CLOCK_STEP seconds.
DATE = r'''#!/usr/bin/env python3
import os, pathlib, sys
a = sys.argv[1:]
if a != ['+%s']:
    os.execv(os.environ['DEPLOY_FIXTURE_DATE'], [os.environ['DEPLOY_FIXTURE_DATE']]+a)
s = pathlib.Path(os.environ['DEPLOY_FIXTURE_STATE'])
clock = s/'clock'
now = int(clock.read_text()) if clock.exists() else 1000000
clock.write_text(str(now + int(os.environ.get('DEPLOY_FIXTURE_CLOCK_STEP', '0'))))
print(now)
'''


SLEEP = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
s = pathlib.Path(os.environ['DEPLOY_FIXTURE_STATE'])
with (s/'calls').open('a') as f: f.write(json.dumps(['sleep']+sys.argv[1:])+'\n')
'''


CP = r'''#!/usr/bin/env python3
import os, pathlib, sys
a = sys.argv[1:]
if os.environ.get('DEPLOY_FIXTURE_MODE') == 'manifest-copy-fail' and a[0].endswith('/manifest.txt'):
    pathlib.Path(a[-1]).write_text('partial manifest')
    sys.exit(28)
os.execv(os.environ['DEPLOY_FIXTURE_CP'], [os.environ['DEPLOY_FIXTURE_CP']]+a)
'''


@pytest.fixture
def deployment(tmp_path):
    panel = tmp_path / 'panel'
    run = panel / '.deploy' / 'fixture-run'
    run.mkdir(parents=True)
    shutil.copyfile(SCRIPT, run / 'run.sh')
    (run / 'params').write_text("FILES='-f compose.yml'\nSERVICES='backend frontend'\n"
                              "EPOCH='fixture'\nVERSION='1.8.81'\nPREV_VERSION='1.8.80'\nREV='fixture'\n")
    old = {'app.txt': 'old application', 'removed.txt': 'old removed source',
           'orphan.txt': 'old orphan source', 'compose.yml': 'old compose'}
    protected = {'.env': 'KERVAX_JWT_SECRET=fixture-jwt\nKERVAX_ADMIN_PASSWORD=fixture-admin\n'
                         'KERVAX_DB_PASSWORD=fixture-only-placeholder\nKERVAX_BACKUP_KEY=\n',
                 'data/settings.json': 'saved settings', 'agent-signing/local.key': 'fixture marker',
                 'agent-dist/manifest.json': 'old signed manifest', 'agent-dist/manifest.sig': 'old signature'}
    for name, value in {**old, **protected}.items():
        p = panel / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(value)
    (panel / '.kervax-deployed').write_text('app.txt\nremoved.txt\ncompose.yml\n')
    payload = tmp_path / 'new'
    payload.mkdir()
    for name, value in {'app.txt': 'new application', 'new-only.txt': 'new file',
                        'compose.yml': 'new compose'}.items():
        (payload / name).write_text(value)
    with tarfile.open(run / 'src.tar', 'w') as archive:
        for p in payload.iterdir(): archive.add(p, arcname=p.name)
    (run / 'manifest.txt').write_text('app.txt\nnew-only.txt\ncompose.yml\n')
    (run / 'stale.txt').write_text('removed.txt\norphan.txt\n')
    seal(run)
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    for name, body in {'docker': DOCKER, 'tar': TAR, 'cp': CP, 'sleep': SLEEP, 'date': DATE}.items():
        p = bin_dir / name
        p.write_text(body)
        p.chmod(0o755)
    state = tmp_path / 'state'
    state.mkdir()
    env = {**os.environ, 'PATH': str(bin_dir)+os.pathsep+os.environ['PATH'],
           'DEPLOY_FIXTURE_STATE': str(state), 'DEPLOY_FIXTURE_TAR': shutil.which('tar'),
           'DEPLOY_FIXTURE_CP': shutil.which('cp'), 'DEPLOY_FIXTURE_DATE': shutil.which('date')}
    return panel, run, state, env, old, protected


def seal(run):
    """What deploy.sh does: the sha256 of the archive it sent goes into params."""
    digest = hashlib.sha256((run / 'src.tar').read_bytes()).hexdigest()
    params = [line for line in (run / 'params').read_text().splitlines() if not line.startswith('SRC_SHA256=')]
    (run / 'params').write_text('\n'.join(params + [f"SRC_SHA256='{digest}'"]) + '\n')


def execute(deployment, mode='', kind='run', shell='sh', **extra):
    panel, run, state, env, *_ = deployment
    result = subprocess.run([shell, str(run / 'run.sh'), kind],
                            env={**env, 'DEPLOY_FIXTURE_MODE': mode, **extra},
                            text=True, capture_output=True, timeout=TIMEOUT)
    status = (run / f'{kind}.status').read_text().strip()
    log = state / 'calls'
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return result, status, calls


def assert_protected(deployment):
    panel, _, _, _, _, protected = deployment
    for name, content in protected.items(): assert (panel / name).read_text() == content


def assert_old_sources(deployment):
    panel, _, _, _, old, _ = deployment
    for name, content in old.items(): assert (panel / name).read_text() == content
    assert not (panel / 'new-only.txt').exists()
    assert_protected(deployment)


@pytest.mark.parametrize('mode', ['snapshot-db-fail', 'snapshot-db-empty', 'snapshot-db-multiple',
                                 'snapshot-tar-fail', 'snapshot-logs-fail', 'tag-fail'])
def test_failed_snapshot_never_unpacks_or_recreates_containers(deployment, mode):
    result, status, calls = execute(deployment, mode)
    assert result.returncode != 0, result.stdout+result.stderr
    assert status == 'snapshot-failed'
    assert not any(a[0] == 'compose' for a in calls)
    assert_old_sources(deployment)


@pytest.mark.parametrize('managed', [False, True])
def test_failed_build_restores_files_and_immutable_image_tags(deployment, managed):
    panel, run, _, _, _, _ = deployment
    if not managed: (panel / '.kervax-deployed').unlink()
    result, status, calls = execute(deployment, 'build-fail')
    assert result.returncode != 0
    assert status == 'build-failed'
    assert not any(a[0] == 'compose' and 'up' in a for a in calls)
    assert ['tag', 'sha256:old-backend', 'fixture-backend:latest'] in calls
    assert ['tag', 'sha256:old-frontend', 'fixture-frontend:latest'] in calls
    assert (panel / '.kervax-deployed').exists() == managed
    assert_old_sources(deployment)


def test_too_old_compose_fails_like_a_build_and_restores_files(deployment):
    # compose.yml берет секреты из .env через secrets: environment (compose 2.23.1+): старый
    # compose не поднял бы выпуск, исходники возвращаются, контейнеры не трогаются
    result, status, calls = execute(deployment, 'compose-old')
    assert result.returncode != 0 and status == 'build-failed'
    assert 'docker compose 2.20.2 is older than 2.23.1' in result.stdout
    assert not any(a[0] == 'compose' and ('build' in a or 'up' in a) for a in calls)
    assert_old_sources(deployment)


def test_missing_backup_key_line_is_added_in_place(deployment):
    # установки до 1.8.27: строки KERVAX_BACKUP_KEY нет, а compose без нее не стартует (secrets:
    # environment). Дописывается пустая, остальное в .env (и его inode) как было
    panel, *_ = deployment
    env = panel / '.env'
    env.write_text('KERVAX_JWT_SECRET=fixture-jwt\nKERVAX_ADMIN_PASSWORD=fixture-admin\n'
                   'KERVAX_DB_PASSWORD=fixture-only-placeholder')            # без перевода строки в конце
    inode = env.stat().st_ino
    result, status, _ = execute(deployment)
    assert status == 'ok', result.stdout
    assert env.read_text() == ('KERVAX_JWT_SECRET=fixture-jwt\nKERVAX_ADMIN_PASSWORD=fixture-admin\n'
                               'KERVAX_DB_PASSWORD=fixture-only-placeholder\nKERVAX_BACKUP_KEY=\n')
    assert env.stat().st_ino == inode


@pytest.mark.parametrize('key', ['KERVAX_JWT_SECRET', 'KERVAX_ADMIN_PASSWORD', 'KERVAX_DB_PASSWORD'])
def test_missing_secret_line_stops_before_anything_changes(deployment, key):
    panel, _, _, _, _, protected = deployment
    protected['.env'] = ''.join(x + '\n' for x in protected['.env'].splitlines() if not x.startswith(key + '='))
    (panel / '.env').write_text(protected['.env'])
    result, status, calls = execute(deployment)
    assert result.returncode != 0 and status == 'failed'
    assert f'has no {key} line' in result.stdout and 'nothing was changed' in result.stdout
    assert not any(a[0] in ('tag', 'compose') for a in calls)
    assert_old_sources(deployment)


@pytest.mark.parametrize('mode', ['unpack-fail', 'agent-unpack-fail', 'manifest-copy-fail'])
def test_partially_published_delivery_restores_sources_and_signed_manifest(deployment, mode):
    if mode == 'agent-unpack-fail':
        with tarfile.open(deployment[1] / 'agent.tar', 'w'): pass
    result, status, calls = execute(deployment, mode)
    assert result.returncode != 0 and status == 'failed'
    assert not any(a[0] == 'compose' for a in calls)
    assert_old_sources(deployment)


def test_failed_compose_up_is_not_hidden_by_healthy_version(deployment):
    result, status, calls = execute(deployment, 'first-up-fail')
    assert result.returncode != 0 and status == 'rolled-back', result.stdout+result.stderr
    assert sum(a[0] == 'compose' and 'up' in a for a in calls) == 2
    assert 'compose failed to start the release' in result.stdout
    assert_old_sources(deployment)


@pytest.mark.parametrize('mode', ['watch-loop', 'watch-workers'])
@pytest.mark.parametrize('shell', ['sh', 'dash', 'bash'])
def test_backend_in_a_restart_loop_is_rolled_back_without_waiting_for_its_start_period(deployment, shell, mode):
    # Было: compose ждал здорового backend весь start_period (10 минут), и только потом начинался откат. Падает
    # либо контейнер, либо рабочие процессы uvicorn: их он перезапускает сам, контейнер при этом работает
    if shutil.which(shell) is None: pytest.skip(f'no {shell}')
    result, status, calls = execute(deployment, mode, shell=shell)
    assert result.returncode != 0 and status == 'rolled-back', result.stdout+result.stderr
    assert 'falls over after every start' in result.stdout and 'compose failed to start the release' in result.stdout
    ups = [i for i, a in enumerate(calls) if a[0] == 'compose' and 'up' in a]
    # the rollback starts its compose only once the interrupted one is gone
    assert len(ups) == 2 and ups[0] < calls.index(['up-interrupted', 1]) < ups[1]
    assert 'Container fixture-frontend recreated' in (deployment[1] / 'run-up.log').read_text()
    assert_old_sources(deployment)


@pytest.mark.parametrize('mode', ['watch-both-loop', 'watch-no-health'])
def test_restart_loop_of_the_previous_release_is_a_failed_rollback(deployment, mode):
    result, status, calls = execute(deployment, mode)
    assert result.returncode != 0 and status == 'failed', result.stdout+result.stderr
    assert [a for a in calls if a[0] == 'up-interrupted'] == [['up-interrupted', 1], ['up-interrupted', 2]]
    assert 'compose could not recreate the previous release' in result.stdout


@pytest.mark.parametrize('mode', ['watch-migrates', 'watch-restarted', 'watch-late-migration', 'watch-healthy', 'watch-old-loop',
                                  'watch-slow-docker'])
def test_slow_start_and_a_chance_restart_are_waited_for(deployment, mode):
    # a long migration, two restarts, a long migration after three falls (Было: прерывалась через 30 с после первого),
    # a backend that did come up, the restarts of the container being replaced, a third fall noticed only when
    # the backend is already up
    result, status, calls = execute(deployment, mode)
    assert result.returncode == 0 and status == 'ok', result.stdout+result.stderr
    polls = deployment[2] / 'polls-1'
    assert polls.exists() and polls.stat().st_size >= 50  # well past the 30 polls after which a loop is judged
    assert not any(a[0] == 'up-interrupted' for a in calls)
    assert sum(a[0] == 'compose' and 'up' in a for a in calls) == 1


def test_failed_compose_rollback_is_not_reported_as_restored(deployment):
    result, status, calls = execute(deployment, 'up-fail')
    assert result.returncode != 0 and status == 'failed'
    assert 'compose could not recreate the previous release' in result.stdout
    assert 'the panel is back on' not in result.stdout
    assert_protected(deployment)


def test_manual_rollback_without_recorded_schema_is_refused(deployment):
    result, status, calls = execute(deployment, kind='rollback')
    assert result.returncode != 0 and status == 'failed'
    assert 'no known previous migration' in result.stdout
    assert not any(a[0] in ('tag', 'compose') for a in calls)
    assert_old_sources(deployment)


@pytest.mark.parametrize('mode', ['changed-schema', 'rollback-db-fail', 'rollback-db-empty'])
def test_unknown_or_changed_schema_prevents_container_rollback(deployment, mode):
    result, status, calls = execute(deployment, mode)
    assert result.returncode != 0 and status == 'failed'
    assert sum(a[0] == 'compose' and 'up' in a for a in calls) == 1
    assert not any(a[0] == 'tag' and a[-1].endswith(':latest') for a in calls)
    assert not any(a[0] == 'stop' for a in calls)  # the backend answers: it is not taken down for a refusal
    assert_protected(deployment)


NO_SCHEDULER = 'the scheduler is not running, no alerts are sent. Once the backend is healthy:'


def set_services(run, services):
    params = (run / 'params').read_text().replace("SERVICES='backend frontend'", f"SERVICES='{services}'")
    (run / 'params').write_text(params)


@pytest.mark.parametrize('services', ['backend frontend', 'backend scheduler frontend'])
@pytest.mark.parametrize('mode', ['late-commit', 'late-commit-up'])
def test_migration_committed_while_the_backend_stops_refuses_the_rollback(deployment, mode, services):
    # Было: номер миграции читался при живом backend, она коммитилась до его остановки, и старый код вставал на
    # новую схему. С -up: compose доволен, а backend не ответил за время проверки
    panel, run, state, *_ = deployment
    set_services(run, services)
    result, status, calls = execute(deployment, mode)
    assert result.returncode != 0 and status == 'failed', result.stdout+result.stderr
    assert 'the migration changed: 0141 -> 0142' in result.stdout
    assert sum(a[0] == 'compose' and 'up' in a for a in calls) == 1
    assert (panel / 'app.txt').read_text() == 'new application'
    # the new release is left as it was, not stopped
    created = 'scheduler' in services and mode == 'late-commit'  # compose failed before it started the scheduler
    ran = ['kervax-backend-1'] + ['kervax-scheduler-1'] * ('scheduler' in services and not created)
    assert [a for a in calls if a[0] in ('stop', 'start')] == [['stop', *ran], ['start', *ran]]
    assert (state / 'running').read_text().split() == ran
    # Было: планировщик оставался created, алерты не уходили, и об этом не говорилось
    assert (NO_SCHEDULER in result.stdout) == created
    assert (f'  cd {panel} && docker compose -f compose.yml up -d --no-build scheduler\n' in result.stdout) == created
    assert_protected(deployment)


def test_scheduler_is_not_started_by_itself_after_a_rollback_that_failed(deployment):
    # Было: вместе с backend запускался и планировщик, уже прежнего выпуска, не дожидаясь здорового backend
    set_services(deployment[1], 'backend scheduler frontend')
    result, status, calls = execute(deployment, 'late-abort-up-fail')
    assert result.returncode != 0 and status == 'failed', result.stdout+result.stderr
    assert 'compose could not recreate the previous release' in result.stdout and NO_SCHEDULER in result.stdout
    assert [a for a in calls if a[0] in ('stop', 'start')] == [
        ['stop', 'kervax-backend-1', 'kervax-scheduler-1'], ['start', 'kervax-backend-1']]


def test_backend_that_answers_late_is_not_stopped(deployment):
    # Было: одного неответа (таймаут, 503) хватало, чтобы остановить работающий выпуск
    result, status, calls = execute(deployment, 'late-answer')
    assert status == 'rolled-back' and (deployment[2] / 'unanswered').stat().st_size == 3, result.stdout+result.stderr
    assert not any(a[0] in ('stop', 'start') for a in calls)


@pytest.mark.parametrize('mode', ['late-abort', 'late-abort-up'])
def test_migration_cut_short_by_the_stop_is_rolled_back(deployment, mode):
    result, status, calls = execute(deployment, mode)
    assert result.returncode != 0 and status == 'rolled-back', result.stdout+result.stderr
    stop = calls.index(['stop', 'kervax-backend-1'])
    ups = [i for i, a in enumerate(calls) if a[0] == 'compose' and 'up' in a]
    reads = [i for i, a in enumerate(calls) if a[0] == 'exec' and 'psql' in a]
    assert ups[0] < stop < reads[-1] < ups[1] and not any(ups[0] < i < stop for i in reads)
    assert not any(a[0] == 'start' for a in calls)
    assert_old_sources(deployment)


@pytest.mark.parametrize('services', ['backend frontend', 'backend scheduler frontend'])
def test_backend_that_could_not_be_stopped_is_not_rolled_back(deployment, services):
    set_services(deployment[1], services)
    result, status, calls = execute(deployment, 'late-stuck')
    assert result.returncode != 0 and status == 'failed', result.stdout+result.stderr
    assert 'could not stop: kervax-backend-1' in result.stdout and 'rollback is unsafe' in result.stdout
    # the way on begins with the stop: the script leaves the backend running
    run = deployment[1] / 'run.sh'
    assert (f"  cd {deployment[0]} && docker compose -f compose.yml stop {services.removesuffix(' frontend')} &&\n"
            f'    sh {run} start rollback && sh {run} follow rollback\n') in result.stdout
    assert sum(a[0] == 'compose' and 'up' in a for a in calls) == 1
    assert not any(a[0] == 'tag' and a[-1].endswith(':latest') for a in calls)
    assert_protected(deployment)


def printed_commands(output):
    lines = output.split('it can be repeated from the start):\n', 1)[1].splitlines()[:4]
    assert all(line.startswith('    ') for line in lines), lines
    return '\n'.join(line.strip() for line in lines) + '\n'


@pytest.mark.parametrize('mode', ['migrates', 'late-commit'])
@pytest.mark.parametrize('services', ['backend frontend', 'backend scheduler frontend'])
@pytest.mark.parametrize('shell', ['sh', 'dash', 'bash', 'busybox sh'])
def test_printed_commands_take_the_panel_back_after_migrations(deployment, tmp_path, shell, services, mode):
    # the backend that falls over after its migrations is restarted by docker and migrates again: it has to stop first
    if shutil.which(shell.split()[0]) is None: pytest.skip(f'no {shell}')
    panel, run, state, env, *_ = deployment
    set_services(run, services)
    result, status, _ = execute(deployment, mode)
    assert status == 'failed' and (state / 'schema').read_text() == '0142', result.stdout + result.stderr
    commands = printed_commands(result.stdout)
    assert ' stop ' + services.removesuffix(' frontend') + ' &&' in commands
    fake_systemd(tmp_path / 'bin')

    def paste(text):  # as into a terminal: the shell reads the commands from the stdin they share with it
        return subprocess.run([*shell.split(), '-s'], input=text, text=True, capture_output=True, timeout=TIMEOUT,
                              env={**env, 'DEPLOY_FIXTURE_MODE': mode})

    # cut short after each step, then the whole again; and once more on the panel that is back
    steps = commands.replace('\n', ' ').split(' && ')
    for text in (*(' && '.join(steps[:n]) + '\n' for n in range(1, len(steps))), commands, commands):
        done = paste(text + 'echo after\n')
        assert done.returncode == 0 and done.stdout.endswith('after\n'), done.stdout + done.stderr
    assert 'the panel is back on 1.8.80' in done.stdout
    assert (run / 'rollback.status').read_text().strip() == 'rolled-back'
    assert ((state / 'schema').read_text(), (state / 'health').read_text()) == ('0141', '1.8.80')
    assert_old_sources(deployment)


def test_success_and_repeat_keep_private_settings_and_report_stderr_progress(deployment):
    panel, run, _, _, _, _ = deployment
    result, status, calls = execute(deployment)
    assert result.returncode == 0 and status == 'ok', result.stdout+result.stderr
    assert 'Container fixture-frontend recreated' in result.stdout
    assert (panel / 'app.txt').read_text() == 'new application'
    assert not (panel / 'removed.txt').exists() and not (panel / 'orphan.txt').exists()
    assert_protected(deployment)
    # A repeat has the same source payload and must leave local configuration alone.
    second = panel / '.deploy' / 'fixture-repeat'
    shutil.copytree(run, second)
    (second / 'params').write_text((second / 'params').read_text().replace("PREV_VERSION='1.8.80'", "PREV_VERSION='1.8.81'"))
    repeat = subprocess.run(['sh', str(second / 'run.sh'), 'run'],
                            env=deployment[3], text=True, capture_output=True, timeout=TIMEOUT)
    assert repeat.returncode == 0, repeat.stdout+repeat.stderr
    assert (second / 'run.status').read_text().strip() == 'ok'
    assert_protected(deployment)


@pytest.mark.parametrize('mode', ['', 'db-changed'])
def test_changed_db_definition_stops_services_before_db_is_recreated(deployment, mode):
    """compose recreates db whose definition changed together with the release: the old backend
    and scheduler stop first, so Postgres does not restart under an alert being sent."""
    result, status, calls = execute(deployment, mode)
    assert result.returncode == 0 and status == 'ok', result.stdout+result.stderr
    stops = [i for i, a in enumerate(calls) if a[0] == 'compose' and 'stop' in a]
    ups = [i for i, a in enumerate(calls) if a[0] == 'compose' and 'up' in a]
    if mode:
        assert len(stops) == 1 and stops[0] < ups[0]
        assert calls[stops[0]][-2:] == ['backend', 'frontend']
        assert 'the db definition changed' in result.stdout
    else:
        assert not stops


@pytest.mark.parametrize('mode', ['db-changed', 'db-pulled', 'db-pull-fail'])
def test_db_image_is_here_before_the_services_stop(deployment, mode):
    """A new db image is pulled before the services stop; a failed pull leaves them running."""
    result, status, calls = execute(deployment, mode)
    stops = [i for i, a in enumerate(calls) if a[0] == 'compose' and 'stop' in a]
    pulls = [i for i, a in enumerate(calls) if a[0] == 'compose' and 'pull' in a]
    if mode == 'db-changed':
        assert status == 'ok' and not pulls and len(stops) == 1
    elif mode == 'db-pulled':
        assert status == 'ok', result.stdout+result.stderr
        assert len(pulls) == 1 and len(stops) == 1 and pulls[0] < stops[0]
    else:
        assert status == 'rolled-back', result.stdout+result.stderr
        assert pulls and not stops
        assert 'the services were not stopped' in result.stdout


def test_database_password_is_not_in_docker_arguments(deployment):
    _, _, state, _, _, _ = deployment
    result, status, calls = execute(deployment)
    assert result.returncode == 0 and status == 'ok', result.stdout+result.stderr
    # docker exec -e PGPASSWORD=<value> was visible to every user of the host in ps
    assert not any('fixture-only-placeholder' in arg for call in calls for arg in call)
    seen = (state / 'pgpassword').read_text().split()
    assert seen and set(seen) == {'fixture-only-placeholder'}


def enable_guard_fixture(deployment):
    panel, run, state, env, _, protected = deployment
    protected['.env'] += 'KERVAX_AGENT_SOURCE_GUARD=1\n'
    (panel / '.env').write_text(protected['.env'])
    payload = state / 'guard-payload'
    payload.mkdir()
    helper = Path(__file__).resolve().parents[2] / 'ops/agent-source-live-check.py'
    (payload / 'agent-source-live-check.py').write_text(helper.read_text().replace('def verify(path, since, timeout=60):', 'def verify(path, since, timeout=0):').replace('if os.geteuid() != 0:', 'if False:  # fixture owns its private baseline directory'))
    shutil.copyfile(helper.with_name('agent-source-guard-enabled.py'), payload / 'agent-source-guard-enabled.py')
    (payload / 'agent-proxy-peers-setup.sh').write_text('#!/bin/sh\necho \'["peer-refresh"]\' >> "$DEPLOY_FIXTURE_STATE/calls"\n')
    with tarfile.open(run / 'src.tar', 'a') as archive:
        for source in payload.iterdir(): archive.add(source, arcname='ops/' + source.name)
    with (run / 'manifest.txt').open('a') as manifest:
        for source in payload.iterdir(): manifest.write('ops/' + source.name + '\n')
    seal(run)
    systemctl = Path(env['PATH'].split(os.pathsep)[0]) / 'systemctl'
    systemctl.write_text('#!/bin/sh\necho \'["host-peer-refresh"]\' >> "$DEPLOY_FIXTURE_STATE/calls"\n')
    systemctl.chmod(0o755)


@pytest.mark.parametrize('mode,expected,up_count', [('agent-baseline-empty', 'snapshot-failed', 0), ('agent-stalled', 'rolled-back', 2), ('agent-runtime-off', 'rolled-back', 2), ('', 'ok', 1)])
def test_guard_requires_prefresh_agents_to_report_after_new_backend_start(deployment, mode, expected, up_count):
    enable_guard_fixture(deployment)
    result, status, calls = execute(deployment, mode)
    assert status == expected, result.stdout + result.stderr
    assert (result.returncode == 0) == (expected == 'ok')
    assert sum(a[0] == 'compose' and 'up' in a for a in calls) == up_count
    if expected != 'ok':
        assert_old_sources(deployment)
    if mode == 'agent-baseline-empty':
        assert sum(a[0] == 'exec' and 'SELECT id,last_seen FROM servers' in a[-1] for a in calls) == 1
    if mode == 'agent-stalled':
        assert 'reports not advanced for IDs: 101' in result.stdout
        assert sum(a[0] == 'exec' and 'SELECT id,last_seen FROM servers' in a[-1] for a in calls) == 2
    if expected == 'ok':
        assert '1 agents reported after backend start' in result.stdout


def test_manual_guarded_rollback_refreshes_restored_container_peers(deployment):
    enable_guard_fixture(deployment)
    result, status, _ = execute(deployment)
    assert result.returncode == 0 and status == 'ok', result.stdout + result.stderr
    result, status, calls = execute(deployment, kind='rollback')
    assert result.returncode == 0 and status == 'rolled-back', result.stdout + result.stderr
    assert sum(call[0] == 'host-peer-refresh' for call in calls) == 2
    assert_old_sources(deployment)


@pytest.mark.parametrize('damage', ['changed', 'unsealed'])
def test_delivery_that_differs_from_what_was_sent_changes_nothing(deployment, damage):
    panel, run, _, _, _, _ = deployment
    if damage == 'changed':
        # a whole, readable archive - just not the one deploy.sh packed
        other = run.parent / 'other.txt'
        other.write_text('new application')
        with tarfile.open(run / 'src.tar', 'w') as archive:
            archive.add(other, arcname='app.txt')
    else:
        (run / 'params').write_text((run / 'params').read_text().replace('SRC_SHA256=', 'NO_SHA256='))
    result, status, calls = execute(deployment)
    assert result.returncode != 0 and status == 'failed', result.stdout + result.stderr
    assert 'differ from what was sent' in result.stdout
    assert calls == []
    assert not (run / 'prev-src.tar').exists()
    assert_old_sources(deployment)


@pytest.mark.parametrize('step,sleeps', [(0, [['sleep', '30']]), (12, [['sleep', '18']]), (45, [])])
def test_scheduler_gets_30_seconds_since_up_including_earlier_checks(deployment, step, sleeps):
    _, run, _, _, _, _ = deployment
    (run / 'params').write_text((run / 'params').read_text().replace(
        "SERVICES='backend frontend'", "SERVICES='backend scheduler frontend'"))
    result, status, calls = execute(deployment, DEPLOY_FIXTURE_CLOCK_STEP=str(step))
    assert result.returncode == 0 and status == 'ok', result.stdout + result.stderr
    assert 'scheduler: 1.8.81' in result.stdout
    calls = [c for c in calls if c != ['sleep', '1']]  # the watch over a running `up`
    assert [c for c in calls if c[0] == 'sleep'] == sleeps
    # the version is read after the pause, and the pause starts after the containers are up
    read = next(i for i, c in enumerate(calls) if c[:3] == ['exec', 'kervax-scheduler-1', 'sed'])
    up = max(i for i, c in enumerate(calls) if c[0] == 'compose' and 'up' in c)
    assert all(up < i < read for i, c in enumerate(calls) if c[0] == 'sleep')


@pytest.mark.parametrize('mode', ['old-scheduler', 'foreign-scheduler'])
def test_scheduler_left_from_scale_mode_does_not_stay_on_the_old_code(deployment, mode):
    # Было: scale-режим сняли, контейнер scheduler остался вне compose-файлов: up его не пересоздает,
    # а он на старом коде держит блокировку, и новый выпуск не отправляет алерты
    result, status, calls = execute(deployment, mode)
    assert result.returncode == 0 and status == 'ok', result.stdout + result.stderr
    gone = [c for c in calls if c[-1] == 'kervax-scheduler-1' and c[0] in ('stop', 'rm')]
    assert gone == ([['stop', '-t', '60', 'kervax-scheduler-1'], ['rm', '-f', 'kervax-scheduler-1']]
                    if mode == 'old-scheduler' else [])
    if gone:
        up = max(i for i, c in enumerate(calls) if c[0] == 'compose' and 'up' in c)
        assert calls.index(gone[0]) > up
    assert not any('--remove-orphans' in c for c in calls)


@pytest.mark.parametrize('mode', ['caddy-refuses', 'caddy-refuses-json', 'caddy-refuses-own-build', 'caddy-takes', 'caddy-cannot'])
def test_labels_caddy_would_refuse_stop_the_deploy_before_any_change(deployment, mode):
    # .env правят руками: из-за 192.0.2.0/99 в белом списке caddy отвергает весь конфиг, вместе с соседними сайтами
    panel, run, state, env, old, protected = deployment
    result, status, calls = execute(deployment, mode)
    if not mode.startswith('caddy-refuses'):
        assert result.returncode == 0 and status == 'ok', result.stdout + result.stderr
        assert (state / 'asked').exists() == (mode == 'caddy-takes')
        return
    assert result.returncode != 0 and status == 'failed'
    assert "'192.0.2.0/99': out of range" in result.stdout and 'KERVAX_ALLOW_IPS' in result.stdout
    assert not any(c[0] == 'tag' or 'build' in c or 'up' in c for c in calls)
    for name, value in {**old, **protected}.items():
        assert (panel / name).read_text() == value


# --- deploy.sh --rollback: which run it goes back from, and what :prev points to ---

SSH = """#!/bin/sh
# options, the host and the command: the panel is this very machine
while [ $# -gt 1 ]; do shift; done
exec sh -c "$1"
"""


def next_run(deployment, name, prev='1.8.80'):
    """One more delivery of the same release into its own run directory; the symlink `current` follows the runs."""
    panel, run, *rest = deployment
    new = panel / '.deploy' / name
    new.mkdir()
    for part in ('run.sh', 'params', 'src.tar', 'manifest.txt', 'stale.txt'): shutil.copyfile(run / part, new / part)
    (new / 'params').write_text((run / 'params').read_text().replace("PREV_VERSION='1.8.80'", f"PREV_VERSION='{prev}'"))
    return (panel, new, *rest)


def prev_tags(state):
    tags = json.loads((state / 'tags').read_text()) if (state / 'tags').exists() else {}
    return {name: image for name, image in tags.items() if name.endswith(':prev')}


def fake_systemd(bin_dir):
    # the unit of systemd in the foreground: the test looks at the result, not at the process
    (bin_dir / 'systemd-run').write_text(
        '#!/bin/sh\nfor a; do case "$a" in --property=StandardOutput=append:*) log=${a#*append:} ;; esac; done\n'
        'while case "$1" in -*) true ;; *) false ;; esac; do shift; done\n"$@" >> "$log" 2>&1 < /dev/null\nexit 0\n')
    (bin_dir / 'systemd-run').chmod(0o755)


def roll_back(deployment, tmp_path, mode='', flag='--rollback'):
    panel, _, _, env, *_ = deployment
    bin_dir = tmp_path / 'bin'
    fake_systemd(bin_dir)
    for name, body in {'ssh': SSH, 'sudo': '#!/bin/sh\nexec "$@"\n'}.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    return subprocess.run(['sh', str(DEPLOY), 'panel-a', flag, '--dir', str(panel)],
                          env={**env, 'DEPLOY_FIXTURE_MODE': mode}, text=True, capture_output=True, timeout=TIMEOUT)


def refuse(deployment):
    panel, *_ = deployment
    text = (panel / '.env').read_text()
    (panel / '.env').write_text(text.replace('KERVAX_JWT_SECRET', 'NOT_THE_SECRET'))
    result, status, _ = execute(deployment)
    (panel / '.env').write_text(text)
    return result, status


@pytest.mark.parametrize('failure,expected', [('refused', 'failed'), ('snapshot-tar-fail', 'snapshot-failed'),
                                              ('unpack-fail', 'failed'), ('build-fail', 'build-failed')])
def test_rollback_goes_back_from_the_last_run_that_changed_the_panel(deployment, tmp_path, failure, expected):
    panel, _, state, *_ = deployment
    good = next_run(deployment, '20260101-000000-good')
    result, status, _ = execute(good)
    assert status == 'ok', result.stdout + result.stderr
    # the release before the good one is what :prev holds on to
    (state / 'tags').write_text(json.dumps({'fixture-backend:prev': 'sha256:older-image', 'fixture-frontend:prev': 'sha256:older-image'}))
    (state / 'up-count').unlink()
    bad = next_run(deployment, '20260102-000000-bad', prev='1.8.81')
    result, status = refuse(bad) if failure == 'refused' else execute(bad, failure)[:2]
    assert status == expected, result.stdout + result.stderr
    assert os.readlink(panel / '.deploy/current') == str(bad[1])     # --attach shows the last run, whatever it did
    # the containers are those of the good run, and so is the way back from it
    assert prev_tags(state) == {'fixture-backend:prev': 'sha256:older-image', 'fixture-frontend:prev': 'sha256:older-image'}

    result = roll_back(deployment, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert '20260101-000000-good' in result.stdout and 'the panel is back on 1.8.80' in result.stdout
    assert (good[1] / 'rollback.status').read_text().strip() == 'rolled-back'
    assert not (bad[1] / 'rollback.status').exists()
    assert_old_sources(deployment)


@pytest.mark.parametrize('refused_after', [False, True])
def test_rollback_after_a_deploy_that_went_back_by_itself_needs_the_flag(deployment, tmp_path, refused_after):
    # 80 -> 81 worked, 81 -> 82 failed and is back on 81: "put back what was there before the last deploy" is done already
    panel, _, state, *_ = deployment
    good = next_run(deployment, '20260101-000000-good')
    assert execute(good)[1] == 'ok'
    (state / 'tags').write_text(json.dumps({'fixture-backend:prev': 'sha256:older-image', 'fixture-frontend:prev': 'sha256:older-image'}))
    (state / 'up-count').unlink()
    bad = next_run(deployment, '20260102-000000-bad', prev='1.8.81')
    result, status, _ = execute(bad, 'first-up-fail')
    assert status == 'rolled-back', result.stdout + result.stderr
    assert prev_tags(state) == {'fixture-backend:prev': 'sha256:older-image', 'fixture-frontend:prev': 'sha256:older-image'}
    if refused_after:
        assert refuse(next_run(deployment, '20260103-000000-refused', prev='1.8.81'))[1] == 'failed'

    before = tree(panel)
    result = roll_back(deployment, tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert '20260102-000000-bad' in result.stderr and 'the panel is on 1.8.81' in result.stderr
    assert 'One version lower is 1.8.80' in result.stderr and '--rollback-further' in result.stderr
    assert tree(panel) == before

    result = roll_back(deployment, tmp_path, flag='--rollback-further')
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'back from the run 20260101-000000-good' in result.stdout and 'the panel is back on 1.8.80' in result.stdout
    assert_old_sources(deployment)
    # nothing is lower than that, and the run gone back from by hand is not taken a second time
    result = roll_back(deployment, tmp_path, flag='--rollback-further')
    assert result.returncode == 1 and 'has a snapshot to go back to' in result.stderr, result.stdout + result.stderr
    result = roll_back(deployment, tmp_path)
    assert result.returncode == 1 and 'No earlier run has a snapshot to go lower' in result.stderr, result.stdout + result.stderr
    assert 'the panel is on 1.8.80' in result.stderr     # what runs since the rollback by hand, not what the failed run left


@pytest.mark.parametrize('flag', ['--rollback', '--rollback-further'])
@pytest.mark.parametrize('gone', ['sha256:old-frontend', 'sha256:old-backend sha256:old-frontend'])
def test_rollback_to_a_version_whose_image_is_gone_changes_nothing(deployment, tmp_path, flag, gone):
    # the next successful deploy removes the images of two versions back; docker tag found that out halfway
    panel, _, state, *_ = deployment
    good = next_run(deployment, '20260101-000000-good')
    assert execute(good)[1] == 'ok'
    (state / 'gone').write_text(gone)
    before, tags, ups = tree(panel), (state / 'tags').read_text(), (state / 'up-count').read_text()
    result = roll_back(deployment, tmp_path, flag=flag)
    assert result.returncode == 1, result.stdout + result.stderr
    names = ' '.join(image.removeprefix('sha256:old-') for image in gone.split())
    assert f'the images of 1.8.80 ({names}) are no longer on the panel' in result.stderr
    assert 'ops/deploy.sh panel-a v1.8.80' in result.stderr and 'the panel is on 1.8.81' in result.stderr
    assert (tree(panel), (state / 'tags').read_text(), (state / 'up-count').read_text()) == (before, tags, ups)
    # the runner itself, started by hand, refuses before the first tag too
    result, status, _ = execute(good, kind='rollback')
    assert status == 'failed' and 'is no longer on this host' in result.stdout, result.stdout + result.stderr
    assert (state / 'tags').read_text() == tags and (state / 'up-count').read_text() == ups
    assert (panel / 'app.txt').read_text() == 'new application'


def test_rollback_after_a_deploy_that_went_back_does_not_offer_a_version_whose_image_is_gone(deployment, tmp_path):
    panel, _, state, *_ = deployment
    assert execute(next_run(deployment, '20260101-000000-good'))[1] == 'ok'
    (state / 'up-count').unlink()
    assert execute(next_run(deployment, '20260102-000000-bad', prev='1.8.81'), 'first-up-fail')[1] == 'rolled-back'
    (state / 'gone').write_text('sha256:old-backend')
    result = roll_back(deployment, tmp_path)
    assert result.returncode == 1 and 'the images of 1.8.80 (backend) are no longer on the panel' in result.stderr, result.stderr
    assert '--rollback-further' not in result.stderr and 'v1.8.80' in result.stderr


def tree(panel):
    return {p.relative_to(panel).as_posix(): p.read_bytes() for p in panel.rglob('*') if p.is_file() and not p.is_symlink()}


def test_rollback_takes_a_run_whose_own_rollback_did_not_work(deployment, tmp_path):
    # the panel is on neither release: the snapshot of this very run is the way back, not that of the run before it
    execute(next_run(deployment, '20260101-000000-good'))
    broken = next_run(deployment, '20260102-000000-broken', prev='1.8.81')
    result, status, _ = execute(broken, 'up-fail')
    assert status == 'failed', result.stdout + result.stderr
    result = roll_back(deployment, tmp_path)
    assert 'back from the run 20260102-000000-broken' in result.stdout, result.stdout + result.stderr


def test_rollback_without_a_snapshot_says_so_and_touches_nothing(deployment, tmp_path):
    result, status = refuse(next_run(deployment, '20260101-000000-first'))
    assert status == 'failed'
    result = roll_back(deployment, tmp_path)
    assert result.returncode == 1 and 'has a snapshot to go back to' in result.stderr, result.stdout + result.stderr
    assert_old_sources(deployment)
