"""Isolated stand-in for the external monitor and the mail provider, bound to loopback only.

HTTP accepts the run signals (/ping/<job>[/start|/fail]?rid=...) and SMTP accepts alerts. Each
event is appended to a JSON Lines log. Failures can be injected to rehearse retries, and
`overdue` evaluates the dead man's switch an external provider would run when the VPS is down.
"""
import argparse
import datetime as dt
import email
import email.policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import signal
import socketserver
import threading
import urllib.parse
import uuid

if __package__:
    from . import monitor
else:
    import monitor


class Receiver:
    def __init__(self, log, host='127.0.0.1', http_port=0, smtp_port=0, http_failures=0, smtp_failures=0):
        if not ipaddress.ip_address(host).is_loopback:
            raise ValueError('The isolated receiver binds to loopback only')
        self.log = Path(log)
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.failures = {'http': http_failures, 'smtp': smtp_failures}
        self.lock = threading.Lock()
        self.clock = monitor.now
        receiver = self

        class Http(BaseHTTPRequestHandler):
            def do_POST(self):
                parts = urllib.parse.urlsplit(self.path)
                segments = parts.path.strip('/').split('/')
                if len(segments) not in (2, 3) or segments[0] != 'ping' or (
                        len(segments) == 3 and segments[2] not in ('start', 'fail')):
                    return self.answer(404)
                if receiver.inject('http'):
                    return self.answer(500)
                rid = urllib.parse.parse_qs(parts.query).get('rid', [''])[0]
                receiver.record({'type': 'signal', 'job': segments[1],
                                 'event': segments[2] if len(segments) == 3 else 'success', 'rid': rid})
                self.answer(200)
            do_GET = do_POST

            def answer(self, code):
                self.send_response(code)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'OK' if code == 200 else b'NO')

            def log_message(self, *args):
                pass

        class Smtp(socketserver.StreamRequestHandler):
            def reply(self, text):
                self.wfile.write(text.encode() + b'\r\n')
                self.wfile.flush()

            def handle(self):
                self.reply('220 receiver ESMTP')
                envelope = {'from': '', 'to': []}
                while line := self.rfile.readline(4096):
                    command = line.decode('utf-8', 'replace').strip()
                    verb = command[:4].upper()
                    if verb in ('EHLO', 'HELO'):
                        self.reply('250 receiver')
                    elif verb == 'MAIL':
                        envelope = {'from': command.partition(':')[2].strip(' <>'), 'to': []}
                        self.reply('250 OK')
                    elif verb == 'RCPT':
                        envelope['to'].append(command.partition(':')[2].strip(' <>'))
                        self.reply('250 OK')
                    elif verb == 'DATA':
                        self.reply('354 End data with <CR><LF>.<CR><LF>')
                        lines = []
                        while (chunk := self.rfile.readline(65536)) not in (b'', b'.\r\n', b'.\n'):
                            lines.append(chunk[1:] if chunk.startswith(b'..') else chunk)
                        if receiver.inject('smtp'):
                            self.reply('451 4.3.0 injected failure')
                            continue
                        mail = email.message_from_bytes(b''.join(lines), policy=email.policy.default)
                        queued = uuid.uuid4().hex[:12]
                        receiver.record({'type': 'mail', 'from': envelope['from'], 'to': envelope['to'],
                                         'message_id': mail['Message-ID'], 'subject': mail['Subject'],
                                         'body': mail.get_content(), 'queued': queued})
                        self.reply('250 2.0.0 queued as ' + queued)
                    elif verb in ('RSET', 'NOOP'):
                        self.reply('250 OK')
                    elif verb == 'QUIT':
                        self.reply('221 bye')
                        return
                    else:
                        self.reply('502 not implemented')

        class Threaded(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.http = ThreadingHTTPServer((host, http_port), Http)
        self.smtp = Threaded((host, smtp_port), Smtp)
        self.http_port = self.http.server_address[1]
        self.smtp_port = self.smtp.server_address[1]
        self.threads = [threading.Thread(target=s.serve_forever, args=(0.05,), daemon=True)
                        for s in (self.http, self.smtp)]

    def inject(self, channel):
        with self.lock:
            if self.failures[channel] > 0:
                self.failures[channel] -= 1
                return True
        return False

    def record(self, event):
        event['at'] = monitor.iso(self.clock())
        with self.lock, self.log.open('a') as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + '\n')

    def records(self, kind=None):
        if not self.log.exists():
            return []
        rows = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [r for r in rows if kind is None or r['type'] == kind]

    def start(self):
        for thread in self.threads:
            thread.start()
        return self

    def stop(self):
        for server in (self.http, self.smtp):
            server.shutdown()
            server.server_close()


def overdue(records, expected, at, grace=dt.timedelta(minutes=monitor.TOLERANCE)):
    """Jobs whose last scheduled time plus grace passed without a success signal."""
    late = []
    for job, times in sorted(expected.items()):
        slot = monitor.last_slot(times, at)
        if slot is None or at < slot + grace:
            continue
        if not any(r['type'] == 'signal' and r['job'] == job and r['event'] == 'success'
                   and monitor.parse(r['at']) >= slot for r in records):
            late.append(job)
    return late


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--log', type=Path, default=Path.home() / 'tmp/project-monitor-receiver/receiver.jsonl')
    parser.add_argument('--http-port', type=int, default=8025)
    parser.add_argument('--smtp-port', type=int, default=2525)
    parser.add_argument('--http-failures', type=int, default=0)
    parser.add_argument('--smtp-failures', type=int, default=0)
    args = parser.parse_args(argv)
    receiver = Receiver(args.log, http_port=args.http_port, smtp_port=args.smtp_port,
                        http_failures=args.http_failures, smtp_failures=args.smtp_failures).start()
    print(json.dumps({'http': receiver.http_port, 'smtp': receiver.smtp_port, 'log': str(args.log),
                      'pid': os.getpid()}), flush=True)
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    stop.wait()
    receiver.stop()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
