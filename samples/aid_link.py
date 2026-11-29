"""Loopback fixture for losing an editor response on either side of a write."""

from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread
from urllib.parse import urlsplit


class EditingCut:
    def __init__(self):
        self.lock = Lock()
        self.next_write = None
        self.blocked = False
        self.hit = None

    def arm(self, mode, path):
        if mode not in ('before', 'after') or not path.startswith('/'):
            raise ValueError('expected before/after and an editor request path')
        with self.lock:
            self.next_write = (mode, path)
            self.blocked = False
            self.hit = None

    def classify(self, method, path):
        with self.lock:
            if self.blocked:
                return 'blocked'
            if method != 'POST' or self.next_write is None:
                return None
            mode, selected = self.next_write
            if urlsplit(path).path != selected:
                return None
            self.next_write = None
            self.blocked = True
            return mode

    def record(self, mode, status):
        with self.lock:
            self.hit = (mode, status)

    def restore(self):
        with self.lock:
            self.next_write = None
            self.blocked = False


class Relay(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def relay(self):
        cut = self.server.cut
        mode = cut.classify(self.command, self.path)
        if mode == 'before':
            cut.record(mode, None)
        if mode in ('before', 'blocked'):
            self.close_connection = True
            return
        body = None
        if self.command == 'POST':
            body = self.rfile.read(int(self.headers['Content-Length']))
        connection = HTTPConnection('127.0.0.1', self.server.upstream_port, timeout=5)
        try:
            headers = {'Content-Type': 'application/json'} if body is not None else {}
            connection.request(self.command, self.path, body=body, headers=headers)
            upstream = connection.getresponse()
            payload = upstream.read()
            if mode == 'after':
                cut.record(mode, upstream.status)
                self.close_connection = True
                return
            self.send_response(upstream.status)
            self.send_header('Content-Type', upstream.getheader('Content-Type', 'application/json'))
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        finally:
            connection.close()

    do_GET = relay
    do_POST = relay


@contextmanager
def editing_link(upstream_port):
    with ThreadingHTTPServer(('127.0.0.1', 0), Relay) as relay:
        relay.upstream_port = upstream_port
        relay.cut = EditingCut()
        worker = Thread(target=relay.serve_forever, daemon=True)
        worker.start()
        try:
            yield f'http://127.0.0.1:{relay.server_port}', relay.cut
        finally:
            relay.shutdown()
            worker.join()
