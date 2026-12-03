"""Weekly cleanup of inactive, manually triggered temporary tests."""
import argparse
import base64
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
import urllib.request

import yaml

ROOT = 'chaonpu/Runner'
PREFIX = '.github/workflows/'
ENTRY = ROOT + '/' + PREFIX + 'private-history-cleanup.yml@refs/heads/main'
AGE = timedelta(days=30)
RUN_LIMIT = 500  # Per repository and execution. A subsequent scan handles the remainder.
OWNERS = {'chaonpu': 'CHAONPU_TOKEN', 'anwpustudent-lab': 'TEST_TOKEN', 'ZIWUXILV': 'DATABASE_TOKEN'}
SOURCE_TOKENS = {'chaonpu': 'CHAONPU_SOURCE_TOKEN', 'anwpustudent-lab': 'TEST_SOURCE_TOKEN',
                 'ZIWUXILV': 'DATABASE_SOURCE_TOKEN'}
KNOWN = {ROOT, 'chaonpu/Stock', 'chaonpu/ziwuxilv-android', 'chaonpu/ziwuxilv',
         'anwpustudent-lab/Test', 'ZIWUXILV/database'}
# Dispatches made by Python, producer/consumer checks, and recovery evidence can
# be invisible to Actions' reusable-workflow graph. Keep historical paths too.
PINNED = {
    ROOT: {'android-production.yml', 'android-publish.yml', 'calendar-health.yml',
           'private-history-cleanup.yml', 'production-dispatch.yml',
           'reconcile-verified-holds.yml', 'stock-us.yml'},
    'chaonpu/Stock': {'run-a-share.yml', 'run-us.yml', 'production-readiness-a.yml',
                      'production-readiness-us.yml', 'production-readiness-cloud-a.yml',
                      'production-readiness-cloud-us.yml', 'production-publish-recovery-a.yml',
                      'production-publish-recovery-us.yml', 'runner-admission-regression.yml',
                      'verify-database-push.yml'},
    'anwpustudent-lab/Test': {'android-cloud-verified.yml', 'test-self-hosted.yml',
                             'complete-source-compile.yml', 'market-live-changes.yml',
                             'private-git-api-transport-check.yml', 'private-large-blob-transfer-check.yml',
                             'private-release-readback.yml'},
    'chaonpu/ziwuxilv-android': {'cloud-signing-verified-handoff.yml',
                                 'windows-signing-verified-handoff.yml'},
    'chaonpu/ziwuxilv': {'publish-android-release.yml', 'android-publication-guard-tests.yml',
                        'calendar-sync.yml', 'calendar-watchdog.yml', 'community-media-upload.yml',
                        'community-media-tests.yml', 'profile-update.yml', 'profile-tests.yml',
                        'access-state.yml', 'discussion-retention.yml', 'image-lifecycle.yml'},
}
APP_REPOS = {'anwpustudent-lab/test', 'chaonpu/ziwuxilv-android', 'chaonpu/ziwuxilv'}
TEMPORARY = re.compile(r'(?<![a-z0-9])(?:temp(?:orary)?|one[-_ ]?(?:off|shot|time)|once)(?![a-z0-9])|临时|一次性', re.I)
TEST = re.compile(r'(?<![a-z0-9])(?:tests?|probe|diagnostic|smoke|verify|verification|check|regression)(?![a-z0-9])|测试|探针|验证|诊断', re.I)
APP_USE = re.compile(r'android|(?<![a-z])apk(?![a-z])|gradlew?|keystore|signing|release[-_ ](?:bundle|source)|'
                     r'app[-_ /]*(?:build|release|publish|client|构建|发布|使用)|chaonpu/ziwuxilv|anwpustudent-lab/test|'
                     r'app/(?:src|build)|community[-_ ]media|profile[-_ ](?:update|registry)|'
                     r'应用构建|应用发布|签名|行情图表|社区图片|用户资料', re.I)
FILE = re.compile(r'\.github/workflows/[^/\x00-\x1f\x7f]+?\.ya?ml')
REPO = re.compile(r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+')
SHA = re.compile(r'[0-9a-f]{40}')
UTC = timezone.utc
BUSY = datetime.max.replace(tzinfo=UTC)
OLDEST = datetime.min.replace(tzinfo=UTC)


class Stop(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise Stop(reason)


def validate_context(env):
    event = env.get('GITHUB_EVENT_NAME')
    require(env.get('GITHUB_REPOSITORY') == ROOT and env.get('GITHUB_REF') == 'refs/heads/main'
            and env.get('GITHUB_WORKFLOW_REF') == ENTRY, 'untrusted_workflow')
    require(event == 'schedule' or (event == 'workflow_dispatch' and env.get('GITHUB_ACTOR') == 'chaonpu'),
            'untrusted_event')


def stamp(value):
    require(isinstance(value, str), 'timestamp_missing')
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        require(result.tzinfo is not None, 'timestamp_missing_timezone')
        return result.astimezone(UTC)
    except ValueError:
        raise Stop('invalid_timestamp') from None


def workflow_path(value):
    # Runs can append @refs/heads/... to the path. Do not strip an @ inside a filename.
    match = re.fullmatch('(' + FILE.pattern + r')(?:@[^\x00-\x1f]+)?', value or '')
    return match[1] if match else None


def workflow_ref(repo, value):
    if not isinstance(value, str):
        return None
    if value.startswith('./'):
        path = workflow_path(value[2:])
        return (repo, path) if path else None
    repo_name, sep, tail = value.partition('/' + PREFIX)
    path = workflow_path(PREFIX + tail) if sep else None
    return (repo_name.lower(), path) if path and REPO.fullmatch(repo_name) else None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(token, endpoint, *, method='GET', body=None, missing=False):
    require(token, 'credential_missing')
    req = urllib.request.Request('https://api.github.com' + endpoint, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                 'Content-Type': 'application/json', 'X-GitHub-Api-Version': '2022-11-28',
                 'User-Agent': 'runner-weekly-workflow-cleanup', 'Cache-Control': 'no-cache'})
    for attempt in range(3):
        try:
            with urllib.request.build_opener(NoRedirect()).open(req, timeout=35) as response:
                if response.status == 204:
                    return None
                return json.load(response)
        except HTTPError as exc:
            if missing and exc.code == 404:
                return None
            if method != 'GET' or exc.code not in (429, 500, 502, 503, 504) or attempt == 2:
                # Reports live in a public repository. Expose the API family, never private paths.
                parts = endpoint.split('?')[0].strip('/').split('/')
                resource = '/'.join(parts[3:5] if parts[3:4] == ['actions'] else parts[3:4])
                resource = resource or ('repository' if parts[0] == 'repos' else 'repository list')
                raise Stop(f'{method} {resource} HTTP {exc.code}') from None
        except (URLError, TimeoutError, OSError):
            if method != 'GET' or attempt == 2:
                raise Stop('github_transport_error') from None
        time.sleep(2 ** (attempt + 1))


def pages(get, endpoint, key=None):
    page = 1
    while True:
        query = '&' if '?' in endpoint else '?'
        data = get(endpoint + query + urlencode({'per_page': 100, 'page': page}))
        items = data.get(key) if key and isinstance(data, dict) else data
        require(isinstance(items, list), 'incomplete_inventory')
        yield data, items
        if len(items) < 100:
            return
        page += 1


def discover(owner, token):
    endpoint = '/orgs/ZIWUXILV/repos?type=all' if owner == 'ZIWUXILV' else '/user/repos?affiliation=owner'
    result = set()
    for _, items in pages(lambda p: request(token, p), endpoint):
        for item in items:
            if item['owner']['login'].casefold() == owner.casefold():
                name = item['full_name']
                require(REPO.fullmatch(name) and name.split('/')[0].casefold() == owner.casefold(),
                        'repository_owner_mismatch')
                result.add(name)
    return result


class Repository:
    def __init__(self, name, token, source_token=None, runner_token=None):
        require(REPO.fullmatch(name) and name.split('/')[0] in OWNERS, 'repository_out_of_scope')
        self.name = name
        self.key = name.lower()
        self.actions_token = runner_token or token
        self.file_token = source_token or token
        self.source_token = runner_token or self.file_token
        self.base = '/repos/' + name

    def get(self, path, **kwargs):
        token = self.actions_token if path.startswith('/actions/') else self.source_token
        return request(token, self.base + path, **kwargs)

    def metadata(self):
        data = self.get('')
        require(data['full_name'].lower() == self.key, 'repository_identity_changed')
        return data

    def files(self, branch):
        # Walk shallow Git trees. A missing directory is conclusive only after its
        # parent tree was read successfully. A permissions-related 404 is an error.
        ref = quote(branch, safe='')
        for directory in ('.github', 'workflows', None):
            tree = self.get('/git/trees/' + ref)
            require(tree.get('truncated') is False and isinstance(tree.get('tree'), list),
                    'incomplete_workflow_tree')
            entries = tree['tree']
            if directory is None:
                result = {}
                for entry in entries:
                    path = PREFIX + entry['path']
                    if FILE.fullmatch(path):
                        require(entry['mode'] in ('100644', '100755') and SHA.fullmatch(entry['sha']),
                                'unsupported_workflow_file')
                        result[path] = entry['sha']
                return result
            child = next((x for x in entries if x['path'] == directory), None)
            if child is None:
                return {}
            require(child['type'] == 'tree' and SHA.fullmatch(child['sha']), 'invalid_workflow_directory')
            ref = child['sha']

    def definition(self, sha):
        blob = self.get('/git/blobs/' + sha)
        require(blob['sha'] == sha and blob['encoding'] == 'base64', 'workflow_blob_mismatch')
        return yaml.load(base64.b64decode(blob['content']), Loader=yaml.BaseLoader)

    def historical_definition(self, path, sha):
        if not sha or not SHA.fullmatch(sha):
            return None
        item = self.get('/contents/' + quote(path, safe='/') + '?ref=' + sha, missing=True)
        if item is None:
            return None
        require(item.get('path') == path and item.get('encoding') == 'base64', 'historical_definition_unverified')
        return yaml.load(base64.b64decode(item['content']), Loader=yaml.BaseLoader)

    def changed(self, branch, path):
        commits = self.get('/commits?' + urlencode({'sha': branch, 'path': path, 'per_page': 1}))
        require(isinstance(commits, list) and commits, 'file_history_unavailable')
        return stamp(commits[0]['commit']['committer']['date'])

    def delete_file(self, branch, path, sha):
        require(FILE.fullmatch(path) and SHA.fullmatch(sha), 'invalid_workflow_delete')
        require(path.removeprefix(PREFIX) not in PINNED.get(self.name, ()), 'protected_workflow')
        result = request(self.file_token, self.base + '/contents/' + quote(path, safe='/'),
                         method='DELETE', body={'branch': branch, 'sha': sha,
                         'message': 'Retire inactive Actions workflow ' + path.removeprefix(PREFIX)})
        require(isinstance(result, dict) and SHA.fullmatch(result['commit']['sha']), 'delete_unconfirmed')

    def delete_run(self, rid):
        require(type(rid) is int and rid > 0, 'invalid_run_id')
        request(self.actions_token, self.base + f'/actions/runs/{rid}', method='DELETE')


@dataclass
class Activity:
    runs: dict = field(default_factory=dict)
    aliases: dict = field(default_factory=lambda: defaultdict(set))
    calls: set = field(default_factory=set)
    used: dict = field(default_factory=dict)
    registered: dict = field(default_factory=dict)
    automatic: set = field(default_factory=set)
    revisions: dict = field(default_factory=lambda: defaultdict(set))
    count: int = 0


def run_time(run):
    latest = max(stamp(run['created_at']), stamp(run['updated_at']))
    if run.get('run_started_at'):
        latest = max(latest, stamp(run['run_started_at']))
    return latest if run['status'] == 'completed' else BUSY


def inventory(repo):
    activity = Activity()
    for _, items in pages(repo.get, '/actions/workflows', 'workflows'):
        for item in items:
            path = workflow_path(item['path'])
            if path:
                key = (repo.key, path)
                activity.aliases[item['id']].add(key)
                if item.get('created_at'):
                    activity.registered[key] = max(activity.registered.get(key, OLDEST),
                                                   stamp(item['created_at']))
    seen = set()
    expected = None
    for data, runs in pages(repo.get, '/actions/runs', 'workflow_runs'):
        if expected is None:
            expected = data['total_count']
        for run in runs:
            rid = run['id']
            require(type(rid) is int and rid > 0 and run['repository']['full_name'].lower() == repo.key,
                    'run_identity_mismatch')
            seen.add(rid)
            path = workflow_path(run['path'])
            if not path:
                continue  # GitHub-managed entries such as dynamic/pages have no repository YAML.
            key = (repo.key, path)
            if run.get('event') != 'workflow_dispatch':
                activity.automatic.add(key)
            activity.revisions[key].add(run.get('head_sha'))
            when = run_time(run)
            wid = run['workflow_id']
            require(type(wid) is int and wid > 0, 'invalid_workflow_id')
            activity.aliases[wid].add(key)
            activity.runs.setdefault(key, {})[rid] = wid
            activity.used[key] = max(activity.used.get(key, OLDEST), when)
            for ref in run.get('referenced_workflows') or ():
                called = workflow_ref(repo.key, ref['path'])
                if called:
                    activity.calls.add((key, called))
                    activity.used[called] = max(activity.used.get(called, OLDEST), when)
    require(len(seen) >= expected, 'incomplete_run_pages')
    activity.count = len(seen)
    return activity


@dataclass
class Project:
    repo: Repository
    branch: str
    files: dict
    definitions: dict
    activity: Activity
    private: bool
    old_definitions: dict = field(default_factory=dict)


def triggers(value):
    if isinstance(value, str):
        return {value: None}
    if isinstance(value, list):
        return dict.fromkeys(value)
    return value or {}


def temporary_test(repo_key, path, doc):
    if not isinstance(doc, dict) or set(triggers(doc.get('on'))) != {'workflow_dispatch'}:
        return False
    name = path.removeprefix(PREFIX) + ' ' + str(doc.get('name', ''))
    if APP_USE.search(name) or APP_USE.search(str(doc.get('jobs', {}))):
        return False
    env = doc.get('env') or {}
    marker = env.get('RUNNER_CLEANUP_CLASS') if isinstance(env, dict) else None
    if marker == 'temporary-test':
        return True  # Explicit opt-in for an independent, disposable manual test.
    return repo_key not in APP_REPOS and bool(TEMPORARY.search(name) and TEST.search(name))


def confirmed_temporary(project, path):
    key = (project.repo.key, path)
    if path in project.definitions and not temporary_test(key[0], path, project.definitions[path]):
        return False
    # A manually started run alone says nothing about the triggers or purpose
    # of a retired workflow. Check the actual YAML at every observed revision.
    for sha in project.activity.revisions.get(key, ()):
        cache_key = (path, sha)
        if cache_key not in project.old_definitions:
            project.old_definitions[cache_key] = project.repo.historical_definition(path, sha)
        if not temporary_test(key[0], path, project.old_definitions[cache_key]):
            return False
    return path in project.definitions or bool(project.activity.revisions.get(key))


def graph(projects):
    protected = {(repo.lower(), PREFIX + name) for repo, names in PINNED.items() for name in names}
    config = Path(__file__).resolve().parents[1] / 'config/repositories.json'
    for task in json.loads(config.read_text())['tasks'].values():
        for field, owner in (('cloudWorkflow', 'repo'), ('windowsWorkflow', 'repo'),
                             ('signingCloudWorkflow', 'signingRepo'), ('signingWindowsWorkflow', 'signingRepo')):
            if task.get(field):
                protected.add((task[owner].lower(), PREFIX + task[field]))
    used, related, calls, names, listeners = {}, defaultdict(set), set(), defaultdict(set), []
    for project in projects:
        act = project.activity
        protected.update(act.automatic)
        for key, when in act.used.items():
            used[key] = max(used.get(key, OLDEST), when)
        for aliases in act.aliases.values():
            for key in aliases:
                related[key].update(aliases)
                calls.update((key, alias) for alias in aliases if alias != key)
        calls.update(act.calls)
        for path, doc in project.definitions.items():
            key = (project.repo.key, path)
            if not temporary_test(key[0], path, doc):
                protected.add(key)
            names[(key[0], doc.get('name', path))].add(key)
            jobs = doc.get('jobs') or {}
            for job in jobs.values() if isinstance(jobs, dict) else ():
                called = workflow_ref(key[0], job.get('uses')) if isinstance(job, dict) else None
                if called:
                    calls.add((key, called))
            trigger = triggers(doc.get('on')).get('workflow_run')
            if isinstance(trigger, dict):
                target_names = trigger.get('workflows') or []
                for name in [target_names] if isinstance(target_names, str) else target_names:
                    listeners.append((key, name))
    for listener, name in listeners:
        for target in names[(listener[0], name)]:
            related[target].add(listener)
            related[listener].add(target)
    # Protection follows the whole related chain. Use travels caller -> callee only.
    for caller, called in calls:
        related[caller].add(called)
        related[called].add(caller)
    todo = list(protected)
    while todo:
        extra = related[todo.pop()] - protected
        protected.update(extra)
        todo.extend(extra)
    outgoing = defaultdict(set)
    for caller, called in calls:
        outgoing[caller].add(called)
    todo = list(used)
    while todo:
        key = todo.pop()
        for called in outgoing[key]:
            if used[key] > used.get(called, OLDEST):
                used[called] = used[key]
                todo.append(called)
    return protected, used


@dataclass
class Candidate:
    path: str
    sha: str | None
    runs: dict
    last: datetime


def plan(project, protected, used, cutoff, complete_inventory=True):
    result = []
    repo = project.repo
    paths = set(project.files) | {key[1] for key in project.activity.runs}
    for path in sorted(paths):
        key = (repo.key, path)
        last = used.get(key, OLDEST)
        if key in protected or last >= cutoff:
            continue
        if not complete_inventory and 'workflow_call' in triggers(project.definitions.get(path, {}).get('on')):
            continue  # An unreadable caller repository might be using this workflow.
        sha = project.files.get(path)
        if sha:
            last = max(last, project.activity.registered.get(key, OLDEST), repo.changed(project.branch, path))
        if OLDEST < last < cutoff and confirmed_temporary(project, path):
            result.append(Candidate(path, sha, project.activity.runs.get(key, {}), last))
    return result


def scan(repo):
    meta = repo.metadata()
    require(not meta['archived'] and not meta['disabled'], 'repository_read_only')
    branch = meta['default_branch']
    # The Git trees API returns 409 on an empty Git repository.
    files = {} if not repo.get('/branches?per_page=1') else repo.files(branch)
    definitions = {p: repo.definition(sha) for p, sha in files.items()}
    require(all(isinstance(doc, dict) for doc in definitions.values()), 'unreadable_workflow_definition')
    return Project(repo, branch, files, definitions, inventory(repo), meta['private'])


def recheck(project, projects, candidate, cutoff, *, file_removed=False):
    repo = project.repo
    require(repo.metadata()['default_branch'] == project.branch, 'default_branch_changed')
    # A new workflow could introduce a call to a candidate. Rebuild the plan
    # on the next run if the graph has changed since discovery.
    for other in projects:
        if not other.files and not other.repo.get('/branches?per_page=1'):
            continue
        require(other.repo.files(other.branch) == other.files, 'workflow_tree_changed')
    project.activity = inventory(repo)
    # Reusable workflows can run entirely inside a different repository's run.
    doc = project.definitions.get(candidate.path, {})
    key = (repo.key, candidate.path)
    if 'workflow_call' in triggers(doc.get('on')) or any(
            dest == key for p in projects for _, dest in p.activity.calls):
        for other in projects:
            if other is not project:
                other.activity = inventory(other.repo)
    protected, used = graph(projects)
    if key in protected or used.get(key, OLDEST) >= cutoff:
        return False
    expected_sha = None if file_removed else candidate.sha
    if project.files.get(candidate.path) != expected_sha:
        return False
    if expected_sha and max(project.activity.registered.get(key, OLDEST),
                            repo.changed(project.branch, candidate.path)) >= cutoff:
        return False
    return confirmed_temporary(project, candidate.path)


def apply(project, projects, selected, cutoff, row):
    repo = project.repo
    for candidate in selected:
        if not recheck(project, projects, candidate, cutoff):
            row['skippedAfterRecheck'] += 1
            continue
        if candidate.sha:
            repo.delete_file(project.branch, candidate.path, candidate.sha)
            files = repo.files(project.branch)
            require(candidate.path not in files, 'workflow_deletion_unconfirmed')
            del project.files[candidate.path]
            row['deletedFiles'] += 1
        for index, (rid, wid) in enumerate(candidate.runs.items()):
            if row['deletedRuns'] >= RUN_LIMIT:
                row['deferredRuns'] += len(candidate.runs) - index
                break
            if (candidate.sha and index == 0) or (index and index % 25 == 0):
                if not recheck(project, projects, candidate, cutoff, file_removed=bool(candidate.sha)):
                    row['skippedAfterRecheck'] += 1
                    break
            live = repo.get(f'/actions/runs/{rid}', missing=True)
            if live is None:
                continue
            require(live['id'] == rid and live['workflow_id'] == wid
                    and live['repository']['full_name'].lower() == repo.key
                    and workflow_path(live['path']) == candidate.path, 'run_identity_changed')
            if live.get('event') != 'workflow_dispatch' or run_time(live) >= cutoff:
                row['skippedAfterRecheck'] += 1
                break
            repo.delete_run(rid)
            row['deletedRuns'] += 1
            time.sleep(1)
        if candidate.sha:
            project.definitions.pop(candidate.path)


def report(rows, errors, execute, cutoff):
    result = {'execute': execute, 'cutoffUTC': cutoff.isoformat(), 'discoveryErrors': errors, 'repositories': rows}
    Path('private-history-cleanup-result.json').write_text(json.dumps(result, indent=2) + '\n')
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as out:
            out.write('### 每周临时测试清理' + ('（执行）' if execute else '（只读预览）') + '\n\n')
            out.write(f'截止时间为 {cutoff:%Y-%m-%d %H:%M:%S} UTC。\n\n')
            out.write('| 仓库 | 状态 | 已核对定义 / 记录 | 候选定义 / 记录 | 已删定义 / 记录 | 延后记录 |\n'
                      '|---|---|---:|---:|---:|---:|\n')
            for row in rows:
                out.write('| {repository} | {status} {reason} | {scannedFiles} / {scannedRuns} | '
                          '{candidateFiles} / {candidateRuns} | '
                          '{deletedFiles} / {deletedRuns} | {deferredRuns} |\n'.format(**row))
            for owner, reason in errors.items():
                out.write(f'\n{owner} 仓库枚举未完成（{reason}）。\n')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--execute', action='store_true')
    execute = parser.parse_args().execute
    validate_context(os.environ)
    cutoff = datetime.now(UTC) - AGE
    projects, rows, errors = [], {}, {}
    names = set(KNOWN)
    for owner, secret in OWNERS.items():
        tokens = {t for t in (os.environ.get(secret), os.environ.get(SOURCE_TOKENS[owner])) if t}
        if not tokens:
            errors[owner] = 'credential_missing'
        for token in tokens:
            try:
                names.update(discover(owner, token))
            except (Stop, KeyError, ValueError, TypeError) as exc:
                errors[owner] = str(exc) if isinstance(exc, Stop) else 'invalid_repository_list'
    for name in sorted(names):
        repo = Repository(name, os.environ.get(OWNERS[name.split('/')[0]]),
                          os.environ.get(SOURCE_TOKENS[name.split('/')[0]]),
                          os.environ.get('RUNNER_ACTIONS_TOKEN') if name == ROOT else None)
        row = rows[name] = dict(repository=name if name in KNOWN else f'{name.split("/")[0]}/(discovered)',
                                status='incomplete', reason='', scannedFiles='—', scannedRuns='—',
                                candidateFiles=0, candidateRuns=0,
                                deletedFiles=0, deletedRuns=0, skippedAfterRecheck=0, deferredRuns=0)
        try:
            project = scan(repo)
            projects.append(project)
            row.update(scannedFiles=len(project.files), scannedRuns=project.activity.count)
        except (Stop, KeyError, ValueError, TypeError, yaml.YAMLError) as exc:
            row['reason'] = str(exc) if isinstance(exc, Stop) else 'invalid_repository_inventory'
            if row['reason'] == 'repository_read_only':
                row['status'] = 'archived/disabled'
    protected, used = graph(projects)
    complete = not errors and all(not r['reason'] for r in rows.values())
    for project in projects:
        row = rows[project.repo.name]
        try:
            selected = plan(project, protected, used, cutoff, complete)
            row.update(candidateFiles=sum(bool(c.sha) for c in selected),
                       candidateRuns=sum(len(c.runs) for c in selected))
            # Public logs/artifacts retain counts only for private repositories.
            if not project.private:
                row['candidates'] = [{'path': c.path, 'lastActivityUTC': c.last.isoformat(),
                                      'runs': len(c.runs), 'definition': bool(c.sha)} for c in selected]
            if execute:
                apply(project, projects, selected, cutoff, row)
            row['status'] = 'completed' if execute else 'preview'
        except (Stop, KeyError, ValueError, TypeError) as exc:
            row['reason'] = str(exc) if isinstance(exc, Stop) else 'invalid_cleanup_evidence'
    report(list(rows.values()), errors, execute, cutoff)
    for row in rows.values():
        print(json.dumps({k: v for k, v in row.items() if k != 'candidates'}), flush=True)
    return int(bool(errors) or any(row['status'] == 'incomplete' for row in rows.values()))


if __name__ == '__main__':
    raise SystemExit(main())
