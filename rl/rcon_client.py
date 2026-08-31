"""Minimal Source Engine RCON client (Valve RCON protocol)."""
import socket
import struct

SERVERDATA_AUTH = 3
SERVERDATA_AUTH_RESPONSE = 2
SERVERDATA_EXECCOMMAND = 2
SERVERDATA_RESPONSE_VALUE = 0


def _send_packet(sock, pkt_id, pkt_type, body):
    payload = struct.pack("<ii", pkt_id, pkt_type) + body.encode("utf-8") + b"\x00\x00"
    sock.sendall(struct.pack("<i", len(payload)) + payload)


def _recv_packet(sock):
    size_data = _recv_exact(sock, 4)
    size = struct.unpack("<i", size_data)[0]
    data = _recv_exact(sock, size)
    pkt_id, pkt_type = struct.unpack("<ii", data[:8])
    body = data[8:-2].decode("utf-8", errors="replace")
    return pkt_id, pkt_type, body


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("RCON connection closed unexpectedly")
        buf += chunk
    return buf


class RconClient:
    def __init__(self, host, port, password, timeout=5.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        _send_packet(self.sock, 1, SERVERDATA_AUTH, password)
        # Server may send an empty SERVERDATA_RESPONSE_VALUE before the auth response.
        pkt_id, pkt_type, _ = _recv_packet(self.sock)
        if pkt_type == SERVERDATA_RESPONSE_VALUE:
            pkt_id, pkt_type, _ = _recv_packet(self.sock)
        if pkt_id == -1:
            raise PermissionError("RCON auth failed (wrong password)")

    def command(self, cmd, wait=0.3):
        _send_packet(self.sock, 2, SERVERDATA_EXECCOMMAND, cmd)
        # Send a trailing empty exec command; the server echoes it back once
        # the real response is fully drained, letting us know when to stop.
        _send_packet(self.sock, 3, SERVERDATA_EXECCOMMAND, "")
        parts = []
        while True:
            pkt_id, pkt_type, body = _recv_packet(self.sock)
            if pkt_id == 3:
                break
            parts.append(body)
        return "".join(parts)

    def close(self):
        self.sock.close()


if __name__ == "__main__":
    import sys

    host, port, password, cmd = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
    client = RconClient(host, port, password)
    print(client.command(cmd))
    client.close()
