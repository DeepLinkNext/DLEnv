"""Stable component error code forwarded through Worker transport."""


class RpcError(RuntimeError):
    def __init__(self, code, *, diagnostic_ref=None):
        from copy import deepcopy
        if diagnostic_ref is not None:
            from .schema_registry import SchemaRegistry
            SchemaRegistry.bundled().validate("ArtifactRef", diagnostic_ref)
        super().__init__(code)
        self.code = code
        self.diagnostic_ref = deepcopy(diagnostic_ref)
