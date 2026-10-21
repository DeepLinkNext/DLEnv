"""Private, duplex JSON-lines RPC over inherited pipes.

Only the Worker creates this channel. It is not a public network endpoint.
The reader never executes extension code: nested Worker callbacks must remain
readable while an Agent is waiting for generate/step to complete.
"""

import json
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from uenv.sdk import AgentRuntimeError
from uenv.sdk.errors import RpcError

MAX_FRAME_BYTES = 8 * 1024 * 1024


def report_component_exception(error):
    # Operator diagnostics contain only exception type and code locations;
    # never print arguments, source lines, local values or exception text.
    import sys
    import traceback
    from pathlib import Path

    locations = " > ".join(
        f"{Path(frame.filename).name}:{frame.lineno}"
        for frame in traceback.extract_tb(error.__traceback__)[-8:]
    )
    print(
        f"Component exception {type(error).__name__}: {locations}",
        file=sys.stderr,
        flush=True,
    )


class RpcPeer:
    def __init__(self, reader, writer, handlers=None, *, start=True):
        self.reader, self.writer = reader, writer
        self.handlers = handlers if handlers is not None else {}
        self._lock = threading.Lock()
        self._pending = {}
        self._next = 0
        self._closed = False
        self._executor = ThreadPoolExecutor(
            max_workers=8, thread_name_prefix="uenv-rpc"
        )
        self._reader = threading.Thread(target=self._read, daemon=True)
        if start:
            self.start()

    def start(self):
        self._reader.start()

    def _send(self, message):
        data = (
            json.dumps(message, ensure_ascii=False, allow_nan=False) + "\n"
        ).encode()
        if len(data) > MAX_FRAME_BYTES:
            raise RpcError("RPC_FRAME_LIMIT")
        with self._lock:
            if self._closed:
                raise RpcError("RPC_CLOSED")
            self.writer.write(data)
            self.writer.flush()

    def request(self, method, params, timeout=None):
        with self._lock:
            if self._closed:
                raise RpcError("RPC_CLOSED")
            self._next += 1
            request_id = f"python:{self._next}"
            future = self._pending[request_id] = Future()
        try:
            self._send(
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
            )
            return future.result(timeout)
        finally:
            with self._lock:
                self._pending.pop(request_id, None)

    def _dispatch(self, message):
        succeeded = True
        try:
            handler = self.handlers.get(message["method"])
            if handler is None:
                raise RpcError("RPC_METHOD_NOT_ALLOWED")
            result = handler(message.get("params", {}))
            response = {"result": result}
        except Exception as error:
            succeeded = False
            report_component_exception(error)
            # AgentContext wraps callback failures in the SDK's public error.
            # Preserve its code when it returns through the outer agent call,
            # without forwarding credentials, arguments or exception strings.
            code = (
                error.code
                if isinstance(error, (RpcError, AgentRuntimeError))
                else None
            )
            import subprocess
            if isinstance(error, subprocess.TimeoutExpired):
                code = "PROCESS_TIMEOUT"
            elif isinstance(error, TimeoutError):
                code = "COMPONENT_CALL_TIMEOUT"
            response = {
                "error": {
                    "code": -32000,
                    "message": "Component call failed",
                    "data": {
                        "code": code if isinstance(code, str) and code
                        else "COMPONENT_CALL_FAILED"
                    },
                }
            }
            if isinstance(error, RpcError) and error.diagnostic_ref is not None:
                response["error"]["data"]["diagnostic_ref"] = error.diagnostic_ref
        try:
            self._send({"jsonrpc": "2.0", "id": message["id"], **response})
        except (OSError, RpcError):
            return False
        return succeeded

    def _read_message(self):
        line = self.reader.readline(MAX_FRAME_BYTES + 1)
        if not line:
            raise RpcError("RPC_CLOSED")
        if len(line) > MAX_FRAME_BYTES or not line.endswith(b"\n"):
            raise RpcError("RPC_FRAME_LIMIT")
        message = json.loads(line)
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(
            message.get("id"), str
        ):
            raise RpcError("RPC_INVALID_FRAME")
        return message

    def serve_startup(self, method, handler):
        """Complete one trusted startup check before loading extension code."""
        if self._reader.ident is not None or self.handlers:
            raise RpcError("RPC_ALREADY_STARTED")
        message = self._read_message()
        if message.get("method") != method:
            raise RpcError("RPC_METHOD_NOT_ALLOWED")
        self.handlers[method] = handler
        try:
            if not self._dispatch(message):
                raise RpcError("RPC_STARTUP_FAILED")
        finally:
            self.handlers.pop(method)

    def _read(self):
        try:
            while True:
                message = self._read_message()
                if "method" in message:
                    self._executor.submit(self._dispatch, message)
                else:
                    with self._lock:
                        future = self._pending.get(message["id"])
                    if future is None:
                        raise RpcError("RPC_UNKNOWN_RESPONSE")
                    if "error" in message:
                        future.set_exception(RpcError(
                            message["error"]["data"]["code"],
                            diagnostic_ref=message["error"]["data"].get("diagnostic_ref"),
                        ))
                    else:
                        future.set_result(message["result"])
        except (OSError, ValueError, KeyError, RpcError):
            pass
        finally:
            self.close()

    def close(self):
        with self._lock:
            self._closed = True
            pending = list(self._pending.values())
        for future in pending:
            if not future.done():
                future.set_exception(RpcError("RPC_CLOSED"))
        self._executor.shutdown(wait=False, cancel_futures=True)

    def wait(self):
        self._reader.join()
