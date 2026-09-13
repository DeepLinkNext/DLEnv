"""Stable component error code forwarded through Worker transport."""


class RpcError(RuntimeError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
