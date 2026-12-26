"""Regression tests for SSE deadline watchdog and fragmented tool call progress."""

from __future__ import annotations

import http.client
import io
import json
import pathlib
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest

from anima.providers.chatgpt import _read_sse_response


def _make_self_signed_cert(dirpath: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    cert = dirpath / "cert.pem"
    key = dirpath / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert),
            "-days", "1", "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


class TestSSEDeadlineAndWatchdog(unittest.TestCase):
    def test_silent_stream_aborts_by_watchdog_and_cleans_thread(self) -> None:
        r_sock, w_sock = socket.socketpair()
        try:
            class FakeResp:
                def __init__(self, s: socket.socket) -> None:
                    self._sock = s
                    self._fp = s.makefile("rb", buffering=0)

                def read1(self, n: int = -1) -> bytes:
                    return self._fp.read(n if n > 0 else 4096)

            before = threading.active_count()
            t0 = time.monotonic()
            with self.assertRaises(Exception) as ctx:
                _read_sse_response(FakeResp(r_sock), max_no_progress_s=0.35, max_total_s=1.0)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.5)
            self.assertTrue("timeout" in str(ctx.exception).lower() or "no_progress" in str(ctx.exception).lower() or "runaway" in str(ctx.exception).lower() or isinstance(ctx.exception, (RuntimeError, TimeoutError, OSError)))
            time.sleep(0.15)
            self.assertLessEqual(threading.active_count(), before)
        finally:
            r_sock.close()
            w_sock.close()

    def test_partial_line_and_oversized_line_rejected(self) -> None:
        oversized = b"data: " + (b"x" * 2048) + b"\n\n"
        with self.assertRaises(Exception) as ctx1:
            _read_sse_response(io.BytesIO(oversized), max_line_bytes=512, max_no_progress_s=2.0, max_total_s=5.0)
        self.assertIn("max_line_bytes", str(ctx1.exception))

        partial = io.BytesIO(b"data: {\"type\":\"response.output_text.delta\",\"delta\":\"hi")
        with self.assertRaises(Exception) as ctx2:
            _read_sse_response(partial, max_no_progress_s=2.0, max_total_s=5.0)
        self.assertIn("response.completed", str(ctx2.exception))

    def test_large_fragmented_function_call_arguments_counts_as_progress(self) -> None:
        chunks = []
        big_arg = "a" * 3000
        pieces = [big_arg[i:i + 150] for i in range(0, len(big_arg), 150)]
        chunks.append(
            "event: response.output_item.added\n"
            + "data: " + json.dumps({
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {"type": "function_call", "call_id": "call_1", "name": "remember", "arguments": ""},
            }) + "\n\n"
        )
        for p in pieces:
            chunks.append(
                "event: response.function_call_arguments.delta\n"
                + "data: " + json.dumps({"type": "response.function_call_arguments.delta", "output_index": 0, "delta": p}) + "\n\n"
            )
        final_args = json.dumps({"content": big_arg})
        chunks.append(
            "event: response.completed\n"
            + "data: " + json.dumps({
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [{"type": "function_call", "call_id": "call_1", "name": "remember", "arguments": final_args}],
                },
            }) + "\n\n"
        )
        raw = "".join(chunks).encode("utf-8")
        reply = _read_sse_response(io.BytesIO(raw), max_no_progress_s=1.0, max_total_s=5.0)
        self.assertEqual(len(reply.tool_calls), 1)
        self.assertEqual(reply.tool_calls[0].name, "remember")
        self.assertEqual(reply.tool_calls[0].arguments["content"], big_arg)

    def test_normal_streaming_response_succeeds(self) -> None:
        sse = (
            "event: response.output_text.delta\n"
            + "data: " + json.dumps({"type": "response.output_text.delta", "delta": "Hello "}) + "\n\n"
            + "event: response.output_text.delta\n"
            + "data: " + json.dumps({"type": "response.output_text.delta", "delta": "world"}) + "\n\n"
            + "event: response.completed\n"
            + "data: " + json.dumps({
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": "Hello world"}]}],
                },
            }) + "\n\n"
        ).encode("utf-8")
        reply = _read_sse_response(io.BytesIO(sse), max_no_progress_s=2.0, max_total_s=5.0)
        self.assertEqual(reply.text, "Hello world")

    def test_loopback_tls_slow_chunk_header_and_body_aborted_by_absolute_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cert, key = _make_self_signed_cert(pathlib.Path(td))
            sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            sctx.load_cert_chain(str(cert), str(key))
            cctx = ssl.create_default_context(cafile=str(cert))

            for mode in ("slow_chunk_header", "slow_chunk_body"):
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind(("127.0.0.1", 0))
                port = srv.getsockname()[1]
                srv.listen(1)
                stop_srv = threading.Event()

                def serve(mode: str = mode, srv: socket.socket = srv, stop_srv: threading.Event = stop_srv) -> None:
                    try:
                        conn, _ = srv.accept()
                        with sctx.wrap_socket(conn, server_side=True) as tls:
                            tls.settimeout(3.0)
                            tls.recv(4096)
                            tls.sendall(
                                b"HTTP/1.1 200 OK\r\n"
                                b"Content-Type: text/event-stream\r\n"
                                b"Transfer-Encoding: chunked\r\n\r\n"
                            )
                            if mode == "slow_chunk_header":
                                for b in (b"0", b"0", b"0", b"0", b"0", b"0", b"0"):
                                    if stop_srv.is_set():
                                        break
                                    tls.sendall(b)
                                    time.sleep(0.18)
                            else:
                                tls.sendall(b"200\r\n")
                                for _ in range(10):
                                    if stop_srv.is_set():
                                        break
                                    tls.sendall(b"data: ping\n")
                                    time.sleep(0.18)
                    except OSError:
                        pass
                    finally:
                        srv.close()

                th = threading.Thread(target=serve, daemon=True)
                th.start()
                conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=5.0, context=cctx)
                try:
                    conn.request("GET", "/stream")
                    resp = conn.getresponse()
                    before = threading.active_count()
                    t0 = time.monotonic()
                    with self.assertRaises(Exception):
                        _read_sse_response(resp, max_no_progress_s=0.45, max_total_s=0.8)
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, 2.5, f"mode={mode} exceeded deadline: {elapsed:.2f}s")
                    time.sleep(0.15)
                    self.assertLessEqual(threading.active_count(), before)
                finally:
                    stop_srv.set()
                    conn.close()
                    th.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
