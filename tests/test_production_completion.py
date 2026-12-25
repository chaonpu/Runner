from copy import deepcopy
import json
import unittest
from unittest.mock import DEFAULT, call, patch

from scheduler.production_ports import ProductionPorts, PUBLIC, PRIVATE, CONFIG, REGISTRY
from scheduler.production_lease import Lease, cleanup
from scheduler.production_session import start, observe
from scheduler.production_registry import RegistryGuard, bind_run, observe_run, reserve
from test_production_ports import Backend, record, env
from test_production_session import Clock, DAY, OWNER, TARGET, SOURCE
from tests.production_fixtures import idle_config


class LifecycleBackend(Backend):
    def __init__(self):
        super().__init__()
        self.config = idle_config()
        self.lose_config_ack=False
        self.fail_attest=False

    def request(self, token, method, path, body=None):
        if method=='PUT' and path==PUBLIC+'/contents/'+CONFIG:
            import base64
            self.calls.append((method,path))
            assert body['sha']==record(CONFIG,self.config)['sha']
            self.config=json.loads(base64.b64decode(body['content']))
            if self.lose_config_ack:
                self.lose_config_ack=False
                raise TimeoutError('accepted permit ACK lost')
            return {'content':{'sha':record(CONFIG,self.config)['sha']}}
        return super().request(token,method,path,body)

    def reader(self,token):
        original=super().reader(token)
        backend=self
        class Reader:
            def get(self,path):
                if path==PRIVATE+f'/actions/runs/{TARGET}/jobs?filter=latest&per_page=100':
                    row=backend.state['tasks'][0]
                    return {'total_count':1,'jobs':[{'run_id':TARGET,'status':'completed','conclusion':'success',
                        'name':f"effect-v1:{row['id']}:{row['coordinatorRunId']}:{row.get('publicationMode','formal')}",
                        'completed_at':'2026-10-17T06:00:06Z',
                        'steps':[{'name':'Verify and attest published ledger receipt','status':'completed',
                                  'conclusion':'failure' if backend.fail_attest else 'success',
                                  'completed_at':'2026-10-17T06:00:05Z'}]}]}
                return original.get(path)
        return Reader()


class CompletionTests(unittest.TestCase):
    def setup_ports(self):
        backend=LifecycleBackend(); clock=Clock()
        ports=ProductionPorts(env(),requester=backend.request,reader_factory=backend.reader,
            bill=lambda *args:{'status':'exhausted','independentlyVerified':True,
                'remainingFreeMinutes':0,'period':'2026-10','observedAt':'2026-10-17T06:00:00+00:00'},
            runner=lambda *args:{'name':'ziwuxilv-stock-win','status':'online','busy':False,'labelsVerified':True},
            active=lambda *args:{'status':'no_active_run'},clock=clock)
        return backend,ports,clock

    def pending_finish(self, task='stock_a'):
        backend, ports, clock = self.setup_ports()
        lease = Lease(ports)
        lease.arm(task, DAY, 'formal')
        self.addCleanup(lease.release)
        key = task + ':' + DAY
        workflow = backend.config['tasks'][task]['cloudWorkflow']
        backend.target.update(path='.github/workflows/' + workflow, status='completed',
                              conclusion='success', run_started_at='2026-10-17T05:59:00Z',
                              updated_at='2026-10-17T06:00:07Z')
        state = reserve(backend.config, backend.state, task, route='cloud', business_date=DAY,
                        coordinator_run_id=OWNER, source_sha=SOURCE, at=clock().isoformat())
        state = bind_run(backend.config, state, key, run_id=TARGET, at=clock().isoformat())
        backend.state = observe_run(backend.config, state, key, backend.target, at=clock().isoformat())
        backend.calls.clear()
        return backend, ports, {'taskId': key, 'runId': TARGET, 'sourceSha': SOURCE}

    def assert_single_finish_write(self, backend):
        self.assertEqual([call for call in backend.calls if call[0] != 'GET'],
                         [('PUT', PUBLIC + '/contents/' + REGISTRY)])

    def permit_change(self, task, phase):
        backend, ports, _ = self.setup_ports()
        if task == 'stock_us':
            ports.env['GITHUB_WORKFLOW_REF'] = 'chaonpu/Runner/.github/workflows/stock-us.yml@refs/heads/main'
        lease = Lease(ports)
        if phase != 'arm':
            lease.arm(task, DAY, 'formal')
        before = lease.read()
        backend.calls.clear()

        def change():
            if phase == 'arm':
                lease.arm(task, DAY, 'formal')
            elif phase == 'release':
                lease.release()
            else:
                with patch('scheduler.production_ports.ReadOnlyPorts', return_value=ports):
                    cleanup(ports.env)

        return backend, lease, before, change

    def assert_one_permit_write(self, backend):
        self.assertEqual([c for c in backend.calls if c[0] != 'GET'],
                         [('PUT', PUBLIC + '/contents/' + CONFIG)])

    def test_permit_last_read_can_confirm_both_markets_and_cleanup(self):
        for task in ('stock_a', 'stock_us'):
            for phase in ('arm', 'release', 'cleanup'):
                with self.subTest(task=task, phase=phase):
                    backend, lease, before, change = self.permit_change(task, phase)
                    # One pre-write read, nine old responses, then the actual written document.
                    with patch.object(Lease, 'read', wraps=lease.read,
                                      side_effect=[before] * 10 + [DEFAULT]) as read, \
                            patch('scheduler.production_lease.time.sleep') as sleep:
                        change()
                    self.assertEqual(read.call_count, 11)
                    self.assertEqual(sleep.call_args_list, [call(0.5)] * 9)
                    self.assert_one_permit_write(backend)
                    if phase == 'arm':
                        self.assertEqual(backend.config['activeLease']['taskId'], task + ':' + DAY)
                    else:
                        self.assertEqual(backend.config, idle_config())

    def test_permit_stale_timeout_and_drift_stop_without_rewriting(self):
        for phase, error in [('arm', 'production_permit_confirmation_failed'),
                             ('release', 'production_permit_restore_unconfirmed'),
                             ('cleanup', 'permit_cleanup_unconfirmed')]:
            for kind in ('stale', 'config', 'blob', 'read_error'):
                with self.subTest(phase=phase, kind=kind):
                    backend, _, before, change = self.permit_change('stock_us', phase)
                    cfg, sha = before
                    unexpected = {
                        'config': (dict(cfg, description='concurrent edit'), sha),
                        'blob': (cfg, 'f' * 40),
                        'read_error': RegistryGuard('ports_response_uncertain_no_retry'),
                    }
                    reads = [before] * 11 if kind == 'stale' else [before, unexpected[kind]]
                    reason = 'ports_response_uncertain_no_retry' if kind == 'read_error' else error
                    with patch.object(Lease, 'read', side_effect=reads) as read, \
                            patch('scheduler.production_lease.time.sleep') as sleep:
                        with self.assertRaisesRegex(RegistryGuard, reason):
                            change()
                    self.assertEqual(read.call_count, len(reads))
                    self.assertEqual(sleep.call_count, 9 if kind == 'stale' else 0)
                    self.assert_one_permit_write(backend)

    def test_permit_different_written_blob_is_not_confirmation(self):
        backend, lease, before, change = self.permit_change('stock_a', 'arm')

        def read():
            return (lease.armed, 'e' * 40) if lease.armed else before

        with patch.object(Lease, 'read', side_effect=read), \
                patch('scheduler.production_lease.time.sleep') as sleep:
            with self.assertRaisesRegex(RegistryGuard, 'production_permit_confirmation_failed'):
                change()
        sleep.assert_not_called()
        self.assert_one_permit_write(backend)

    def test_permit_invalid_write_receipt_cannot_trigger_a_retry(self):
        for invalid in (None, {}, {'sha': 'bad'}, {'sha': record(CONFIG, idle_config())['sha']}):
            with self.subTest(invalid=invalid):
                _, lease, _, change = self.permit_change('stock_us', 'arm')
                with patch.object(lease, 'put', return_value={'content': invalid}) as put, \
                        patch.object(lease, 'read', wraps=lease.read) as read, \
                        patch('scheduler.production_lease.time.sleep') as sleep:
                    with self.assertRaisesRegex(RegistryGuard, 'production_permit_confirmation_failed'):
                        change()
                put.assert_called_once()
                read.assert_called_once()
                sleep.assert_not_called()

    def test_finish_accepts_last_read_after_stale_main_for_both_markets(self):
        for task in ('stock_a', 'stock_us'):
            with self.subTest(task=task):
                backend, ports, session = self.pending_finish(task)
                before = ports.load()
                # Real initial load, nine stale reads, then the live registry on read ten.
                reads = [DEFAULT] + [before] * 9 + [DEFAULT]
                with patch.object(ports, 'load', wraps=ports.load, side_effect=reads), \
                        patch('scheduler.production_session.time.sleep') as sleep:
                    result = ports.finish(session)
                self.assertTrue(result['businessVerified'])
                self.assertFalse(result['safeToRetry'])
                self.assertEqual(backend.state['tasks'][0]['status'], 'verified')
                self.assertEqual(sleep.call_args_list, [call(0.5)] * 9)
                self.assert_single_finish_write(backend)

    def test_finish_permanently_old_main_times_out_without_rewriting(self):
        backend, ports, session = self.pending_finish()
        before = ports.load()
        with patch.object(ports, 'load', return_value=before) as read, \
                patch('scheduler.production_session.time.sleep') as sleep:
            with self.assertRaisesRegex(RegistryGuard, 'visibility_timeout_no_redispatch'):
                ports.finish(session)
        self.assertEqual(read.call_count, 1 + 10)
        self.assertEqual(sleep.call_count, 9)
        self.assert_single_finish_write(backend)

    def test_finish_conflicting_read_stops_immediately(self):
        for drift in ('config', 'state', 'blob'):
            with self.subTest(drift=drift):
                backend, ports, session = self.pending_finish()
                before = ports.load()
                config, state, sha = deepcopy(before)
                if drift == 'config':
                    config['description'] = 'concurrent edit'
                elif drift == 'state':
                    state['description'] = 'concurrent edit'
                    sha = record(REGISTRY, state)['sha']
                else:
                    sha = 'f' * 40
                with patch.object(ports, 'load', side_effect=[before, (config, state, sha)]), \
                        patch('scheduler.production_session.time.sleep') as sleep:
                    with self.assertRaisesRegex(RegistryGuard, 'registry_confirmation_mismatch'):
                        ports.finish(session)
                sleep.assert_not_called()
                self.assert_single_finish_write(backend)

    def test_exact_task_lease_full_fake_http_effect_verification_and_off_restore(self):
        backend,ports,clock=self.setup_ports(); original=deepcopy(backend.config)
        lease=Lease(ports); lease.arm('stock_us',DAY,'formal')
        self.assertEqual(backend.config['activeLease']['taskId'],'stock_us:'+DAY)
        self.assertTrue(backend.config['tasks']['stock_us']['enabledForDispatch'])
        self.assertFalse(backend.config['tasks']['stock_a']['enabledForDispatch'])
        session=start(ports,'stock_us',DAY,env(),clock=clock)
        backend.target.update(status='completed',conclusion='success',run_started_at='2026-10-17T05:59:00Z',updated_at='2026-10-17T06:00:07Z')
        observe(ports,session,env(),clock=clock)
        result=ports.finish(session)
        self.assertTrue(result['businessVerified'])
        self.assertTrue(result['formalReportVerified'])
        self.assertEqual(backend.state['tasks'][0]['status'],'verified')
        lease.release()
        self.assertEqual(backend.config,original)
        self.assertEqual(ports.load()[1]['tasks'][0]['status'],'verified')
        self.assertEqual(len([x for x in backend.calls if x[0]=='POST']),1)

    def test_catchup_verified_as_data_effect_never_as_formal_report(self):
        backend,ports,clock=self.setup_ports(); lease=Lease(ports)
        backend.evidence_jobs['jobs'][0]['name']+=':theoretical_catchup'
        lease.arm('stock_us',DAY,'theoretical_catchup')
        session=start(ports,'stock_us',DAY,env(),clock=clock)
        backend.target.update(status='completed',conclusion='success',run_started_at='2026-10-17T05:59:00Z',updated_at='2026-10-17T06:00:07Z')
        observe(ports,session,env(),clock=clock)
        out=ports.finish(session)
        self.assertEqual(out['publicationMode'],'theoretical_catchup')
        self.assertFalse(out['formalReportVerified'])
        self.assertTrue(out['businessVerified'])
        lease.release()

    def test_green_run_without_private_attestation_never_becomes_verified(self):
        backend,ports,clock=self.setup_ports(); lease=Lease(ports); lease.arm('stock_us',DAY,'formal')
        session=start(ports,'stock_us',DAY,env(),clock=clock)
        backend.target.update(status='completed',conclusion='success',run_started_at='2026-10-17T05:59:00Z',updated_at='2026-10-17T06:00:07Z')
        observe(ports,session,env(),clock=clock); backend.fail_attest=True
        with self.assertRaises(RegistryGuard): ports.finish(session)
        self.assertEqual(backend.state['tasks'][0]['status'],'awaiting_effect_verification')
        lease.release()

    def test_accepted_permit_with_lost_ack_can_only_restore_own_exact_config(self):
        backend,ports,_=self.setup_ports(); old=deepcopy(backend.config); lease=Lease(ports)
        backend.lose_config_ack=True
        with self.assertRaises(TimeoutError): lease.arm('stock_us',DAY,'formal')
        self.assertTrue(backend.config['dispatchEnabled'])
        lease.release()
        self.assertEqual(backend.config,old)

    def test_existing_lease_cannot_be_overwritten(self):
        backend,ports,_=self.setup_ports(); first=Lease(ports); first.arm('stock_us',DAY,'formal')
        with self.assertRaises(RegistryGuard): Lease(ports).arm('stock_a',DAY,'formal')
        first.release()

    def test_bot_launch_requires_an_actual_trusted_parent(self):
        fake=dict(env(),GITHUB_ACTOR='github-actions[bot]',BOOTSTRAP_RUN_ID='90000000444',
                  REQUEST_TASK='stock_us',REQUEST_PUBLICATION_MODE='formal',REQUEST_BUSINESS_DATE='')
        class Wrong:
            def get(self,path): return {'id':90000000444,'actor':{'login':'other'}}
        with self.assertRaises(RegistryGuard):
            ProductionPorts(fake,reader_factory=lambda token:Wrong(),requester=lambda *args:None)


if __name__=='__main__': unittest.main()
