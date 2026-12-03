from datetime import datetime, timedelta
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from tools import private_history_cleanup as c

BASE = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 4, 4, 30, tzinfo=c.UTC)
CUTOFF = NOW - c.AGE
OLD = CUTOFF - timedelta(seconds=1)
PATH = c.PREFIX + 'old probe.yaml'
SHA = '1' * 40


def run(repo, path=PATH, rid=123, wid=456, when=OLD, status='completed', refs=()):
    return dict(id=rid, path=path, status=status, workflow_id=wid, repository={'full_name': repo},
                event='workflow_dispatch', head_sha=SHA, created_at=OLD.isoformat(),
                updated_at=when.isoformat(), run_started_at=OLD.isoformat(),
                referenced_workflows=[{'path': ref} for ref in refs])


class FakeRepo:
    def __init__(self, name='chaonpu/Stock', files=None, runs=()):
        self.name, self.key = name, name.lower()
        self.blobs = dict(files or {})
        self.temp = {'on': 'workflow_dispatch', 'name': 'Temporary test', 'jobs': {}}
        self.docs = {sha: self.temp for sha in self.blobs.values()}
        self.historical = {SHA: self.temp}
        self.runs = {r['id']: r for r in runs}
        self.dates = {path: OLD for path in self.blobs}
        self.registrations = []
        self.writes = []
        self.branch = 'production'
        self.archived = False
        self.private = True
        self.calls = []

    def metadata(self):
        return {'default_branch': self.branch, 'archived': self.archived, 'disabled': False, 'private': self.private}

    def get(self, endpoint, **kwargs):
        self.calls.append(endpoint)
        if endpoint == '/branches?per_page=1':
            return [self.branch]
        if endpoint.startswith('/actions/workflows?'):
            return {'total_count': len(self.registrations), 'workflows': self.registrations}
        if endpoint.startswith('/actions/runs?'):
            page = int(endpoint.rsplit('=', 1)[-1])
            values = list(self.runs.values())
            return {'total_count': len(values), 'workflow_runs': values[(page-1)*100:page*100]}
        if endpoint.startswith('/actions/runs/'):
            return self.runs.get(int(endpoint.split('/')[-1]))
        raise AssertionError(endpoint)

    def files(self, branch):
        assert branch == self.branch
        return self.blobs.copy()

    def definition(self, sha):
        return self.docs[sha]

    def historical_definition(self, path, sha):
        return self.historical.get(sha)

    def changed(self, branch, path):
        assert branch == self.branch
        return self.dates[path]

    def delete_file(self, branch, path, sha):
        assert self.blobs[path] == sha and branch == self.branch
        self.writes.append(('file', branch, path, sha))
        del self.blobs[path]

    def delete_run(self, rid):
        self.writes.append(('run', rid))
        del self.runs[rid]


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.repo = FakeRepo(files={PATH: SHA})
        self.sleep = patch.object(c.time, 'sleep').start()
        self.addCleanup(patch.stopall)

    def stage(self, *repos):
        self.projects = [c.scan(repo) for repo in repos or (self.repo,)]
        self.project = self.projects[0]
        protected, used = c.graph(self.projects)
        self.selected = c.plan(self.project, protected, used, CUTOFF)
        return self.selected

    def apply(self):
        row = dict(deletedFiles=0, deletedRuns=0, deferredRuns=0, skippedAfterRecheck=0)
        c.apply(self.project, self.projects, self.selected, CUTOFF, row)
        return row

    def test_weekly_schedule_and_owner_manual_preview(self):
        import yaml
        workflow = yaml.load((BASE/'.github/workflows/private-history-cleanup.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(workflow['on']['schedule'], [{'cron': '30 20 * * 6'}])
        self.assertEqual(workflow['on']['workflow_dispatch']['inputs']['dry_run']['default'], 'true')
        env = dict(GITHUB_EVENT_NAME='schedule', GITHUB_REPOSITORY=c.ROOT, GITHUB_WORKFLOW_REF=c.ENTRY,
                   GITHUB_REF='refs/heads/main', GITHUB_ACTOR='schedule-editor')
        c.validate_context(env)
        with self.assertRaises(c.Stop):
            c.validate_context(dict(env, GITHUB_EVENT_NAME='workflow_dispatch'))
        with self.assertRaises(c.Stop):
            c.validate_context(dict(env, GITHUB_EVENT_NAME='pull_request'))
        with self.assertRaises(c.Stop):
            c.validate_context(dict(env, GITHUB_REF='refs/heads/other'))

    def test_runner_and_targets_in_the_real_production_routes_are_pinned(self):
        from scheduler import android_publish, calendar_watchdog, production_evidence, production_recovery
        self.assertEqual(c.PINNED[c.ROOT], {p.name for p in (BASE/'.github/workflows').glob('*.yml')})
        tasks = json.loads((BASE/'config/repositories.json').read_text())['tasks']
        for task in tasks.values():
            for name in ('cloudWorkflow', 'windowsWorkflow'):
                if task[name]:
                    self.assertIn(task[name], c.PINNED[task['repo']])
        android = tasks['android']
        for name in ('signingCloudWorkflow', 'signingWindowsWorkflow'):
            self.assertIn(android[name], c.PINNED[android['signingRepo']])
        stock = c.PINNED['chaonpu/Stock']
        for table in (production_evidence.WORKFLOWS, production_evidence.CLOUD_WORKFLOWS):
            self.assertTrue(set(table.values()) <= stock)
        for workflow, recovery, _ in production_recovery.SCOPES.values():
            self.assertTrue({workflow, recovery} <= stock)
        for module in (android_publish, calendar_watchdog):
            self.assertIn(module.WORKFLOW, c.PINNED[module.REPO])
        self.assertIn('calendar-watchdog.yml', c.PINNED['chaonpu/ziwuxilv'])

    def test_executed_cleanup_includes_definition_then_history(self):
        self.repo.runs[123] = run(self.repo.name)
        self.stage()
        self.assertFalse(self.repo.writes)  # Same plan as a manual dry-run.
        row = self.apply()
        self.assertEqual(self.repo.writes, [('file', 'production', PATH, SHA), ('run', 123)])
        self.assertEqual((row['deletedFiles'], row['deletedRuns']), (1, 1))

    def test_only_old_unused_files_without_runs(self):
        self.assertEqual([p.path for p in self.stage()], [PATH])
        self.repo.dates[PATH] = CUTOFF
        self.assertEqual(self.stage(), [])
        self.repo.dates[PATH] = NOW
        self.assertEqual(self.stage(), [])

    def test_new_run_or_rerun_protects_all_old_history_on_all_branches(self):
        self.repo.runs[1] = run(self.repo.name, rid=1)
        for date in (CUTOFF, NOW):
            self.repo.runs[2] = run(self.repo.name, PATH+'@refs/heads/feature', rid=2, when=date)
            self.assertEqual(self.stage(), [])
        self.repo.runs[2]['updated_at'] = OLD.isoformat()
        self.repo.runs[2]['run_started_at'] = NOW.isoformat()
        self.assertEqual(self.stage(), [])

    def test_queued_in_progress_and_pending_preserve_entire_workflow(self):
        self.repo.runs[1] = run(self.repo.name, rid=1)
        for status in ('queued', 'in_progress', 'waiting', 'pending', 'requested'):
            self.repo.runs[2] = run(self.repo.name, rid=2, status=status)
            self.assertEqual(self.stage(), [])

    def test_retired_path_and_protected_history(self):
        self.repo.blobs.clear()
        self.repo.runs = {1: run(self.repo.name, rid=1), 2: run(self.repo.name,
            c.PREFIX+'production-publish-recovery-us.yml@main', rid=2, wid=678)}
        self.assertEqual([p.path for p in self.stage()], [PATH])
        self.apply()
        self.assertEqual(self.repo.writes, [('run', 1)])

    def test_same_workflow_id_renamed_to_protected_path(self):
        self.repo.runs[1] = run(self.repo.name, rid=1)
        self.repo.registrations = [{'id': 456, 'path': c.PREFIX+'run-us.yml'}]
        self.assertEqual(self.stage(), [])

    def test_file_modification_after_last_run_keeps_history(self):
        self.repo.runs[1] = run(self.repo.name, rid=1)
        self.repo.dates[PATH] = NOW
        self.assertEqual(self.stage(), [])

    def test_race_new_run_aborts_whole_candidate(self):
        self.stage()
        self.repo.runs[2] = run(self.repo.name, rid=2, when=NOW)
        self.assertEqual(self.apply()['skippedAfterRecheck'], 1)
        self.assertFalse(self.repo.writes)

    def test_recreated_or_edited_path_stops_removal(self):
        self.stage()
        self.repo.blobs[PATH] = '2'*40
        with self.assertRaisesRegex(c.Stop, 'tree_changed'):
            self.apply()
        self.assertFalse(self.repo.writes)

    def test_same_blob_recommitted_or_new_default_branch(self):
        self.stage()
        self.repo.dates[PATH] = NOW
        self.assertEqual(self.apply()['skippedAfterRecheck'], 1)
        self.repo.branch = 'new'
        with self.assertRaisesRegex(c.Stop, 'default_branch_changed'):
            self.apply()

    def test_automatic_triggers_protect_definitions_and_every_record(self):
        self.repo.runs[123] = run(self.repo.name)
        for event in ('push', 'schedule', 'workflow_call', 'workflow_run', 'pull_request',
                      'issues', 'issue_comment', 'repository_dispatch'):
            self.repo.docs[SHA] = dict(self.repo.temp, on={'workflow_dispatch': {}, event: {}})
            self.assertEqual(self.stage(), [])
        self.repo.docs[SHA] = self.repo.temp
        self.repo.runs[123]['event'] = 'push'
        self.assertEqual(self.stage(), [])

    def test_manual_business_app_and_unclassified_workflows_are_kept(self):
        for name in ('Community image upload', 'Profile Registry update', 'Deploy production'):
            self.repo.docs[SHA] = {'on': 'workflow_dispatch', 'name': name}
            self.assertEqual(self.stage(), [])
        temp = dict(self.repo.temp, env={'RUNNER_CLEANUP_CLASS': 'temporary-test'})
        for name in ('Temporary APK signing test', 'One-shot Android build test'):
            self.repo.docs[SHA] = dict(temp, name=name)
            self.assertEqual(self.stage(), [])
        # App repositories require an explicit opt-in even for names resembling temporary tests.
        app = FakeRepo('chaonpu/ziwuxilv', {PATH: SHA})
        self.assertEqual(self.stage(app), [])
        app.docs[SHA] = temp
        self.assertEqual(len(self.stage(app)), 1)
        for filename in ('community-media-upload.yml','profile-tests.yml','profile-update.yml'):
            self.assertIn(filename, c.PINNED[app.name])

    def test_retired_manual_record_needs_only_temporary_manual_source_at_all_commits(self):
        self.repo.blobs.clear()
        self.repo.runs[123] = run(self.repo.name)
        self.repo.runs[124] = dict(run(self.repo.name, rid=124), head_sha='2'*40)
        self.assertEqual(self.stage(), [])
        for doc in ({'on': ['push','workflow_dispatch'], 'name': 'Temporary test'},
                    {'on': 'workflow_dispatch', 'name': 'User settings'}):
            self.repo.historical['2'*40] = doc
            self.assertEqual(self.stage(), [])
        self.repo.historical['2'*40] = self.repo.temp
        self.assertEqual(len(self.stage()), 1)

    def test_marker_does_not_override_automatic_triggers_or_app_build_steps(self):
        doc = {'name': 'Temporary test', 'on': ['workflow_dispatch', 'push'],
               'env': {'RUNNER_CLEANUP_CLASS': 'temporary-test'}}
        self.assertFalse(c.temporary_test('chaonpu/new', PATH, doc))
        doc.update(on='workflow_dispatch', jobs={'build': {'steps': [{'run': './gradlew assembleRelease'}]}})
        self.assertFalse(c.temporary_test('chaonpu/new', PATH, doc))

    def test_newly_registered_with_an_old_commit_is_kept(self):
        self.repo.registrations = [{'id': 456, 'path': PATH, 'created_at': NOW.isoformat()}]
        self.assertEqual(self.stage(), [])

    def test_new_activity_between_file_and_history_stops_run_deletion(self):
        self.repo.runs[123] = run(self.repo.name)
        self.stage()
        original = self.repo.delete_file
        def remove(*args):
            original(*args)
            self.repo.runs[124] = run(self.repo.name, rid=124, when=NOW)
        with patch.object(self.repo, 'delete_file', side_effect=remove):
            row = self.apply()
        self.assertEqual((row['deletedFiles'], row['deletedRuns'], row['skippedAfterRecheck']), (1, 0, 1))

    def test_unreadable_caller_cannot_authorize_cleaning_reusable_definition(self):
        self.repo.docs[SHA] = {'on': {'workflow_call': {}}}
        self.stage()
        protected, used = c.graph(self.projects)
        self.assertFalse(c.plan(self.project, protected, used, CUTOFF, complete_inventory=False))

    def test_file_delete_denied_preserves_run_history(self):
        self.repo.runs[123] = run(self.repo.name)
        self.stage()
        with patch.object(self.repo, 'delete_file', side_effect=c.Stop('403')), self.assertRaises(c.Stop):
            self.apply()
        self.assertFalse(self.repo.writes)
        self.assertIn(123, self.repo.runs)

    def test_run_identity_rechecked_before_delete(self):
        self.repo.blobs.clear()
        self.repo.runs[123] = run(self.repo.name)
        self.stage()
        original = self.repo.get
        def read(path, **kwargs):
            if path == '/actions/runs/123':
                return dict(self.repo.runs[123], repository={'full_name': 'other/repo'})
            return original(path, **kwargs)
        with patch.object(self.repo, 'get', side_effect=read), self.assertRaisesRegex(c.Stop, 'identity'):
            self.apply()
        self.assertFalse(self.repo.writes)

    def test_multi_page_inventory_and_limit_resume(self):
        self.repo.runs = {i: run(self.repo.name, rid=i) for i in range(1, 102)}
        self.stage()
        self.assertEqual(len(self.selected[0].runs), 101)
        with patch.object(c, 'RUN_LIMIT', 100):
            self.assertEqual(self.apply()['deferredRuns'], 1)
        self.stage()
        self.assertIsNone(self.selected[0].sha)
        self.apply()
        self.assertFalse(self.repo.runs)
        self.assertEqual(sum(op[0] == 'file' for op in self.repo.writes), 1)

    def test_truncated_or_missing_inventory_cannot_authorize_deletion(self):
        original = self.repo.get
        def truncated(path, **kwargs):
            if path.startswith('/actions/runs?'):
                return {'total_count': 1, 'workflow_runs': []}
            return original(path, **kwargs)
        with patch.object(self.repo, 'get', side_effect=truncated), self.assertRaisesRegex(c.Stop, 'incomplete'):
            self.stage()
        self.assertFalse(self.repo.writes)

    def test_static_calls_workflow_run_and_transitive_dependencies(self):
        caller = FakeRepo(c.ROOT, {c.PREFIX+'stock-us.yml': 'a'*40})
        caller.docs['a'*40] = {'jobs': {'call': {'uses': 'chaonpu/Stock/'+PATH+'@main'}}}
        self.repo.docs[SHA] = {'name': 'old probe', 'on': {'workflow_call': {}}, 'jobs': {}}
        other = c.PREFIX + 'listener.yml'
        self.repo.blobs[other] = 'b'*40
        self.repo.docs['b'*40] = {'on': {'workflow_run': {'workflows': ['old probe']}}}
        self.repo.dates[other] = OLD
        self.assertEqual(self.stage(self.repo, caller), [])

    def test_recent_reusable_workflow_execution_from_another_repo(self):
        caller = FakeRepo('anwpustudent-lab/Test')
        caller.runs[1] = run(caller.name, c.PREFIX+'ci.yml', rid=1, when=NOW,
                             refs=['chaonpu/Stock/'+PATH+'@refs/heads/main'])
        self.assertEqual(self.stage(self.repo, caller), [])

    def test_discovery_all_pages_owned_only_and_org(self):
        def reply(token, path):
            if path.startswith('/orgs/ZIWUXILV/repos'):
                return [{'owner': {'login': 'ZIWUXILV'}, 'full_name': 'ZIWUXILV/database'}]
            foreign = {'owner': {'login': 'external'}, 'full_name': 'external/project'}
            new = {'owner': {'login': 'chaonpu'}, 'full_name': 'chaonpu/new-repo'}
            return [foreign]*100 if path.endswith('page=1') else [new]
        with patch.object(c, 'request', side_effect=reply):
            self.assertEqual(c.discover('chaonpu', 'fake'), {'chaonpu/new-repo'})
            self.assertEqual(c.discover('ZIWUXILV', 'fake'), {'ZIWUXILV/database'})
        with self.assertRaises(c.Stop):
            c.Repository('external/project', 'fake')

    def test_mutation_endpoints_are_scoped_to_exact_default_branch_blob_or_numeric_run(self):
        repo = c.Repository('chaonpu/Stock', 'fake')
        with patch.object(c, 'request', return_value={'commit': {'sha': SHA}}) as request:
            for path in ('ledger/latest.json', c.PREFIX+'../other.yml', c.PREFIX+'run-us.yml'):
                with self.assertRaises(c.Stop):
                    repo.delete_file('production', path, SHA)
            for value in (0, '1/cancel', True):
                with self.assertRaises(c.Stop):
                    repo.delete_run(value)
            self.assertFalse(request.called)
            repo.delete_file('production', PATH, SHA)
            self.assertIn('old%20probe.yaml', request.call_args.args[1])
            self.assertEqual(request.call_args.kwargs['body']['branch'], 'production')
            self.assertEqual(request.call_args.kwargs['body']['sha'], SHA)

    def test_default_tree_requires_positive_evidence_and_accepts_non_ascii_names(self):
        repo = c.Repository(c.ROOT, 'fake')
        with patch.object(repo, 'get', return_value={'truncated': False, 'tree': []}):
            self.assertEqual(repo.files('master'), {})
        with patch.object(repo, 'get', return_value={'truncated': True, 'tree': []}), self.assertRaises(c.Stop):
            repo.files('master')
        self.assertEqual(c.workflow_path(c.PREFIX+'旧任务@2026.yaml@refs/heads/a'), c.PREFIX+'旧任务@2026.yaml')
        self.assertIsNone(c.workflow_path('dynamic/pages/pages-build-deployment'))

    def test_actions_and_workflow_file_credentials_follow_the_endpoint(self):
        repo = c.Repository('chaonpu/Stock', 'actions', 'source')
        with patch.object(c, 'request', return_value={'commit': {'sha': SHA}}) as api:
            repo.get('/git/trees/main')
            repo.get('/actions/runs')
            repo.delete_file('production', PATH, SHA)
            repo.delete_run(123)
        self.assertEqual([call.args[0] for call in api.call_args_list], ['source', 'actions', 'source', 'actions'])


if __name__ == '__main__':
    unittest.main()
