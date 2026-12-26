"""Minimal MQTT 3.1.1 client over TLS, for the EcoFlow app route only (appapi.py).

It does what ecoflow-mcp's paho client does on that route (mqtt.go, hub.go): CONNECT with a username and password,
SUBSCRIBE at QoS 1, PUBLISH at QoS 1 and wait for PUBACK, wait for a message on a topic, DISCONNECT. The certificate
and the host name are verified, with TLS 1.2 as the minimum (mqtt.go:33). Not implemented: keep-alive pings,
reconnects, QoS 2, wildcards. One Session is one connection and is used by one call.
"""
import json
import logging
import socket
import ssl
import struct
import time

log = logging.getLogger("boardctl.ecoflow.mqtt")

CONNECT, CONNACK, PUBLISH, PUBACK, SUBSCRIBE, SUBACK, DISCONNECT = 1, 2, 3, 4, 8, 9, 14
CONNACK_WAIT_S = 15   # mqtt.go:36 connect timeout
SUBACK_WAIT_S = 15    # mqtt.go:84 subscribe wait
PUBACK_WAIT_S = 15    # mqtt.go:88 publish wait
DISCONNECT_PACKET = bytes([0xE0, 0x00])


class MqttError(RuntimeError):
    """A transport, protocol or refusal failure. It never carries a password."""


class MqttTimeout(MqttError):
    """No packet arrived in time."""


def _str(text):
    raw = text.encode("utf-8")
    return struct.pack(">H", len(raw)) + raw


def _remaining(n):
    out = bytearray()
    while True:
        byte = n % 128
        n //= 128
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _packet(first, body):
    return bytes([first]) + _remaining(len(body)) + body


def connect_packet(client_id, username, password, keepalive=60):
    flags = 0x02 | 0x80 | 0x40  # clean session, username, password
    body = _str("MQTT") + bytes([4, flags]) + struct.pack(">H", keepalive) + _str(client_id) + _str(username) \
        + _str(password)
    return _packet(0x10, body)


def subscribe_packet(pid, topic):
    return _packet(0x82, struct.pack(">H", pid) + _str(topic) + bytes([1]))


def publish_packet(pid, topic, payload):
    return _packet(0x32, _str(topic) + struct.pack(">H", pid) + payload)  # QoS 1


def puback_packet(pid):
    return _packet(0x40, struct.pack(">H", pid))


def split_packets(buf):
    """The complete (first byte, body) packets at the start of buf, and the unread rest."""
    packets, pos = [], 0
    while len(buf) - pos >= 2:
        value, mult, i = 0, 1, pos + 1
        while True:
            if i >= len(buf):
                return packets, buf[pos:]
            byte = buf[i]
            value += (byte & 0x7F) * mult
            mult *= 128
            i += 1
            if not byte & 0x80:
                break
            if mult > 128 ** 3:
                raise MqttError("malformed packet length")
        if len(buf) < i + value:
            break
        packets.append((buf[pos], buf[i:i + value]))
        pos = i + value
    return packets, buf[pos:]


def publish_fields(first, body):
    """(topic, payload, packet id or 0) of a PUBLISH body."""
    (tlen,) = struct.unpack(">H", body[:2])
    topic = body[2:2 + tlen].decode("utf-8", "replace")
    pos, pid = 2 + tlen, 0
    if (first >> 1) & 3:
        (pid,) = struct.unpack(">H", body[pos:pos + 2])
        pos += 2
    return topic, body[pos:], pid


def json_object(payload):
    """The JSON object in a message body; anything else is a ValueError."""
    doc = json.loads(payload.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("not a JSON object")
    return doc


def open_tls(host, port, timeout):
    """TCP, then TLS with certificate and host name verified, TLS 1.2 minimum (mqtt.go:33)."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    log.debug("broker connect port=%s", port)
    try:
        raw = socket.create_connection((host, port), timeout=timeout)
    except OSError as exc:
        raise MqttError(f"connect failed ({type(exc).__name__})") from None
    try:
        return ctx.wrap_socket(raw, server_hostname=host)
    except (OSError, ssl.SSLError) as exc:
        raw.close()
        raise MqttError(f"TLS failed ({type(exc).__name__})") from None


class Session:
    """One MQTT connection. Single-threaded: one session per call."""

    def __init__(self, sock, timeout):
        self.sock = sock
        self.timeout = timeout
        self.buf = b""
        self.pending = []  # packets read but not yet matched: (first byte, body)
        self.pid = 0

    def _send(self, data):
        try:
            self.sock.sendall(data)
        except OSError as exc:
            raise MqttError(f"send failed ({type(exc).__name__})") from None

    def _read(self, timeout):
        """Read one chunk of packets within timeout seconds; a QoS 1 PUBLISH is acknowledged as it arrives."""
        self.sock.settimeout(max(timeout, 0.01))
        try:
            chunk = self.sock.recv(65536)
        except socket.timeout:
            raise MqttTimeout("timed out") from None
        except OSError as exc:
            raise MqttError(f"receive failed ({type(exc).__name__})") from None
        if not chunk:
            raise MqttError("the broker closed the connection")
        self.buf += chunk
        packets, self.buf = split_packets(self.buf)
        for first, body in packets:
            if first >> 4 == PUBLISH and (first >> 1) & 3 == 1:
                self._send(puback_packet(publish_fields(first, body)[2]))
        self.pending.extend(packets)

    def _await(self, match, timeout):
        """The first packet that match accepts; the others read meanwhile are dropped."""
        deadline = time.monotonic() + timeout
        while True:
            while self.pending:
                packet = self.pending.pop(0)
                if match(*packet):
                    return packet
            left = deadline - time.monotonic()
            if left <= 0:
                raise MqttTimeout("timed out")
            self._read(left)

    def _next_pid(self):
        self.pid = self.pid % 65535 + 1
        return self.pid

    def connect(self, client_id, username, password):
        self._send(connect_packet(client_id, username, password))
        _, body = self._await(lambda first, body: first >> 4 == CONNACK, CONNACK_WAIT_S)
        code = body[1] if len(body) >= 2 else 0xFF
        if code != 0:
            raise MqttError(f"connection refused (code {code})")

    def subscribe(self, topic):
        pid = self._next_pid()
        self._send(subscribe_packet(pid, topic))
        _, body = self._await(lambda first, body: first >> 4 == SUBACK and body[:2] == struct.pack(">H", pid),
                              SUBACK_WAIT_S)
        if len(body) < 3 or body[2] == 0x80:
            raise MqttError("subscribe refused")

    def publish(self, topic, payload):
        pid = self._next_pid()
        self._send(publish_packet(pid, topic, payload))
        self._await(lambda first, body: first >> 4 == PUBACK and body[:2] == struct.pack(">H", pid), PUBACK_WAIT_S)

    def wait_for(self, topic, predicate, timeout, decode=json_object):
        """The first PUBLISH on topic whose decoded body predicate accepts. decode raises ValueError for a body that is
        not its kind, which is passed over. Raises MqttTimeout."""
        found = []

        def match(first, body):
            if first >> 4 != PUBLISH:
                return False
            try:
                got, payload, _ = publish_fields(first, body)
                if got != topic:
                    return False
                doc = decode(payload)
            except (struct.error, ValueError) as err:
                log.debug("message is not the awaited reply error=%s", type(err).__name__)
                return False
            if predicate(doc):
                found.append(doc)
            return bool(found)

        self._await(match, timeout)
        return found[0]

    def close(self):
        try:
            self.sock.sendall(DISCONNECT_PACKET)
        except OSError as err:
            # the broker may already be gone; the socket is closed either way
            log.debug("disconnect not sent error=%s", type(err).__name__)
        try:
            self.sock.close()
        except OSError as err:
            log.debug("socket not closed cleanly error=%s", type(err).__name__)
