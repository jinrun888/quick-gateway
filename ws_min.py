"""ws_min.py —— 极简 WebSocket 客户端（自己握手 + 自己做帧）

为什么不用 websockets 库:
  Quick 要求 Sec-WebSocket-Protocol: subprotocol-json, {"csrfToken":"..."}
  这一整串不是合法子协议名，websockets 库会报 NegotiationError。
  自己发就能原样带上。
"""
import base64
import os
import socket
import ssl
import struct


class MiniWS:
    def __init__(self, host, path, headers=None, timeout=60, port=443, proxy=None):
        self.host = host
        self.port = port
        self.path = path
        self.headers = headers or {}
        self.timeout = timeout
        self.proxy = proxy          # {"server": "http://h:p", "username": u, "password": p}
        self.sock = None
        self._buf = b""

    def _tunnel_via_proxy(self):
        # HTTP CONNECT 隧道；ws 的 host 走 CONNECT，之后的 TLS 在隧道上跑
        srv = self.proxy["server"]
        assert srv.startswith("http://"), "只支持 http:// 代理"
        ph, pp = srv[len("http://"):].split(":")
        raw = socket.create_connection((ph, int(pp)), timeout=self.timeout)
        auth = base64.b64encode(
            f'{self.proxy.get("username","")}:{self.proxy.get("password","")}'.encode()
        ).decode()
        req = (f"CONNECT {self.host}:{self.port} HTTP/1.1\r\n"
               f"Host: {self.host}:{self.port}\r\n"
               f"Proxy-Authorization: Basic {auth}\r\n"
               f"Proxy-Connection: Keep-Alive\r\n\r\n")
        raw.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = raw.recv(4096)
            if not chunk:
                raise ConnectionError("代理 CONNECT 期间连接关闭")
            resp += chunk
        status = resp.split(b"\r\n")[0].decode(errors="ignore")
        if " 200 " not in status:
            raise ConnectionError(f"代理拒绝 CONNECT: {status}")
        return raw

    def connect(self):
        if self.proxy:
            raw = self._tunnel_via_proxy()
        else:
            raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        self.sock = ctx.wrap_socket(raw, server_hostname=self.host)
        self.sock.settimeout(self.timeout)

        key = base64.b64encode(os.urandom(16)).decode()
        lines = [
            f"GET {self.path} HTTP/1.1",
            f"Host: {self.host}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        for k, v in self.headers.items():
            lines.append(f"{k}: {v}")
        req = "\r\n".join(lines) + "\r\n\r\n"
        self.sock.sendall(req.encode())

        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("握手期间连接关闭")
            resp += chunk
        head, _, self._buf = resp.partition(b"\r\n\r\n")
        status = head.split(b"\r\n")[0].decode(errors="ignore")
        if " 101 " not in status:
            raise ConnectionError(f"握手失败: {status}\n{head.decode(errors='ignore')[:500]}")
        return status

    # ---------- 帧 ----------
    def send(self, data: bytes, opcode=0x2):
        if isinstance(data, str):
            data = data.encode()
        header = struct.pack(">B", 0x80 | opcode)
        n = len(data)
        mask = os.urandom(4)
        if n < 126:
            header += struct.pack(">B", 0x80 | n)
        elif n < 65536:
            header += struct.pack(">BH", 0x80 | 126, n)
        else:
            header += struct.pack(">BQ", 0x80 | 127, n)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(header + masked)

    def _read_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("连接已关闭")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def recv(self):
        """返回 (opcode, payload)"""
        b1, b2 = self._read_exact(2)
        opcode = b1 & 0x0F
        fin = b1 & 0x80
        masked = b2 & 0x80
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._read_exact(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._read_exact(8))[0]
        mask = self._read_exact(4) if masked else None
        payload = self._read_exact(n) if n else b""
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        # 控制帧
        if opcode == 0x9:  # ping
            self.send(payload, opcode=0xA)
            return self.recv()
        if opcode == 0xA:  # pong
            return self.recv()
        if opcode == 0x8:  # close
            raise ConnectionError("服务端关闭连接")
        return opcode, payload

    def close(self):
        try:
            self.send(b"", opcode=0x8)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass