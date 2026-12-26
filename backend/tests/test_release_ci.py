"""A release may reuse only complete, recent CI evidence for its exact commit."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib.util
from itertools import product
from pathlib import Path
import re

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('release_ci', ROOT / 'ops/release-ci.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
SHA = 'a' * 40
REPO = 'example/project'
NOW = datetime(2026, 1, 10, 12, tzinfo=timezone.utc)


class API:
    def __init__(self):
        self.workflow = {'id': 10, 'path': gate.WORKFLOW, 'state': 'active'}
        self.run = {'id': 100, 'run_attempt': 1, 'head_sha': SHA, 'workflow_id': 10,
                    'path': gate.WORKFLOW, 'event': 'push', 'head_branch': 'main',
                    'status': 'completed', 'conclusion': 'success',
                    'repository': {'full_name': REPO}, 'head_repository': {'full_name': REPO}}
        self.runs = [self.run]
        self.jobs = [dict(id=i, run_id=100, head_sha=SHA, run_attempt=1, name=name,
                          status='completed', conclusion='success', completed_at=NOW.isoformat(),
                          steps=[dict(name=s, status='completed', conclusion='success') for s in steps])
                     for i, (name, steps) in enumerate(gate.REQUIRED.items(), 1)]
        self.changed = False

    def get(self, path):
        if path.endswith('/workflows/ci.yml'):
            return self.workflow
        assert path.endswith('/runs/100')
        return {**self.run, 'run_attempt': 2} if self.changed else self.run

    def pages(self, path, key, **params):
        if key == 'workflow_runs':
            assert params == {'branch': 'main', 'event': 'push', 'head_sha': SHA}
            assert path.endswith('/workflows/ci.yml/runs')
            return self.runs
        assert path.endswith('/runs/100/jobs') and params == {'filter': 'all'}
        return self.jobs


def test_exact_commit_reuses_all_successful_main_jobs():
    receipt = gate.verify(API(), REPO, SHA, NOW)
    assert receipt['sha'] == SHA and receipt['run_id'] == 100 and receipt['jobs'] == len(gate.REQUIRED) == 14


@pytest.mark.parametrize('backend', ['backend (3.12, checks)', 'backend (3.15, checks)'])
@pytest.mark.parametrize('state', ['missing', 'skipped'])
def test_host_source_security_checks_cannot_be_omitted(backend, state):
    api = API()
    job = next(job for job in api.jobs if job['name'] == backend)
    name = 'Agent source host security regression'
    step = next(step for step in job['steps'] if step['name'] == name)
    if state == 'missing':
        job['steps'].remove(step)
    else:
        step['conclusion'] = 'skipped'
    with pytest.raises(gate.Rejected):
        gate.verify(api, REPO, SHA, NOW)


@pytest.mark.parametrize('field,value', [
    ('head_sha', 'b' * 40), ('head_branch', 'topic'), ('event', 'pull_request'),
    ('workflow_id', 20), ('path', '.github/workflows/unrelated.yml'),
    ('status', 'in_progress'), ('conclusion', 'failure'), ('conclusion', 'cancelled'),
    ('repository', {'full_name': 'other/project'}), ('head_repository', {'full_name': 'fork/project'}),
    ('run_attempt', True),
])
def test_untrusted_or_unsuccessful_run_blocks_release(field, value):
    api = API()
    api.run[field] = value
    with pytest.raises(gate.Rejected):
        gate.verify(api, REPO, SHA, NOW)


@pytest.mark.parametrize('field,value', [('state', 'disabled_manually'), ('path', 'other.yml'), ('id', None)])
def test_wrong_or_disabled_workflow_cannot_supply_evidence(field, value):
    api = API()
    api.workflow[field] = value
    with pytest.raises(gate.Rejected):
        gate.verify(api, REPO, SHA, NOW)


def test_newer_failed_run_cannot_fall_back_to_older_success():
    api = API()
    api.runs += [{**api.run, 'id': 101, 'conclusion': 'failure'}]
    with pytest.raises(gate.Rejected):
        gate.verify(api, REPO, SHA, NOW)


@pytest.mark.parametrize('change', ['missing', 'skipped', 'failed', 'wrong_sha', 'stale', 'future',
                                    'bad_time', 'skipped_step', 'missing_step', 'duplicate', 'new_job'])
def test_incomplete_stale_or_ambiguous_job_evidence_blocks_release(change):
    api = API()
    job = api.jobs[0]
    if change == 'missing':
        api.jobs.pop()
    elif change in {'skipped', 'failed'}:
        job['conclusion'] = change
    elif change == 'wrong_sha':
        job['head_sha'] = 'b' * 40
    elif change in {'stale', 'future'}:
        job['completed_at'] = (NOW + timedelta(hours=-25 if change == 'stale' else 1)).isoformat()
    elif change == 'bad_time':
        job['completed_at'] = 'not-a-date'
    elif change == 'skipped_step':
        job['steps'][0]['conclusion'] = 'skipped'
    elif change == 'missing_step':
        job['steps'] = []
    elif change == 'duplicate':
        api.jobs.append({**deepcopy(job), 'id': 99})
    elif change == 'new_job':
        api.jobs.append({**deepcopy(job), 'id': 99, 'name': 'unregistered'})
    with pytest.raises(gate.Rejected):
        gate.verify(api, REPO, SHA, NOW)


def test_only_failed_job_can_be_rerun_without_repeating_good_jobs():
    api = API()
    api.run['run_attempt'] = 2
    old = api.jobs[0]
    new = {**deepcopy(old), 'id': 99, 'run_attempt': 2}
    old['conclusion'] = 'failure'
    api.jobs.append(new)
    assert gate.verify(api, REPO, SHA, NOW)['attempt'] == 2
    new['conclusion'] = 'failure'
    old['conclusion'] = 'success'
    with pytest.raises(gate.Rejected):
        gate.verify(api, REPO, SHA, NOW)


def test_rerun_started_during_verification_blocks_release():
    api = API()
    api.changed = True
    with pytest.raises(gate.Rejected):
        gate.verify(api, REPO, SHA, NOW)


def test_paginated_jobs_are_not_silently_truncated():
    class Pages(gate.GitHub):
        def get(self, path, **params):
            return {'total_count': 101, 'jobs': list(range(100)) if params['page'] == 1 else [100]}
    assert len(Pages().pages('fixture', 'jobs')) == 101
    class Missing(Pages):
        def get(self, path, **params):
            return {'total_count': 101, 'jobs': []}
    with pytest.raises(gate.Rejected):
        Missing().pages('fixture', 'jobs')


def test_workflow_keeps_full_ci_and_release_image_scans_without_a_second_suite():
    ci = (ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8')
    release = (ROOT / '.github/workflows/release.yml').read_text(encoding='utf-8')
    assert 'uses: ./.github/workflows/ci.yml' not in release
    assert 'run: python3 ops/release-ci.py' in release and 'actions: read' in release
    assert 'needs: checks' in release
    assert 'name: Scan release backend' in release and 'name: Scan release frontend' in release
    assert release.count('scanners: vuln,secret') == 2
    for steps in gate.REQUIRED.values():
        for step in steps:
            assert 'name: ' + step in ci
    assert 'cancel-in-progress: true' in ci


def test_every_job_of_the_workflow_is_registered_under_the_name_github_gives_it():
    """Имя job в матрице GitHub собирает сам. Шаги, которые в этом job пропускает условие, требовать нельзя."""
    jobs = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8'))['jobs']
    names = {}
    for key, job in jobs.items():
        matrix = job.get('strategy', {}).get('matrix', {})
        rows = matrix.get('include') or [dict(zip(matrix, row)) for row in product(*matrix.values())]
        for row in rows:
            names[f"{key} ({', '.join(row.values())})" if row else key] = [
                step['name'] for step in job['steps'] if 'name' in step and (
                    'if' not in step or 'matrix.part' not in step['if']
                    or (row['part'] == 'checks') == (step['if'] == "matrix.part == 'checks'"))]
    assert set(names) == set(gate.REQUIRED)
    # подготовка (установка, сборка фронта для тестов) видна по следующим шагам; остальные шаги - проверки
    setup = {'Install', 'Install frontend', 'Install test tools'}
    for name, steps in names.items():
        checks = {'Image smoke'} if name.startswith('image-scan (frontend') else set()
        assert set(steps) - setup - checks == gate.REQUIRED[name] - setup, name


def test_release_scanner_never_runs_with_the_publishing_token():
    jobs = yaml.safe_load((ROOT / '.github/workflows/release.yml').read_text(encoding='utf-8'))['jobs']
    build, scan, publish = jobs['build'], jobs['scan'], jobs['publish']
    # право публиковать образы есть только у publish
    assert [n for n, j in jobs.items() if j['permissions'].get('packages') == 'write'] == ['publish']
    assert build['permissions'] == {'contents': 'read'} and scan['permissions'] == {'contents': 'read'}
    assert publish['needs'] == ['build', 'scan'] and scan['needs'] == 'build'
    # сканер - только в своей джобе: не рядом с packages: write и не в джобе, чьи outputs читает publish
    def scanners(j):
        return [s for s in j['steps'] if 'trivy' in s.get('uses', '') or 'trivy' in s.get('run', '')]
    assert [n for n, j in jobs.items() if scanners(j)] == ['scan']
    assert len(scanners(scan)) == 2 and 'outputs' not in scan
    text = yaml.safe_dump(publish)
    assert 'needs.scan' not in text and 'needs.build.outputs' in text
    # в publish нет стороннего кода, кроме входа в реестр, и ничего не собирается
    uses = sorted(s['uses'].split('@')[0] for s in publish['steps'] if 'uses' in s)
    assert uses == ['actions/checkout', 'actions/download-artifact', 'docker/login-action']
    assert all(re.search(r'@[0-9a-f]{40}$', s['uses']) for j in jobs.values()
               for s in j['steps'] if 'uses' in s)
    uses = sorted(s['uses'].split('@')[0] for s in build['steps'] if 'uses' in s)
    assert uses == ['actions/checkout', 'actions/upload-artifact', 'docker/build-push-action',
                    'docker/build-push-action']
    names = [s.get('name') or s['uses'] for s in build['steps']]
    assert names.index('Save built images') < names.index('Upload built images')
    upload = next(s for s in build['steps'] if 'upload-artifact' in s.get('uses', ''))
    assert upload['with']['compression-level'] == 0
    for key in ('backend-id', 'frontend-id', 'backend-sha256', 'frontend-sha256', 'artifact-id'):
        assert key in build['outputs']
    # scan и publish берут архивы по ID артефакта из build и сверяют sha256 и ID до дела
    for job, first in ((scan, 'Scan release backend'), (publish, 'Log in to GHCR')):
        download = next(s for s in job['steps'] if 'download-artifact' in s.get('uses', ''))
        assert download['with']['artifact-ids'] == '${{ needs.build.outputs.artifact-id }}'
        assert 'name' not in download['with']
        load = next(s for s in job['steps'] if s.get('name') == 'Load and verify built images')
        assert 'sha256sum -c -' in load['run'] and '"$got" != "$want_id"' in load['run']
        steps = [s.get('name') for s in job['steps']]
        assert steps.index('Download built images') < steps.index('Load and verify built images') < steps.index(first)
    steps = [s.get('name') for s in publish['steps']]
    assert steps.index('Log in to GHCR') < steps.index('Publish verified images')
    assert 'docker build' not in str(publish) and 'build-push-action' not in str(publish)


def test_backend_image_smoke_is_required_and_runs_on_the_ci_postgres():
    ci = (ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8')
    smoke = (ROOT / 'ops/image-smoke.sh').read_text(encoding='utf-8')
    assert 'Image smoke' in gate.REQUIRED['image-scan (backend, backend/Dockerfile, .)']
    assert 'Image smoke' not in gate.REQUIRED['image-scan (frontend, frontend/Dockerfile, ./frontend)']
    assert "if: matrix.image == 'backend'" in ci and 'run: bash ops/image-smoke.sh ' in ci
    pg = re.search(r'image: (postgres:\S+@sha256:[0-9a-f]{64})', ci).group(1)
    assert f'\nPG_IMAGE={pg}\n' in smoke
