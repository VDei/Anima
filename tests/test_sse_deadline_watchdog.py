"""Regression tests for SSE deadline watchdog, progress tracking, byte caps, and chunk invariance."""

from __future__ import annotations

import http.client
import io
import json
import pathlib
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest.mock import Mock, patch

from anima.providers.base import ProviderError
from anima.providers.chatgpt import _read_sse_response, complete_chatgpt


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


class _ChunkedBytesResp:
    """Feed exact bytes in fixed chunk sizes while advancing a synthetic clock per chunk."""

    def __init__(self, data: bytes, *, chunk_size: int, step_s: float = 0.0, clock_box: list[float] | None = None) -> None:
        self._data = data
        self._pos = 0
        self._chunk_size = chunk_size
        self._step_s = step_s
        self._clock = clock_box

    def read1(self, n: int = 16384) -> bytes:
        if self._pos >= len(self._data):
            return b""
        if self._clock is not None and self._step_s:
            self._clock[0] += self._step_s
        take = min(n, self._chunk_size)
        out = self._data[self._pos : self._pos + take]
        self._pos += len(out)
        return out


class TestSSEDeadlineAndWatchdog(unittest.TestCase):
    def _watchdog_threads(self) -> list[threading.Thread]:
        return [t for t in threading.enumerate() if t.name == "anima-sse-watchdog" and t.is_alive()]

    def test_response_timeouts_do_not_retry_the_same_request(self) -> None:
        auth = Mock(api_url="https://example.invalid", get_access_token=Mock(return_value="test"))
        for error in (TimeoutError(), urllib.error.URLError(TimeoutError()),
                      urllib.error.HTTPError(auth.api_url, 408, "timeout", {}, None)):
            with self.subTest(error=error), patch("anima.providers.chatgpt._http_opener") as opener:
                opener.return_value.open.side_effect = error
                with self.assertRaises(ProviderError) as caught:
                    complete_chatgpt(auth, model="gpt-5", system="hello", messages=[], tools=[])
                self.assertEqual(caught.exception.status, 408)
                self.assertFalse(caught.exception.retryable)
                opener.return_value.open.assert_called_once()

    def test_watchdog_interrupts_a_read_that_ignores_socket_timeout(self) -> None:
        # Keep a generous independent stop so a broken watchdog fails rather than hanging CI.
        reader, writer = socket.socketpair()
        with reader, writer:
            def blocked_read(n: int) -> bytes:
                reader.settimeout(4)
                return reader.recv(n)

            response = Mock(_sock=reader, read1=blocked_read, spec=["_sock", "read1"])
            started = time.monotonic()
            with self.assertRaises(ProviderError) as caught:
                _read_sse_response(response, max_no_progress_s=0, max_total_s=0.25)
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(caught.exception.status, 408)
            self.assertFalse(caught.exception.retryable)
            self.assertIn("max_stream_duration", str(caught.exception))
            self.assertEqual(self._watchdog_threads(), [])

    def test_silent_stream_aborts_by_watchdog_and_cleans_thread(self) -> None:
        r_sock, w_sock = socket.socketpair()
        fp = r_sock.makefile("rb", buffering=0)
        try:
            class FakeResp:
                def __init__(self, s: socket.socket, f: io.BufferedIOBase) -> None:
                    self._sock = s
                    self._fp = f

                def read1(self, n: int = -1) -> bytes:
                    return self._fp.read(n if n > 0 else 4096)

            t0 = time.monotonic()
            with self.assertRaises(ProviderError) as ctx:
                _read_sse_response(FakeResp(r_sock, fp), max_no_progress_s=0.35, max_total_s=1.5)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.2)
            self.assertEqual(ctx.exception.status, 408)
            self.assertFalse(ctx.exception.retryable)
            self.assertIn("no_stream_progress", str(ctx.exception))
            self.assertEqual(self._watchdog_threads(), [])
        finally:
            fp.close()
            r_sock.close()
            w_sock.close()

    def test_partial_line_and_oversized_line_rejected(self) -> None:
        oversized = b"data: " + (b"x" * 2048) + b"\n\n"
        with self.assertRaises(ProviderError) as ctx1:
            _read_sse_response(io.BytesIO(oversized), max_line_bytes=512, max_no_progress_s=2.0, max_total_s=5.0)
        self.assertEqual(ctx1.exception.status, 502)
        self.assertIn("max_line_bytes", str(ctx1.exception))

        partial = io.BytesIO(b'data: {"type":"response.output_text.delta","delta":"hi')
        with self.assertRaises(ProviderError) as ctx2:
            _read_sse_response(partial, max_no_progress_s=2.0, max_total_s=5.0)
        self.assertIn("response.completed", str(ctx2.exception))

    def test_fragmented_function_call_and_output_item_done_reset_progress_timer(self) -> None:
        # Synthetic clock advances 0.6s per frame; total duration > 3.0s > max_no_progress_s=1.0s.
        # Succeeds ONLY because each function_call_arguments.delta and output_item.done (message) resets progress!
        big_arg = "a" * 900
        pieces = [big_arg[i : i + 180] for i in range(0, len(big_arg), 180)]
        frames = [
            "event: response.output_item.added\ndata: "
            + json.dumps({"type": "response.output_item.added", "output_index": 0, "item": {"type": "function_call", "call_id": "c1", "name": "remember", "arguments": ""}})
            + "\n\n",
            *(
                "event: response.function_call_arguments.delta\ndata: "
                + json.dumps({"type": "response.function_call_arguments.delta", "output_index": 0, "delta": p})
                + "\n\n"
                for p in pieces
            ),
            # Silent reasoning item (empty summary + encrypted_content, as OpenAI Responses returns with store=false)
            "event: response.output_item.done\ndata: "
            + json.dumps({
                "type": "response.output_item.done",
                "item": {"type": "reasoning", "summary": [], "encrypted_content": "gAAAA_opaque"},
            })
            + "\n\n",
            # Completed text message item without preceding text deltas MUST also count as progress (#10)
            "event: response.output_item.done\ndata: "
            + json.dumps({
                "type": "response.output_item.done",
                "item": {"type": "message", "content": [{"type": "output_text", "text": "Done thinking."}]},
            })
            + "\n\n",
            "event: response.completed\ndata: "
            + json.dumps({
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [
                        {"type": "message", "content": [{"type": "output_text", "text": "Done thinking."}]},
                        {"type": "function_call", "call_id": "c1", "name": "remember", "arguments": json.dumps({"content": big_arg})},
                    ],
                },
            })
            + "\n\n",
        ]

        clock_box = [100.0]

        class _FrameResp:
            def __init__(self, items: list[str]) -> None:
                self._items = [x.encode("utf-8") for x in items]
                self._i = 0

            def read1(self, n: int = 16384) -> bytes:
                if self._i >= len(self._items):
                    return b""
                # output_item.added is metadata (0.3s); every subsequent content frame advances 0.6s
                # (total ~4.5s >> max_no_progress_s=1.0s, passing ONLY if each delta & output_item.done resets progress!)
                clock_box[0] += 0.3 if self._i == 0 else 0.6
                out = self._items[self._i]
                self._i += 1
                return out

        reply = _read_sse_response(
            _FrameResp(frames),
            max_no_progress_s=1.0,
            max_total_s=10.0,
            clock=lambda: clock_box[0],
        )
        self.assertEqual(reply.text, "Done thinking.")
        self.assertEqual(len(reply.tool_calls), 1)
        self.assertEqual(reply.tool_calls[0].arguments["content"], big_arg)

    def test_post_deadline_completion_never_returns_success(self) -> None:
        # Even if the final chunk carries response.completed after max_total_s has expired (#11),
        # _read_sse_response MUST raise ProviderError(status=502, max_stream_duration).
        sse = (
            "event: response.completed\n"
            + "data: " + json.dumps({
                "type": "response.completed",
                "response": {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "too late"}]}]},
            }) + "\n\n"
        ).encode("utf-8")
        clock_box = [10.0]

        class _LateResp:
            def __init__(self) -> None:
                self._sent = False

            def read1(self, n: int = 16384) -> bytes:
                if self._sent:
                    return b""
                self._sent = True
                # Advance past max_total_s during the blocking read itself
                clock_box[0] += 2.5
                return sse

        with self.assertRaises(ProviderError) as ctx:
            _read_sse_response(_LateResp(), max_no_progress_s=5.0, max_total_s=1.0, clock=lambda: clock_box[0])
        self.assertEqual(ctx.exception.status, 408)
        self.assertFalse(ctx.exception.retryable)
        self.assertIn("max_stream_duration", str(ctx.exception))

    def test_max_stream_bytes_invariant_to_network_chunking(self) -> None:
        # Exact same logical SSE stream + trailing keepalive bytes past response.completed (#12):
        # Must produce the EXACT SAME outcome regardless of chunk size (1B, 17B, 16KiB).
        completed_frame = (
            "event: response.completed\n"
            + "data: " + json.dumps({
                "type": "response.completed",
                "response": {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "exact-fit"}]}]},
            }) + "\n\n"
        ).encode("utf-8")
        exact_cap = len(completed_frame)
        stream_with_tail = completed_frame + (b": keepalive\n" * 10)

        for chunk_sz in (1, 17, 16384):
            reply = _read_sse_response(
                _ChunkedBytesResp(stream_with_tail, chunk_size=chunk_sz),
                max_stream_bytes=exact_cap,
                max_no_progress_s=5.0,
                max_total_s=10.0,
            )
            self.assertEqual(reply.text, "exact-fit", f"Failed at chunk_sz={chunk_sz}")

        # And 1 byte below the cap MUST fail consistently across all chunk sizes!
        for chunk_sz in (1, 17, 16384):
            with self.assertRaises(ProviderError) as ctx:
                _read_sse_response(
                    _ChunkedBytesResp(stream_with_tail, chunk_size=chunk_sz),
                    max_stream_bytes=exact_cap - 1,
                    max_no_progress_s=5.0,
                    max_total_s=10.0,
                )
            self.assertEqual(ctx.exception.status, 502)
            self.assertIn("max_stream_bytes", str(ctx.exception))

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

    @unittest.skipUnless(shutil.which("openssl"), "openssl CLI required for loopback TLS test")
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
                    t0 = time.monotonic()
                    with self.assertRaises(ProviderError) as ctx:
                        _read_sse_response(resp, max_no_progress_s=0.45, max_total_s=0.8)
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, 1.3, f"mode={mode} exceeded deadline: {elapsed:.2f}s")
                    self.assertEqual(ctx.exception.status, 408)
                    self.assertFalse(ctx.exception.retryable)
                    self.assertTrue(
                        "no_stream_progress" in str(ctx.exception) or "max_stream_duration" in str(ctx.exception),
                        f"Unexpected error: {ctx.exception}",
                    )
                    self.assertEqual(self._watchdog_threads(), [])
                finally:
                    stop_srv.set()
                    conn.close()
                    th.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
