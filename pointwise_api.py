"""Run both lecture services for the local API runtime."""

import argparse
import signal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from air.http import AirHandler, serve_air
from edition.http import serve_editing
from service_support import encode


class RuntimeAirHandler(AirHandler):
    def do_GET(self):
        route, _ = self.route()
        if route == ('healthz',):
            self.respond(lambda db: {'ready': db.execute('SELECT 1').fetchone()[0] == 1})
        else:
            super().do_GET()


def interrupt(signum, frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description='Run the two local lecture services')
    parser.add_argument('--host', choices=['127.0.0.1'], default='127.0.0.1')
    parser.add_argument('--port', type=int, default=0)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    with TemporaryDirectory(prefix='lecture-runtime-') as scratch:
        root = Path(scratch)
        with serve_editing(root / 'editing.db') as editing:
            editing_url = f'http://{args.host}:{editing.server_port}'
            with serve_air(root / 'air.db', editing_url, args.port) as air:
                air.RequestHandlerClass = RuntimeAirHandler
                worker = Thread(target=editing.serve_forever, daemon=True)
                worker.start()
                try:
                    print(encode({'air': f'http://{args.host}:{air.server_port}',
                                  'editing': editing_url}), flush=True)
                    air.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    editing.shutdown()
                    worker.join()


if __name__ == '__main__':
    main()
