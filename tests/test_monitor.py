"""Simulated clock, injected faults and a real loopback receiver for scripts/monitor.py."""
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scripts import monitor as m
from scripts.monitor_receiver import Receiver, overdue

ROOT = Path(__file__).resolve().parents[1]
MONITOR = str(ROOT / 'scripts/monitor.py')
SECRETS = ['ghp_SyntheticSecretValue0123456789', 'hook-token-SYNTHETIC-99', 'https://user:pw-SYNTH@example.test']
OK = json.dumps({'pin': 'x', 'projects': {'o/a': [], 'o/b': []}, 'builds': []}, indent=2)
DRIFT = json.dumps({'pin': 'x', 'projects': {'o/a': ['Workflow delivery.yml ausente ' + SECRETS[2]], 'o/b': []}})
GH = "Command '['gh', 'api', 'repos/o/a/commits/HEAD']' returned non-zero exit status 1."
AUTH = json.dumps({'pin': 'x', 'projects': {'o/a': [GH], 'o/b': [GH]}})
NETWORK = json.dumps({r: {'status': 'error', 'reason': '<urlopen error [Errno -3] Temporary failure in name resolution>'}
                      for r in ('o/a', 'o/b')})
TRACEBACK = 'Traceback (most recent call last):\n  File "x"\nRuntimeError: boom token=' + SECRETS[0] + '\n'


def at(day, clock):
    return f'2026-12-{day:02d}T{clock}+00:00'


class Monitor(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='monitor-')
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        self.state = self.tmp / 'state'
        self.config = self.tmp / 'monitor.json'
        self.receiver = self.start_receiver()
        self.write_config()

    def start_receiver(self, **faults):
        receiver = Receiver(self.tmp / f'receiver-{len(list(self.tmp.glob("receiver-*")))}.jsonl', **faults).start()
        self.addCleanup(receiver.stop)
        return receiver

    def write_config(self, alerts=None, signal_options=None, jobs=None, receiver=None):
        receiver = receiver or self.receiver
        base = f'http://127.0.0.1:{receiver.http_port}/ping/'
        self.config.write_text(json.dumps({
            'alerts': alerts or {'enabled': True, 'smtp': {'host': '127.0.0.1', 'port': receiver.smtp_port,
                                                           'from': 'monitor@localhost', 'to': ['ops@localhost']}},
            'signal': signal_options or {'enabled': True, 'urls': {
                'audit': base + 'audit?token=' + SECRETS[1], 'node-updates': base + 'node-updates',
                'check': base + 'check'}},
            'jobs': jobs or {}}))

    def env(self, now, **extra):
        values = dict(os.environ, PROJECT_MONITOR_NOW=now, PROJECT_MONITOR_STATE=str(self.state),
                      PROJECT_MONITOR_CONFIG=str(self.config), PROJECT_MONITOR_UNITS=str(ROOT / 'systemd'),
                      PROJECT_MONITOR_BOOT='boot-a', GH_TOKEN=SECRETS[0], PYTHONDONTWRITEBYTECODE='1')
        for name in ('INVOCATION_ID', 'SERVICE_RESULT', 'EXIT_CODE', 'EXIT_STATUS'):
            values.pop(name, None)
        values.update(extra)
        return values

    def script(self, stdout='', stderr='', code=0):
        return f'import sys; sys.stdout.write({stdout!r}); sys.stderr.write({stderr!r}); sys.exit({code})'

    def wrap(self, now, job='audit', stdout='', stderr='', code=0, command=None, extra=(), **env):
        command = command or [sys.executable, '-c', self.script(stdout, stderr, code)]
        return subprocess.run([sys.executable, MONITOR, 'run', job, *extra, '--', *command],
                              env=self.env(now, **env), capture_output=True, text=True, timeout=60)

    def cli(self, now, *args, **env):
        return subprocess.run([sys.executable, MONITOR, *args], env=self.env(now, **env),
                              capture_output=True, text=True, timeout=60)

    def spawn(self, now, job='audit', **env):
        """Wrapper with a child that hangs, as a stuck routine."""
        process = subprocess.Popen([sys.executable, MONITOR, 'run', job, '--', sys.executable, '-c',
                                    'import time; time.sleep(60)'], env=self.env(now, **env),
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(lambda: process.poll() is None and os.killpg(process.pid, signal.SIGKILL))
        for _ in range(100):
            runs = self.read_state()['runs'].get(job, []) if (self.state / 'state.json').exists() else []
            if runs and 'end' not in runs[-1] and len(self.children(process.pid)):
                return process
            time.sleep(0.05)
        self.fail('wrapper did not start')

    def children(self, pid):
        path = Path(f'/proc/{pid}/task/{pid}/children')
        return path.read_text().split() if path.exists() else []

    def read_state(self):
        return json.loads((self.state / 'state.json').read_text())

    def mails(self, receiver=None):
        return [tuple(r['subject'].split()[1:]) for r in (receiver or self.receiver).records('mail')]

    def signals(self):
        return [(r['job'], r['event']) for r in self.receiver.records('signal')]

    def assert_clean(self, *texts):
        everything = '\n'.join(texts + ((self.state / 'state.json').read_text(), self.receiver.log.read_text()
                                        if self.receiver.log.exists() else ''))
        for secret in SECRETS:
            self.assertNotIn(secret, everything)
        self.assertNotIn('Traceback', ''.join(r['body'] for r in self.receiver.records('mail')))

    def test_normal_operation_is_silent_and_output_passes_through(self):
        receiver = self.start_receiver(http_failures=1)
        self.write_config(receiver=receiver)
        self.receiver = receiver
        result = self.wrap(at(22, '10:15:30'), stdout=OK, stderr='progress\n')
        self.assertEqual((result.returncode, result.stdout), (0, OK))
        self.assertIn('progress', result.stderr)
        self.assertEqual(self.signals(), [('audit', 'start'), ('audit', 'success')])
        rids = {r['rid'] for r in receiver.records('signal')}
        self.assertEqual(rids, {self.read_state()['runs']['audit'][0]['id']})
        for now in (at(22, '10:50:00'), at(23, '09:00:00')):
            self.assertEqual(self.cli(now, 'check').returncode, 0)
        self.assertEqual(self.mails(), [])
        self.assertEqual(self.read_state()['incidents'], {})

    def test_drift_repetition_reminder_and_single_recovery(self):
        self.assertEqual(self.wrap(at(22, '10:15:30'), stdout=DRIFT, code=1).returncode, 1)
        self.assertEqual(self.signals()[-1], ('audit', 'success'))
        self.assertEqual(self.mails(), [('ALERTA', 'audit', 'o/a', 'drift')])
        self.wrap(at(22, '12:00:00'), stdout=DRIFT, code=1)
        self.cli(at(22, '12:15:00'), 'check')
        self.assertEqual(len(self.mails()), 1)
        self.wrap(at(23, '10:15:30'), stdout=DRIFT, code=1)
        self.assertEqual(self.mails()[-1], ('LEMBRETE', 'audit', 'o/a', 'drift'))
        self.assertIn('count: 3', self.receiver.records('mail')[-1]['body'])
        self.assertEqual(self.wrap(at(24, '10:15:30'), stdout=OK).returncode, 0)
        self.wrap(at(25, '10:15:30'), stdout=OK)
        self.assertEqual(self.mails(), [('ALERTA', 'audit', 'o/a', 'drift'), ('LEMBRETE', 'audit', 'o/a', 'drift'),
                                        ('RECUPERADO', 'audit', 'o/a', 'drift')])
        self.assert_clean()

    def test_common_auth_and_network_are_single_incidents_without_secrets(self):
        self.wrap(at(22, '10:15:30'), stdout=DRIFT, code=1)
        auth = self.wrap(at(23, '10:00:00'), stdout=AUTH, code=1,
                         stderr=f'HTTP 401: Bad credentials (token {SECRETS[0]})\n')
        self.assertEqual(auth.returncode, 1)
        self.assertEqual(self.signals()[-1], ('audit', 'fail'))
        node = self.wrap(at(23, '10:05:00'), 'node-updates', stdout=NETWORK, code=1)
        self.assertEqual(node.returncode, 1)
        self.assertEqual(self.mails(), [('ALERTA', 'audit', 'o/a', 'drift'), ('ALERTA', 'audit', '*', 'auth'),
                                        ('ALERTA', 'node-updates', '*', 'network')])
        self.wrap(at(23, '11:00:00'), stdout=OK)
        self.assertEqual(sorted(self.mails()[3:]), [('RECUPERADO', 'audit', '*', 'auth'),
                                                   ('RECUPERADO', 'audit', 'o/a', 'drift')])
        status = self.cli(at(23, '11:05:00'), 'status')
        self.assertEqual(json.loads(status.stdout)['incidents'][0]['cause'], 'network')
        mail = self.receiver.records('mail')[1]
        self.assertEqual({line.split(':')[0] for line in mail['body'].splitlines() if ': ' in line}, set(m.FIELDS))
        self.assert_clean(status.stdout)

    def test_exceptions_preserve_exit_codes(self):
        cases = [(self.wrap(at(22, '10:15:30'), stderr=TRACEBACK, code=1), 1),
                 (self.wrap(at(22, '10:16:00'), 'node-updates', code=3, stdout=json.dumps(
                     {'sources': 'unavailable', 'reason': '<urlopen error timed out>', 'projects': {}})), 3),
                 (self.wrap(at(22, '10:17:00'), 'node-updates', code=2, stdout=json.dumps(
                     {'inventory': 'unreadable', 'reason': 'x'})), 2),
                 (self.wrap(at(22, '10:18:00'), command=[sys.executable, '-c',
                                                         'import os, signal; os.kill(os.getpid(), 9)']), 137),
                 (self.wrap(at(22, '10:19:00'), command=['/nonexistent/routine']), 127)]
        self.assertEqual([r.returncode for r, _ in cases], [c for _, c in cases])
        self.assertEqual(self.mails(), [('ALERTA', 'audit', '*', 'exception'),
                                        ('ALERTA', 'node-updates', '*', 'network'),
                                        ('ALERTA', 'node-updates', '*', 'config')])
        self.assertEqual(self.read_state()['incidents']['audit|*|exception']['count'], 3)
        self.assert_clean()

    def test_missed_late_interrupted_reboot_and_persistent_catch_up(self):
        self.cli(at(22, '00:00:00'), 'check')
        self.cli(at(22, '10:44:00'), 'check')
        self.assertEqual(self.mails(), [('ALERTA', 'node-updates', '*', 'missed')])
        self.cli(at(22, '10:46:00'), 'check')
        self.cli(at(22, '11:01:00'), 'check')
        self.assertEqual(self.mails()[1:], [('ALERTA', 'audit', '*', 'missed')])
        self.assertEqual(self.read_state()['incidents']['audit|*|missed']['count'], 1)
        stuck = self.spawn(at(23, '10:16:00'))
        self.cli(at(23, '10:50:00'), 'check')
        self.assertIn(('ALERTA', 'audit', '*', 'late'), self.mails())
        os.killpg(stuck.pid, signal.SIGKILL)
        stuck.wait()
        self.cli(at(23, '11:05:00'), 'check', PROJECT_MONITOR_BOOT='boot-b')
        self.assertEqual(self.mails()[-1], ('ALERTA', 'audit', '*', 'interrupted'))
        self.wrap(at(23, '11:10:00'), stdout=OK, PROJECT_MONITOR_BOOT='boot-b')
        self.cli(at(23, '11:30:00'), 'check', PROJECT_MONITOR_BOOT='boot-b')
        tail = self.mails()[-3:]
        self.assertEqual(sorted(tail), [('RECUPERADO', 'audit', '*', c) for c in ('interrupted', 'late', 'missed')])
        reminders = [x for x in self.mails() if x[0] == 'LEMBRETE']
        self.assertEqual(sorted(reminders), [('LEMBRETE', 'audit', '*', 'missed'),
                                             ('LEMBRETE', 'node-updates', '*', 'missed')])
        incident = self.read_state()['incidents']['node-updates|*|missed']
        self.assertEqual(incident['count'], 2)

    def test_signal_before_child_is_forwarded(self):
        """SIGTERM entregue na janela entre o handler e o Popen chega ao filho em vez de matar o wrapper."""
        real = subprocess.Popen
        def popen(*args, **kwargs):
            os.kill(os.getpid(), signal.SIGTERM)
            return real(*args, **kwargs)
        handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        for number, handler in handlers.items():
            self.addCleanup(signal.signal, number, handler)
        env = self.env(at(22, '10:15:30'), INVOCATION_ID='b' * 32)
        with patch.dict(os.environ, env, clear=True), patch.object(m.subprocess, 'Popen', popen):
            code = m.run('audit', [sys.executable, '-c', 'import time; time.sleep(60)'])
        self.assertEqual(code, 143)
        self.assertNotIn('end', self.read_state()['runs']['audit'][-1])

    def test_systemd_hooks_are_idempotent(self):
        invocation = 'a' * 32
        stopped = self.spawn(at(22, '10:15:30'), INVOCATION_ID=invocation)
        os.kill(stopped.pid, signal.SIGTERM)
        self.assertEqual(stopped.wait(timeout=10), 143)
        self.assertNotIn('end', self.read_state()['runs']['audit'][-1])
        hook = dict(INVOCATION_ID=invocation, SERVICE_RESULT='timeout', EXIT_CODE='killed', EXIT_STATUS='TERM')
        for _ in range(2):
            self.assertEqual(self.cli(at(22, '10:31:00'), 'stopped', 'audit', **hook).returncode, 0)
        self.assertEqual(self.cli(at(22, '10:31:05'), 'on-failure', 'project-delivery-audit').returncode, 0)
        self.assertEqual(self.mails(), [('ALERTA', 'audit', '*', 'timeout')])
        self.assertEqual(self.signals().count(('audit', 'fail')), 1)
        crashed = self.spawn(at(23, '09:15:30'), 'node-updates')
        os.killpg(crashed.pid, signal.SIGKILL)
        crashed.wait()
        self.cli(at(23, '09:16:00'), 'on-failure', 'project-node-updates.service')
        self.cli(at(23, '09:16:01'), 'on-failure', 'project-node-updates.service')
        self.assertEqual(self.mails()[-1], ('ALERTA', 'node-updates', '*', 'exception'))
        self.assertEqual(len(self.mails()), 2)
        self.assertEqual(self.cli(at(23, '09:17:00'), 'on-failure', 'other.service').returncode, 2)
        start_error = self.cli(at(24, '10:15:01'), 'stopped', 'audit', INVOCATION_ID='b' * 32,
                               SERVICE_RESULT='exit-code', EXIT_CODE='exited', EXIT_STATUS='1')
        self.assertEqual(start_error.returncode, 0)
        self.assertEqual(self.read_state()['incidents']['audit|*|exception']['count'], 1)

    def test_delivery_failure_retries_and_confirms(self):
        receiver = self.start_receiver(smtp_failures=1)
        self.write_config(receiver=receiver)
        self.assertEqual(self.wrap(at(22, '10:15:30'), stdout=DRIFT, code=1).returncode, 1)
        message, = self.read_state()['outbox']
        self.assertEqual((message['status'], message['attempts'], message['error']), ('pending', 1, 'SMTPDataError 451'))
        self.cli(at(22, '10:19:00'), 'check')
        self.assertEqual(self.mails(receiver), [])
        self.cli(at(22, '10:21:00'), 'check')
        message, = self.read_state()['outbox']
        self.assertEqual(message['status'], 'sent')
        self.assertIn('queued as', message['receipt'])
        delivered, = receiver.records('mail')
        self.assertEqual(delivered['message_id'], f"<{message['id']}@project-monitor>")
        closed = socket.socket()
        closed.bind(('127.0.0.1', 0))
        port = closed.getsockname()[1]
        closed.close()
        self.wrap(at(22, '10:30:00'), stdout=OK)
        self.assertEqual(self.mails(receiver)[-1], ('RECUPERADO', 'audit', 'o/a', 'drift'))
        self.write_config(alerts={'enabled': True, 'smtp': {'host': '127.0.0.1', 'port': port, 'to': 'ops@localhost'}})
        self.wrap(at(23, '10:15:30'), stdout=AUTH, code=1, stderr='HTTP 401: Bad credentials\n')
        codes = [self.cli(at(23, clock), 'check').returncode for clock in ('10:21:00', '10:31:00', '11:00:00')]
        self.assertEqual(codes, [0, 1, 1])
        pending = [x for x in self.read_state()['outbox'] if x['status'] == 'pending' and x['fields']['cause'] == 'auth']
        self.assertEqual([(x['attempts'], x['error']) for x in pending], [(4, 'ConnectionRefusedError')])
        self.write_config(receiver=receiver)
        self.assertEqual(self.cli(at(23, '11:45:00'), 'check').returncode, 0)
        self.assertIn(('ALERTA', 'audit', '*', 'auth'), self.mails(receiver))
        self.write_config(alerts={'enabled': True, 'smtp': {'host': '127.0.0.1', 'port': port, 'to': 'x@localhost'}})
        self.wrap(at(24, '10:15:30'), stderr=TRACEBACK, code=1)
        self.assertEqual(self.cli(at(31, '10:16:00'), 'check').returncode, 1)
        self.assertEqual([x['status'] for x in self.read_state()['outbox'] if x['fields']['kind'] == 'alert'
                          and x['fields']['cause'] == 'exception'], ['expired'])

    def test_channel_off_or_external_is_not_contacted(self):
        self.write_config(alerts={'enabled': False, 'smtp': {'host': '127.0.0.1', 'port': self.receiver.smtp_port,
                                                             'to': 'ops@localhost'}},
                          signal_options={'enabled': False, 'urls': {'audit': 'http://127.0.0.1:1/ping/audit'}})
        self.assertEqual(self.wrap(at(22, '10:15:30'), stdout=DRIFT, code=1).returncode, 1)
        self.assertEqual(self.read_state()['outbox'][0]['status'], 'disabled')
        self.write_config(alerts={'enabled': True, 'smtp': {'host': '192.0.2.1', 'port': 25, 'to': 'ops@localhost'}},
                          signal_options={'enabled': True, 'urls': {'audit': 'http://192.0.2.1/ping/audit'}})
        result = self.wrap(at(23, '10:15:30'), stderr=TRACEBACK, code=1)
        self.assertEqual(result.returncode, 1)
        self.assertIn('bloqueado', result.stderr)
        self.assertEqual(self.read_state()['outbox'][-1]['status'], 'blocked')
        self.assertEqual((self.mails(), self.signals()), ([], []))
        self.config.write_text('{not json')
        self.assertEqual(self.wrap(at(24, '10:15:30'), stdout=OK).returncode, 0)

    def test_outage_is_seen_by_the_receiver_deadline(self):
        with patch.dict(os.environ, PROJECT_MONITOR_UNITS=str(ROOT / 'systemd')):
            expected = {job: m.schedule(job, {}) for job in m.JOBS}
        self.assertEqual(expected, {'audit': [(7, 15, ZoneInfo('America/Sao_Paulo'))],
                                    'node-updates': [(6, 15, ZoneInfo('America/Sao_Paulo'))]})
        for job, now, out in [('node-updates', at(22, '09:15:30'), json.dumps({'o/a': {'status': 'current'}})),
                              ('audit', at(22, '10:15:30'), OK)]:
            self.receiver.clock = lambda now=now: m.parse(now)
            self.wrap(now, job, stdout=out)
        records = self.receiver.records()
        self.assertEqual(overdue(records, expected, m.parse(at(22, '10:46:00'))), [])
        self.assertEqual(overdue(records, expected, m.parse(at(23, '09:44:00'))), [])
        self.assertEqual(overdue(records, expected, m.parse(at(23, '10:46:00'))), ['audit', 'node-updates'])

    def test_structured_audit_codes_pending_and_unchecked_projects(self):
        def report(**rows):
            results = {name: {'status': 'failure' if failures else 'ok', 'pending': pending, 'warnings': [],
                              'failures': [{'code': c, 'severity': 'failure', 'reason': r, 'repo': name}
                                           for c, r in failures]} for name, (failures, pending) in rows.items()}
            return json.dumps({'pin': 'x', 'workflow': {}, 'generated': at(22, '00:00:00'), 'builds': [],
                               'projects': {n: [f['reason'] for f in v['failures']] for n, v in results.items()},
                               'results': results, 'summary': {}})
        reason = 'Workflow ausente ' + SECRETS[0]
        self.wrap(at(22, '10:15:30'), code=1, stdout=report(
            **{'o/a': ([('WF_MISSING', reason)], False), 'o/p': ([('CONTRACT_MISSING', reason)], True),
               'o/q': ([('FLEET_OPTION_INVALID', 'pending deve ser booleano')], True)}))
        self.assertEqual(self.mails(), [('ALERTA', 'audit', 'o/a', 'WF_MISSING'),
                                        ('ALERTA', 'audit', 'o/q', 'FLEET_OPTION_INVALID')])
        self.wrap(at(22, '11:00:00'), code=1, stderr='error connecting to api.github.com\n',
                  stdout=report(**{'o/a': ([('PROJECT_ERROR', GH)], False), 'o/q': ([], False)}))
        self.wrap(at(22, '11:30:00'), code=1, stdout=report(**{'o/a': ([('PROJECT_ERROR', GH)], False)}))
        self.assertEqual(self.mails()[2:], [('ALERTA', 'audit', '*', 'network'),
                                            ('RECUPERADO', 'audit', 'o/q', 'FLEET_OPTION_INVALID'),
                                            ('ALERTA', 'audit', 'o/a', 'PROJECT_ERROR'),
                                            ('RECUPERADO', 'audit', '*', 'network')])
        self.assertIn('audit|o/a|WF_MISSING', self.read_state()['incidents'])
        self.wrap(at(22, '12:00:00'), stdout=report(**{'o/a': ([], False)}))
        self.assertEqual(sorted(self.mails()[6:]), [('RECUPERADO', 'audit', 'o/a', 'PROJECT_ERROR'),
                                                   ('RECUPERADO', 'audit', 'o/a', 'WF_MISSING')])
        self.wrap(at(22, '09:15:30'), 'node-updates', code=1,
                  stdout=json.dumps({'o/n': {'status': 'error', 'reason': 'Unexpected changes'}}))
        self.wrap(at(22, '09:20:00'), 'node-updates', code=3, stdout=json.dumps(
            {'sources': 'unavailable', 'reason': '<urlopen error timed out>', 'projects': {'o/x': {'status': 'pending'}}}))
        self.assertIn('node-updates|o/n|error', self.read_state()['incidents'])
        self.wrap(at(22, '09:25:00'), 'node-updates', stdout=json.dumps({'o/n': {'status': 'current'}}))
        self.assertEqual(sorted(self.mails()[8:]), [('ALERTA', 'node-updates', '*', 'network'),
                                                   ('ALERTA', 'node-updates', 'o/n', 'error'),
                                                   ('RECUPERADO', 'node-updates', '*', 'network'),
                                                   ('RECUPERADO', 'node-updates', 'o/n', 'error')])
        config_error = self.wrap(at(23, '10:15:30'), code=2, stdout=json.dumps(
            {'error': {'code': 'CONFIG_INVALID', 'severity': 'failure', 'reason': SECRETS[0]}}))
        self.assertEqual((config_error.returncode, self.mails()[-1]), (2, ('ALERTA', 'audit', '*', 'config')))
        self.assert_clean()
        self.assertNotIn('Workflow ausente', (self.state / 'state.json').read_text() + self.receiver.log.read_text())

    def test_classify_adapts_to_reports(self):
        audit = {'pin': 'x', 'projects': {'o/a': ['x'], 'o/p': ['y'], 'https://u:p@h': [], 'o/f': {'findings': []}},
                 'builds': [], 'new_builds': [{'image': 'i'}]}
        report = m.classify(1, json.dumps(audit), '', frozenset({'o/p'}))
        self.assertEqual(report['causes'], {'o/a': {'drift'}, 'podman': {'drift'}})
        self.assertEqual(report['verified'], {'o/a', 'invalid', 'o/f', 'podman'})
        self.assertTrue(report['complete'])
        node = {'o/a': {'status': 'pending'}, 'o/b': {'status': 'error', 'reason': 'Unexpected changes'},
                'o/c': {'status': 'created', 'url': 'u'}}
        self.assertEqual(m.classify(1, json.dumps(node), '')['causes'], {'o/b': {'error'}})
        self.assertEqual(m.classify(1, json.dumps({'x': 'y'}), 'Could not resolve host')['causes'],
                         {'*': {'network'}})
        self.assertEqual(m.classify(0, '', '')['causes'], {})
        hung = m.classify(1, json.dumps({'projects': {'o/a': [GH]}}), 'error connecting to api.github.com')
        self.assertEqual((hung['causes'], hung['verified'], hung['complete']), ({'*': {'network'}}, set(), True))

    def test_units_wrap_the_base_commands(self):
        prefix = '/usr/bin/python3 -EsB %h/.local/share/project-monitor/monitor.py'
        for job, unit in m.JOBS.items():
            base = re.findall(r'^ExecStart=(.+)$', (ROOT / f'systemd/{unit}.service').read_text(), re.M)
            dropin = (ROOT / f'systemd/{unit}.service.d/project-monitor.conf').read_text()
            starts = re.findall(r'^ExecStart=(.*)$', dropin, re.M)
            self.assertEqual(starts[0], '')
            self.assertTrue(starts[1].startswith(f'{prefix} run {job} '))
            self.assertTrue(starts[1].endswith(' -- ' + base[-1]))
            self.assertIn(f'ExecStopPost=-{prefix} stopped {job}', dropin)
            self.assertIn('OnFailure=project-monitor-failure@%N.service', dropin)
        timer = (ROOT / 'systemd/project-monitor-check.timer').read_text()
        self.assertIn('OnCalendar=*:0/15', timer)
        installer = (ROOT / 'scripts/install-monitor.sh').read_text()
        for name in ['project-monitor-check.{service,timer}', 'project-monitor-failure@.service',
                     'examples/monitor.json', 'scripts/monitor.py']:
            self.assertIn(name, installer)
        example = json.loads((ROOT / 'examples/monitor.json').read_text())
        self.assertFalse(example['alerts']['enabled'] or example['signal']['enabled'])

    def test_dropin_command_lines_run_exactly(self):
        """ExecStart dos drop-ins em subprocess: --fleet é do monitor e o comando chega intacto."""
        home, runtime = self.tmp / 'home', self.tmp / 'run'
        fleet = home / '.config/project-delivery/fleet.json'
        fleet.parent.mkdir(parents=True)
        fleet.write_text(json.dumps({'projects': {'o/a': {}, 'o/wip': {'pending': True}}}))
        reports = {'audit': json.dumps({'pin': 'x', 'projects': {'o/a': [], 'o/wip': ['Sem delivery.json']},
                                        'builds': []}),
                   'node-updates': json.dumps({'o/a': {'status': 'current'},
                                               'o/wip': {'status': 'error', 'reason': 'Sem delivery.json'}})}
        echo = ('import json, os, sys; open(os.environ["ARGS_OUT"], "w").write(json.dumps(sys.argv[1:])); '
                'sys.stdout.write(os.environ["REPORT"])')
        for job, unit in m.JOBS.items():
            line, = re.findall(r'^ExecStart=(.+)$',
                               (ROOT / f'systemd/{unit}.service.d/project-monitor.conf').read_text(), re.M)
            tokens = shlex.split(line.replace('%h', str(home)).replace('%t', str(runtime)))
            cut = tokens.index('--')
            head, original = tokens[:cut], tokens[cut + 1:]
            self.assertEqual(head[3:], ['run', job, '--fleet', str(fleet)])
            moved = ['run', '--fleet', str(fleet), job]
            tricky = original + ['--', '--fleet', 'x', '-h']
            for index, (monitor_args, command) in enumerate([(head[3:], original), (moved, tricky)]):
                with self.subTest(job=job, form=index):
                    out = self.tmp / f'args-{job}-{index}.json'
                    argv = [sys.executable, *head[1:2], MONITOR, *monitor_args, '--',
                            sys.executable, '-c', echo, *command]
                    result = subprocess.run(argv, env=self.env(at(22, f'1{index}:15:30'), ARGS_OUT=str(out),
                                                               REPORT=reports[job]),
                                            capture_output=True, text=True, timeout=60)
                    self.assertEqual((result.returncode, result.stdout), (0, reports[job]), result.stderr)
                    self.assertEqual(json.loads(out.read_text()), command)
                    last = self.read_state()['runs'][job][-1]
                    self.assertEqual((last['exit'], last['complete'], last['causes']), (0, True, []))
        self.assertEqual(self.read_state()['incidents'], {})
        self.assertEqual(self.mails(), [])

    def test_run_without_command_is_refused(self):
        fleet = self.tmp / 'fleet.json'
        fleet.write_text(json.dumps({'projects': {}}))
        for args in (['run', 'audit', '--fleet', str(fleet)], ['run', 'audit', '--fleet', str(fleet), '--'],
                     ['run', '--fleet', str(fleet), 'node-updates', '--'], ['run', 'audit', 'true']):
            with self.subTest(args=args):
                result = self.cli(at(22, '10:15:30'), *args)
                self.assertEqual(result.returncode, 2)
                self.assertTrue('informe o comando' in result.stderr or 'unrecognized' in result.stderr,
                                result.stderr)
        self.assertFalse((self.state / 'state.json').exists())

    def test_corrupt_state_is_preserved_and_replaced(self):
        self.state.mkdir()
        (self.state / 'state.json').write_text('{broken')
        self.assertEqual(self.cli(at(22, '00:00:00'), 'check').returncode, 0)
        self.assertEqual(len(list(self.state.glob('state.corrupt-*.json'))), 1)
        self.assertEqual(self.read_state()['created'], at(22, '00:00:00'))
        self.assertEqual(oct(os.stat(self.state / 'state.json').st_mode & 0o777), '0o600')


if __name__ == '__main__':
    unittest.main()
