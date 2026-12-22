"""Health layer around the delivery routines, external to audit.py and node_updates.py.

Records the start and end of each run, separates execution health from findings, detects
late or missed runs and queues deduplicated alerts. Messages carry only known fields: never
stderr, environment, findings text or URLs. Delivery stays off unless monitor.json enables it,
and non-loopback destinations also need "external": true.
"""
import argparse
import contextlib
import datetime as dt
import email.message
import email.policy
import email.utils
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import smtplib
import socket
import ssl
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
import uuid
from zoneinfo import ZoneInfo

JOBS = {'audit': 'project-delivery-audit', 'node-updates': 'project-node-updates'}
SHARED = {'auth', 'network'}
UNCHECKED = SHARED | {'PROJECT_ERROR', 'CI_QUERY_FAILED', 'error'}
RUN = {'exception', 'config', 'timeout', 'terminated', 'interrupted', 'missed', 'late'}
FIELDS = ('kind', 'host', 'service', 'project', 'cause', 'first_seen', 'last_seen', 'count', 'run')
LABELS = {'alert': 'ALERTA', 'reminder': 'LEMBRETE', 'recovery': 'RECUPERADO'}
AUTH = re.compile(r'HTTP 401|Bad credentials|authentication (?:failed|required)|requires authentication'
                  r'|not logged in|gh auth login|token (?:has )?(?:expired|been revoked|is invalid)', re.I)
NETWORK = re.compile(r'Could not resolve|name resolution|Name or service not known|Network is unreachable'
                     r'|No route to host|Connection (?:refused|reset|timed out|aborted)|timed out'
                     r'|TimeoutExpired|urlopen error|TLS handshake|EOF occurred|error connecting to'
                     r'|HTTP (?:5\d\d|429)|rate limit|Service Unavailable|Bad Gateway', re.I)
UNCERTAIN = re.compile(r"returned non-zero exit status|Command '\[")
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,99}')
CODE = re.compile(r'[A-Z][A-Z0-9_]{1,63}')
META = {'pin', 'builds', 'new_builds', 'sources', 'inventory', 'reason', 'projects', 'results',
        'workflow', 'generated', 'summary', 'error'}
DEFAULTS = {'alerts': {'enabled': False, 'external': False}, 'signal': {'enabled': False, 'external': False},
            'jobs': {}, 'reminder_hours': 24}
TOLERANCE = 30
SKEW = dt.timedelta(minutes=1)
RETRY = dt.timedelta(minutes=5)
MAX_RETRY = dt.timedelta(hours=6)
EXPIRY = dt.timedelta(days=7)
TIMEOUT = 10
KEEP_RUNS = 60
KEEP_SENT = 100
FLUSH_LIMIT = 5
STDOUT_LIMIT = 64 << 20
STDERR_TAIL = 64 << 10


def warn(text):
    print('project-monitor: ' + text, file=sys.stderr, flush=True)


def parse(value):
    moment = dt.datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError('Timestamp without timezone')
    return moment.astimezone(dt.timezone.utc)


def iso(moment):
    return moment.astimezone(dt.timezone.utc).isoformat(timespec='seconds')


def now():
    value = os.environ.get('PROJECT_MONITOR_NOW')
    return parse(value) if value else dt.datetime.now(dt.timezone.utc)


def home_path(variable, default):
    return Path(os.environ.get(variable) or Path.home() / default)


def boot_id():
    try:
        return os.environ.get('PROJECT_MONITOR_BOOT') or Path(
            '/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        return 'unknown'


def safe(value, default='invalid'):
    return value if isinstance(value, str) and NAME.fullmatch(value) else default


HOST = safe(socket.gethostname(), 'host')


def config():
    cfg = json.loads(json.dumps(DEFAULTS))
    path = home_path('PROJECT_MONITOR_CONFIG', '.config/project-delivery/monitor.json')
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return cfg
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        warn('configuração ilegível, entrega desativada')
        return cfg
    for section in ('alerts', 'signal', 'jobs'):
        if isinstance(data.get(section), dict):
            cfg[section].update(data[section])
    hours = data.get('reminder_hours')
    if isinstance(hours, (int, float)) and not isinstance(hours, bool) and hours > 0:
        cfg['reminder_hours'] = hours
    return cfg


def blank(at):
    return {'version': 1, 'created': iso(at), 'runs': {}, 'incidents': {}, 'outbox': []}


@contextlib.contextmanager
def store(at):
    """Serialize access and replace state.json atomically; nothing is written on error."""
    root = home_path('PROJECT_MONITOR_STATE', '.local/state/project-monitor')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / 'state.json'
    with open(root / 'state.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            state = json.loads(path.read_text())
        except FileNotFoundError:
            state = blank(at)
        except ValueError:
            path.replace(root / f'state.corrupt-{int(at.timestamp())}.json')
            warn('estado ilegível preservado à parte, novo estado iniciado')
            state = blank(at)
        yield state
        temp = root / f'.state.{os.getpid()}.tmp'
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as handle:
            json.dump(state, handle, indent=1, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        folder = os.open(root, os.O_DIRECTORY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


def read_state():
    path = home_path('PROJECT_MONITOR_STATE', '.local/state/project-monitor') / 'state.json'
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return blank(now())


def run_identity():
    try:
        return str(uuid.UUID(hex=os.environ.get('INVOCATION_ID', '')))
    except ValueError:
        return str(uuid.uuid4())


def key(job, project, cause):
    return f'{job}|{project}|{cause}'


def enqueue(state, at, kind, incident, run=None):
    fields = {'kind': kind, 'host': HOST, 'service': incident['service'],
              'project': incident['project'], 'cause': incident['cause'],
              'first_seen': incident['first'], 'last_seen': incident['last'],
              'count': incident['count'], 'run': run or incident.get('run')}
    state['outbox'].append({'id': str(uuid.uuid4()), 'created': iso(at), 'next': iso(at),
                            'attempts': 0, 'status': 'pending', 'fields': fields})


def raise_incident(state, at, job, project, cause, run=None, slot=None):
    incidents = state['incidents']
    incident = incidents.get(key(job, project, cause))
    if incident is None:
        incidents[key(job, project, cause)] = incident = {
            'service': job, 'project': project, 'cause': cause, 'first': iso(at), 'last': iso(at),
            'count': 1, 'notified': iso(at), 'run': run, 'slot': slot}
        enqueue(state, at, 'alert', incident)
        return
    if slot is None or incident.get('slot') != slot:
        incident['count'] += 1
        incident['slot'] = slot
    incident['last'] = iso(at)
    incident['run'] = run or incident.get('run')


def recover(state, at, name, run, notify=True):
    incident = state['incidents'].pop(name)
    incident['last'] = iso(at)
    if notify:
        enqueue(state, at, 'recovery', incident, run)


def remind(state, at, hours):
    for incident in state['incidents'].values():
        if at - parse(incident['notified']) >= dt.timedelta(hours=hours):
            incident['notified'] = iso(at)
            enqueue(state, at, 'reminder', incident)


def cause_of(text, hint, default):
    if AUTH.search(text):
        return 'auth'
    if NETWORK.search(text):
        return 'network'
    if hint and UNCERTAIN.search(text):
        return hint
    return default


def empty_report():
    return {'complete': False, 'causes': {}, 'verified': set(), 'seen': set()}


def code_of(item):
    code = item.get('code') if isinstance(item, dict) else None
    return code if isinstance(code, str) and CODE.fullmatch(code) else 'drift'


def row_causes(value, hint):
    """Causes of one project row, or None when it is pending or not a project row."""
    if isinstance(value, dict) and isinstance(value.get('failures'), list):
        failures = [f for f in value['failures'] if isinstance(f, dict)]
        if value.get('pending') is True:
            failures = [f for f in failures if f.get('code') == 'FLEET_OPTION_INVALID']
            if not failures:
                return None
        return {cause_of(str(f.get('reason', '')), hint, code_of(f)) for f in failures}
    if isinstance(value, dict) and isinstance(value.get('findings', value.get('issues')), list):
        value = value.get('findings', value.get('issues'))
    if isinstance(value, list):
        return {cause_of(str(item), hint, 'drift') for item in value}
    if not isinstance(value, dict) or value.get('status') == 'pending':
        return None
    if value.get('status') == 'error':
        return {cause_of(str(value.get('reason', '')), hint, 'error')}
    return set()


def classify(code, out, err, pending=frozenset()):
    """Adapt to the JSON in use and keep only stable codes, never the raw reason.

    audit: results[repo] with failures[].code and pending, or the older projects[repo] lists;
    node_updates: {repo: {status, reason}} plus the global inventory and sources failures.
    Auth and network failures collapse into one incident per service ('*'). They and query
    errors leave the project unverified, so nothing recovers on a run that could not check it."""
    hint = 'auth' if AUTH.search(err) else 'network' if NETWORK.search(err) else None
    report = empty_report()

    def add(project, cause):
        report['causes'].setdefault(project, set()).add(cause)
    try:
        data = json.loads(out) if out.strip() else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        if code:
            add('*', hint or 'exception')
        report['complete'] = not code
        return report
    if isinstance(data.get('error'), dict):
        add('*', 'config' if data['error'].get('code') == 'CONFIG_INVALID' else 'exception')
        return report
    if data.get('inventory') not in (None, 'ok'):
        add('*', 'config')
        return report
    sources = data.get('sources') not in (None, 'ok')
    if sources:
        add('*', cause_of(str(data.get('reason', '')), hint, 'error'))
    for field in ('results', 'projects'):
        if isinstance(data.get(field), dict):
            rows = data[field]
            break
    else:
        rows = {k: v for k, v in data.items() if k not in META}
    for name, value in rows.items():
        causes = None if name in pending else row_causes(value, hint)
        if causes is None:
            continue
        project = safe(name)
        report['seen'].add(project)
        for cause in causes & SHARED:
            add('*', cause)
        for cause in causes - SHARED:
            add(project, cause)
        if not causes & UNCHECKED:
            report['verified'].add(project)
    builds = data.get('new_builds')
    if isinstance(builds, list):
        report['seen'].add('podman')
        report['verified'].add('podman')
        if builds:
            add('podman', 'drift')
    if code and not report['causes']:
        add('*', hint or 'exception')
    report['complete'] = not sources and not report['causes'].get('*', set()) & RUN
    return report


def healthy(report):
    return report['complete'] and not report['causes'].get('*', set()) & (SHARED | RUN)


def find_run(state, job, run_id):
    return next((r for r in state['runs'].get(job, []) if r['id'] == run_id), None)


def settle(state, at, job, run_id, code, report):
    """Close a run once: raise its causes, recover what a complete report proves fixed."""
    run = find_run(state, job, run_id)
    if run is None:
        run = {'id': run_id, 'start': iso(at)}
        state['runs'].setdefault(job, []).append(run)
        del state['runs'][job][:-KEEP_RUNS]
    if 'end' in run:
        return False
    found = {key(job, p, c) for p, causes in report['causes'].items() for c in causes}
    run.update(end=iso(at), exit=code, complete=report['complete'], causes=sorted(found))
    for project, causes in sorted(report['causes'].items()):
        for cause in sorted(causes):
            raise_incident(state, at, job, project, cause, run_id)
    if report['complete']:
        for name, incident in list(state['incidents'].items()):
            if incident['service'] != job or name in found:
                continue
            if incident['project'] == '*' or incident['project'] in report['verified']:
                recover(state, at, name, run_id)
            elif incident['project'] not in report['seen']:
                recover(state, at, name, run_id, notify=False)
    return True


def destination(host, external):
    if not isinstance(host, str) or not host:
        return False
    if external is True or host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def subject(fields):
    return '[project-monitor] {} {} {} {}'.format(
        LABELS[fields['kind']], fields['service'], fields['project'], fields['cause'])


def body(fields):
    lines = [f'{name}: {fields[name]}' for name in FIELDS if fields.get(name) is not None]
    unit = JOBS.get(fields['service'], 'project-monitor-check')
    return '\n'.join(lines + ['', f'Consulte journalctl --user -u {unit}.service e make monitor-status.', ''])


def deliver(options, message):
    """Send by SMTP and return the server's acceptance as the delivery confirmation."""
    fields = message['fields']
    sender = options.get('from') or 'project-monitor@localhost'
    recipients = [options['to']] if isinstance(options.get('to'), str) else list(options.get('to') or [])
    if not recipients:
        raise ValueError('No recipients')
    mail = email.message.EmailMessage()
    mail['From'] = sender
    mail['To'] = ', '.join(recipients)
    mail['Subject'] = subject(fields)
    mail['Date'] = email.utils.format_datetime(parse(message['created']))
    mail['Message-ID'] = f"<{message['id']}@project-monitor>"
    mail.set_content(body(fields))
    security = options.get('security', 'none')
    port = int(options.get('port') or (465 if security == 'ssl' else 25))
    context = ssl.create_default_context()
    if security == 'ssl':
        client = smtplib.SMTP_SSL(options['host'], port, timeout=TIMEOUT, context=context)
    else:
        client = smtplib.SMTP(options['host'], port, timeout=TIMEOUT)
    with client:
        if security == 'starttls':
            client.starttls(context=context)
        if options.get('username'):
            secret = Path(options['password_file']).expanduser().read_text().strip()
            client.login(options['username'], secret)
        client.ehlo_or_helo_if_needed()
        code, _ = client.mail(sender)
        if code != 250:
            raise smtplib.SMTPSenderRefused(code, b'', sender)
        for recipient in recipients:
            code, _ = client.rcpt(recipient)
            if code not in (250, 251):
                raise smtplib.SMTPRecipientsRefused({recipient: (code, b'')})
        code, reply = client.data(mail.as_bytes(policy=email.policy.SMTP))
        if code != 250:
            raise smtplib.SMTPDataError(code, reply)
    return re.sub(r'[^\w .:<>@-]', '', f'{code} ' + reply.decode('utf-8', 'replace'))[:120]


def failure(error):
    code = getattr(error, 'smtp_code', None)
    return type(error).__name__ + (f' {code}' if isinstance(code, int) else '')


def flush(state, cfg, at):
    """Deliver due alerts with retries; return True when delivery keeps failing."""
    alerts = cfg['alerts']
    smtp = alerts.get('smtp') if isinstance(alerts.get('smtp'), dict) else {}
    attempted = 0
    troubled = False
    for message in state['outbox']:
        if message['status'] != 'pending' or parse(message['next']) > at:
            continue
        if alerts.get('enabled') is not True:
            message['status'] = 'disabled'
            continue
        if not destination(smtp.get('host'), alerts.get('external')):
            message['status'] = 'blocked'
            continue
        if attempted >= FLUSH_LIMIT:
            break
        attempted += 1
        message['attempts'] += 1
        try:
            receipt = deliver(smtp, message)
        except Exception as error:
            message['error'] = failure(error)
            if at - parse(message['created']) >= EXPIRY:
                message['status'] = 'expired'
                troubled = True
            else:
                message['next'] = iso(at + min(RETRY * 2 ** (message['attempts'] - 1), MAX_RETRY))
                troubled |= message['attempts'] >= 3
        else:
            message.update(status='sent', confirmed=iso(at), receipt=receipt)
            message.pop('error', None)
    done = [m['id'] for m in state['outbox'] if m['status'] != 'pending']
    dropped = set(done[:-KEEP_SENT])
    state['outbox'] = [m for m in state['outbox'] if m['id'] not in dropped]
    return troubled


def ping(cfg, job, event, run_id):
    """Tell the external monitor the routine ran (success), failed or started."""
    options = cfg['signal']
    url = (options.get('urls') or {}).get(job) if isinstance(options.get('urls'), dict) else None
    if options.get('enabled') is not True or not isinstance(url, str):
        return 'disabled'
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ('http', 'https') or not destination(parts.hostname, options.get('external')):
        warn(f'sinal {event} de {job} bloqueado pela configuração')
        return 'blocked'
    path = parts.path.rstrip('/') + {'start': '/start', 'success': '', 'fail': '/fail'}[event]
    query = '&'.join(filter(None, [parts.query, urllib.parse.urlencode({'rid': run_id})]))
    target = urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, ''))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(2):
        try:
            with opener.open(urllib.request.Request(target, data=b'', method='POST'), timeout=TIMEOUT) as reply:
                if 200 <= reply.status < 300:
                    return 'sent'
        except Exception:
            pass
    warn(f'sinal {event} de {job} não confirmado')
    return 'failed'


def guarded(action):
    try:
        action()
    except Exception as error:
        warn(f'registro indisponível ({type(error).__name__}), código de saída preservado')


def pending_projects(fleet):
    try:
        projects = json.loads(Path(fleet).read_text())['projects']
        return frozenset(n for n, o in projects.items() if isinstance(o, dict) and o.get('pending') is True)
    except Exception:
        return frozenset()


def tee(source, sink, keep, limit, tail):
    for chunk in iter(lambda: source.read1(65536), b''):
        with contextlib.suppress(OSError, ValueError):
            sink.write(chunk)
            sink.flush()
        if tail:
            keep += chunk
            del keep[:-limit]
        elif len(keep) < limit:
            keep += chunk


def begin(cfg, job, run_id):
    at = now()
    with store(at) as state:
        runs = state['runs'].setdefault(job, [])
        runs.append({'id': run_id, 'start': iso(at), 'pid': os.getpid(), 'boot': boot_id()})
        del runs[:-KEEP_RUNS]
    ping(cfg, job, 'start', run_id)


def conclude(cfg, job, run_id, code, report):
    at = now()
    with store(at) as state:
        changed = settle(state, at, job, run_id, code, report)
        remind(state, at, cfg['reminder_hours'])
        flush(state, cfg, at)
    if changed:
        ping(cfg, job, 'success' if healthy(report) else 'fail', run_id)


def run(job, command, fleet=None):
    """Run the routine, stream its output to the journal and return its exit code unchanged."""
    cfg = config()
    run_id = run_identity()
    managed = bool(os.environ.get('INVOCATION_ID'))
    guarded(lambda: begin(cfg, job, run_id))
    out, err, stopping = bytearray(), bytearray(), []
    started, early = [], []

    def forward(signum, frame):
        # Instalado antes do Popen: um sinal anterior ao filho fica em early e é repassado ao criá-lo.
        stopping.append(signum)
        if not started:
            early.append(signum)
            return
        with contextlib.suppress(ProcessLookupError):
            started[0].send_signal(signum)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, forward)
    try:
        child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as error:
        warn(f'{job} não iniciou ({type(error).__name__})')
        code = 127
    else:
        started.append(child)
        for signum in early:
            with contextlib.suppress(ProcessLookupError):
                child.send_signal(signum)
        threads = [threading.Thread(target=tee, args=(child.stdout, sys.stdout.buffer, out, STDOUT_LIMIT, False)),
                   threading.Thread(target=tee, args=(child.stderr, sys.stderr.buffer, err, STDERR_TAIL, True))]
        for thread in threads:
            thread.start()
        code = child.wait()
        for thread in threads:
            thread.join()
        child.stdout.close()
        child.stderr.close()
        code = 128 - code if code < 0 else code
    if stopping and managed:
        return code
    report = classify(code, out.decode('utf-8', 'replace'), err.decode('utf-8', 'replace'),
                      pending_projects(fleet) if fleet else frozenset())
    if stopping:
        report['causes'].setdefault('*', set()).add('terminated')
        report['complete'] = False
    guarded(lambda: conclude(cfg, job, run_id, code, report))
    return code


def failed_report(cause):
    report = empty_report()
    report['causes']['*'] = {cause}
    return report


def stopped(job):
    """ExecStopPost: record what systemd saw when the wrapper could not (timeout, kill, start error)."""
    result = os.environ.get('SERVICE_RESULT', '')
    kind = os.environ.get('EXIT_CODE', '')
    status = os.environ.get('EXIT_STATUS', '')
    if result == 'timeout':
        cause = 'timeout'
    elif result in ('signal', 'core-dump', 'watchdog', 'oom-kill') or kind in ('killed', 'dumped') or (
            status in ('130', '137', '143', 'TERM', 'KILL', 'INT')):
        cause = 'terminated'
    else:
        cause = 'exception'
    code = int(status) if status.isdigit() else None
    cfg = config()
    run_id = run_identity()
    at = now()
    with store(at) as state:
        run_record = find_run(state, job, run_id)
        changed = False
        if run_record is None or 'end' not in run_record:
            changed = settle(state, at, job, run_id, code, failed_report(cause))
        flush(state, cfg, at)
    if changed:
        ping(cfg, job, 'fail', run_id)
    return 0


def on_failure(unit):
    """OnFailure= fallback: close the latest open run of the failed unit."""
    name = unit.removesuffix('.service')
    job = next((j for j, u in JOBS.items() if u == name), None)
    if job is None:
        warn('unidade desconhecida para o monitor')
        return 2
    cfg = config()
    at = now()
    changed = False
    with store(at) as state:
        runs = state['runs'].get(job) or []
        if runs and 'end' not in runs[-1]:
            run_id = runs[-1]['id']
            changed = settle(state, at, job, run_id, None, failed_report('exception'))
        flush(state, cfg, at)
    if changed:
        ping(cfg, job, 'fail', run_id)
    return 0


def local_zone():
    try:
        with open('/etc/localtime', 'rb') as handle:
            return ZoneInfo.from_file(handle, 'localtime')
    except OSError:
        return dt.timezone.utc


def schedule(job, options):
    """Daily times from monitor.json or from the installed timer's OnCalendar=HH:MM[:SS] [zone]."""
    if options.get('schedule'):
        zone = ZoneInfo(options.get('timezone', 'UTC'))
        times = options['schedule'] if isinstance(options['schedule'], list) else [options['schedule']]
        return [(int(t.split(':')[0]), int(t.split(':')[1]), zone) for t in times]
    path = home_path('PROJECT_MONITOR_UNITS', '.config/systemd/user') / f'{JOBS[job]}.timer'
    try:
        specs = re.findall(r'^OnCalendar=(.+)$', path.read_text(), re.M)
    except OSError:
        return []
    found = []
    for spec in specs:
        match = re.fullmatch(r'(?:\*-\*-\*\s+)?(\d{1,2}):(\d{2})(?::\d{2})?(?:\s+(\S+))?', spec.strip())
        if not match:
            warn(f'OnCalendar não suportado em {path.name}, defina jobs.{job}.schedule')
            return []
        found.append((int(match[1]), int(match[2]), ZoneInfo(match[3]) if match[3] else local_zone()))
    return found


def last_slot(times, at):
    best = None
    for hour, minute, zone in times:
        local = at.astimezone(zone)
        for days in (0, 1, 2):
            day = local.date() - dt.timedelta(days=days)
            slot = dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone).astimezone(dt.timezone.utc)
            if slot <= at:
                best = max(best or slot, slot)
                break
    return best


def alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def tolerance(cfg, job):
    value = cfg['jobs'].get(job, {}).get('tolerance_minutes', TOLERANCE)
    return dt.timedelta(minutes=value if isinstance(value, (int, float)) and value > 0 else TOLERANCE)


def inspect_schedule(state, cfg, at, job, boot):
    times = schedule(job, cfg['jobs'].get(job, {}))
    if not times:
        return
    slot = last_slot(times, at)
    if slot is None or slot < parse(state['created']) or at < slot + tolerance(cfg, job):
        return
    runs = [r for r in state['runs'].get(job, []) if parse(r['start']) >= slot - SKEW]
    if any('end' in r for r in runs):
        return
    if runs:
        latest = runs[-1]
        cause = 'late' if latest.get('boot') == boot and alive(latest.get('pid')) else 'interrupted'
    else:
        cause = 'missed'
    raise_incident(state, at, job, '*', cause, runs[-1]['id'] if runs else None, slot=iso(slot))


def check():
    """Timer: late or missed runs, 24 h reminders and alert retries."""
    cfg = config()
    at = now()
    boot = boot_id()
    with store(at) as state:
        for job in JOBS:
            inspect_schedule(state, cfg, at, job, boot)
        remind(state, at, cfg['reminder_hours'])
        troubled = flush(state, cfg, at)
    ping(cfg, 'check', 'success', str(uuid.uuid4()))
    if troubled:
        warn('avisos sem confirmação de entrega, veja make monitor-status')
    return int(troubled)


def status():
    cfg = config()
    state = read_state()
    jobs = {}
    for job in JOBS:
        runs = state['runs'].get(job, [])
        done = [r for r in runs if 'end' in r]
        durations = sorted((parse(r['end']) - parse(r['start'])).total_seconds() for r in done)
        last = done[-1] if done else None
        jobs[job] = {
            'schedule': [f'{h:02d}:{m:02d} {z}' for h, m, z in schedule(job, cfg['jobs'].get(job, {}))],
            'tolerance_minutes': tolerance(cfg, job).total_seconds() / 60,
            'runs': len(runs), 'unfinished': len(runs) - len(done),
            'last': last and {k: last.get(k) for k in ('start', 'end', 'exit', 'complete', 'causes')},
            'duration_seconds': durations and {'p50': durations[len(durations) // 2], 'max': durations[-1],
                                               'samples': len(durations)}}
    counts = {}
    for message in state['outbox']:
        counts[message['status']] = counts.get(message['status'], 0) + 1
    print(json.dumps({
        'alerts_enabled': cfg['alerts'].get('enabled') is True,
        'signal_enabled': cfg['signal'].get('enabled') is True,
        'jobs': jobs,
        'incidents': [{k: i[k] for k in ('service', 'project', 'cause', 'first', 'last', 'count')}
                      for _, i in sorted(state['incidents'].items())],
        'outbox': counts}, indent=2, ensure_ascii=False))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    actions = parser.add_subparsers(dest='action', required=True)
    runner = actions.add_parser('run', help='executa a rotina e registra o resultado')
    runner.add_argument('job', choices=sorted(JOBS))
    runner.add_argument('--fleet', type=Path, help='inventário, para ignorar projetos pending')
    actions.add_parser('stopped', help='ExecStopPost da rotina').add_argument('job', choices=sorted(JOBS))
    actions.add_parser('on-failure', help='OnFailure= da rotina').add_argument('unit')
    actions.add_parser('check', help='execuções atrasadas ou ausentes e reenvio')
    actions.add_parser('status', help='estado para calibrar a tolerância')
    argv = list(sys.argv[1:] if argv is None else argv)
    command = []
    if argv[:1] == ['run'] and '--' in argv:
        # Tudo após o primeiro -- é o comando, repassado sem reinterpretação: run [--fleet F] JOB -- CMD...
        cut = argv.index('--')
        argv, command = argv[:cut], argv[cut + 1:]
    args = parser.parse_args(argv)
    if args.action == 'run':
        if not command:
            parser.error('informe o comando após --')
        return run(args.job, command, args.fleet)
    if args.action == 'stopped':
        return stopped(args.job)
    if args.action == 'on-failure':
        return on_failure(args.unit)
    return check() if args.action == 'check' else status()


if __name__ == '__main__':
    sys.exit(main())
