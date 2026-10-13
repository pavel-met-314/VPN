"""Bounded loopback TLS source for an explicitly approved synthetic pilot."""
import argparse
import http.server
import json
import os
import signal
import ssl
import threading
import time
from pathlib import Path


class Budget:
    def __init__(self, size: int = 8*1024*1024, rate: int = 256*1024):
        self.size, self.rate = size, rate
        self.requests, self.sent = 0, 0
        self.lock = threading.Lock()


def handler(budget: Budget):
    class Source(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def do_GET(self):
            if self.path != '/bounded':
                self.send_error(404)
                return
            with budget.lock:
                if budget.requests >= 2:
                    allowed = False
                else:
                    budget.requests += 1
                    allowed = True
            if not allowed:
                self.send_error(429)
                return
            self.send_response(200)
            self.send_header('Content-Length',str(budget.size))
            self.end_headers()
            started, sent = time.monotonic(), 0
            try:
                while sent < budget.size:
                    chunk = min(8192,budget.size-sent)
                    # Pace at the producer; curl rate limits cannot ensure this.
                    remaining = started+(sent+chunk)/budget.rate-time.monotonic()
                    if remaining > 0:
                        time.sleep(remaining)
                    self.wfile.write(b'x'*chunk)
                    self.wfile.flush()
                    sent += chunk
                    with budget.lock:
                        budget.sent += chunk
            except (BrokenPipeError,ConnectionResetError,ssl.SSLError):
                pass

        def log_message(self,*_):
            pass
    return Source


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--directory',type=Path,required=True)
    parser.add_argument('--port',type=int,default=0,help='Prevalidated loopback port; zero selects one')
    args=parser.parse_args()
    if args.port != 0 and not 1024 <= args.port <= 65535:
        raise ValueError('INVALID_SOURCE_PORT')
    directory=args.directory.resolve()
    if not directory.is_dir() or directory.stat().st_mode & 0o077:
        raise ValueError('PRIVATE_DIRECTORY_REQUIRED')
    for name in ('localhost.crt','localhost.key','source-ready.json','source-result.json'):
        if (directory/name).is_symlink():
            raise ValueError('SYMLINK_REJECTED')
    if (directory/'source-ready.json').exists() or (directory/'source-result.json').exists():
        raise ValueError('NEW_SOURCE_DIRECTORY_REQUIRED')
    os.umask(0o077)
    budget=Budget()
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version=ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(directory/'localhost.crt',directory/'localhost.key')
    class TLSHTTPServer(http.server.ThreadingHTTPServer):
        daemon_threads=True

        def get_request(self):
            connection,address=self.socket.accept()
            connection.settimeout(5)
            try:
                return context.wrap_socket(connection,server_side=True),address
            except BaseException:
                connection.close()
                raise
    server=TLSHTTPServer(('127.0.0.1',args.port),handler(budget))
    stopping=threading.Event()
    signal.signal(signal.SIGTERM,lambda *_:stopping.set())
    signal.signal(signal.SIGINT,lambda *_:stopping.set())
    thread=threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    (directory/'source-ready.json').write_text(json.dumps(
        {'listen':'127.0.0.1','port':server.server_address[1],'pid':os.getpid(),
         'size_per_request':budget.size,'max_requests':2,'rate_per_request':budget.rate,
         'duration':180}))
    print('CONTROLLED_LOOPBACK_SOURCE_READY',flush=True)
    try:
        stopping.wait(180)
    finally:
        server.shutdown();server.server_close();thread.join(timeout=3)
        with budget.lock:
            result={'requests':budget.requests,'sent_bytes':budget.sent,'stopped':True}
        (directory/'source-result.json').write_text(json.dumps(result))
        print(json.dumps(result),flush=True)


if __name__=='__main__':
    try:
        main()
    except Exception as error:
        print('CONTROLLED_SOURCE_STOPPED: '+type(error).__name__,flush=True)
        raise SystemExit(1)
