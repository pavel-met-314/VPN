import socket
import socketserver
import threading


def read_exact(sock, count):
    data = b''
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise EOFError()
        data += chunk
    return data


def request_headers(sock):
    data = b''
    while b'\r\n\r\n' not in data:
        data += read_exact(sock, 1)
        if len(data) > 8192:
            raise ValueError('header limit')
    return data


class Origin(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        headers = request_headers(self.request)
        body = b'PROXY' if b'X-Family-QA-Proxy: yes' in headers else b'DIRECT'
        self.request.sendall(b'HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: ' +
                             str(len(body)).encode() + b'\r\n\r\n' + body)


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        client = self.request
        client.settimeout(10)
        version, count = read_exact(client, 2)
        assert version == 5 and 0 in read_exact(client, count)
        client.sendall(b'\x05\x00')
        version, command, _, kind = read_exact(client, 4)
        if version != 5 or command != 1:
            client.sendall(b'\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00')
            return
        if kind == 1:
            read_exact(client, 4)
        elif kind == 3:
            read_exact(client, read_exact(client, 1)[0])
        elif kind == 4:
            read_exact(client, 16)
        else:
            return
        port = int.from_bytes(read_exact(client, 2), 'big')
        if port != 38080:  # Refuse background app traffic rather than forwarding externally.
            client.sendall(b'\x05\x02\x00\x01\x00\x00\x00\x00\x00\x00')
            return
        with socket.create_connection(('127.0.0.1', 38080), timeout=10) as upstream:
            client.sendall(b'\x05\x00\x00\x01\x7f\x00\x00\x01\x94\xc0')
            headers = request_headers(client)
            upstream.sendall(headers[:-2] + b'X-Family-QA-Proxy: yes\r\n\r\n')
            while True:
                data = upstream.recv(8192)
                if not data:
                    break
                client.sendall(data)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


origin = Server(('127.0.0.1', 38080), Origin)
relay = Server(('127.0.0.1', 38081), Relay)
threading.Thread(target=origin.serve_forever, daemon=True).start()
print('QA origin and marking relay ready on loopback', flush=True)
try:
    relay.serve_forever()
except KeyboardInterrupt:
    pass
finally:
    relay.server_close()
    origin.shutdown()
    origin.server_close()
