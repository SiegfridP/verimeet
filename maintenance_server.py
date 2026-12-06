"""Temporary standalone HTTP server for VeriMeet maintenance deployments."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os


class MaintenanceHandler(BaseHTTPRequestHandler):
    def __getattr__(self, name):
        # BaseHTTPRequestHandler dispatches methods through do_<method>.
        if name.startswith('do_'):
            return self.respond
        raise AttributeError(name)

    def respond(self):
        if self.path.partition('?')[0] == '/healthz/':
            status, body = 200, b'OK\n'
        else:
            status, body = 503, b'VeriMeet is temporarily unavailable for maintenance.\n'

        self.send_response(status)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def log_message(self, format, *args):
        # Keep request paths and client addresses out of maintenance logs.
        pass


if __name__ == '__main__':
    port = int(os.environ.get('PORT', '10000'))
    with ThreadingHTTPServer(('0.0.0.0', port), MaintenanceHandler) as server:
        print(f'VeriMeet maintenance server listening on 0.0.0.0:{server.server_port}', flush=True)
        server.serve_forever()
