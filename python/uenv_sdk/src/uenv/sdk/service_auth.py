"""Deployment service credentials, never customer PATs or publication metadata.

An optional private JSON file selects tokens by exact destination origin. Loading
on each request makes atomic credential rotation effective without new clients.
"""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit


def credentials():
    path = os.environ.get('UENV_SERVICE_AUTH_FILE')
    if not path:
        return None
    try:
        file = Path(path)
        if not file.is_absolute() or (os.name != 'nt' and file.stat().st_mode & 0o077):
            raise ValueError()
        value = json.loads(file.read_text())
        if set(value) != {'incoming', 'outgoing'} or not isinstance(value['incoming'], list) or not isinstance(value['outgoing'], dict):
            raise ValueError()
        for entry in value['incoming']:
            if set(entry) - {'token','scopes','worker_id','principal_id'} or not isinstance(entry['scopes'], list):
                raise ValueError()
            if entry.get('principal_id') is not None and not isinstance(entry['principal_id'], str):
                raise ValueError()
        for token in [e['token'] for e in value['incoming']] + list(value['outgoing'].values()):
            if not isinstance(token, str) or len(token) < 32 or not token.isascii() or not all(c.isalnum() or c in '-_' for c in token):
                raise ValueError()
        return value
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError('INVALID_SERVICE_AUTH_FILE') from None


def authorization(origin):
    value = credentials()
    if value is None:
        return {}
    parsed = urlsplit(origin)
    normalized = origin.rstrip('/')
    if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in {'127.0.0.1','::1','localhost'}):
        raise ValueError('SERVICE_AUTH_REQUIRES_TLS')
    token = value['outgoing'].get(normalized)
    if not token:
        raise ValueError('SERVICE_AUTH_DESTINATION_NOT_CONFIGURED')
    return {'authorization': 'Bearer ' + token}


def authenticated_channel(channel, origin):
    import collections
    import grpc
    # All streaming variants must carry credentials, including uploads/results.
    class Details(collections.namedtuple('Details', 'method timeout metadata credentials wait_for_ready compression'), grpc.ClientCallDetails):
        pass
    class Auth(grpc.UnaryUnaryClientInterceptor, grpc.UnaryStreamClientInterceptor,
               grpc.StreamUnaryClientInterceptor, grpc.StreamStreamClientInterceptor):
        def call(self, continuation, details, request):
            metadata = list(details.metadata or ())
            metadata.extend(authorization(origin).items())
            return continuation(Details(details.method, details.timeout, metadata,
                details.credentials, details.wait_for_ready, details.compression), request)
        intercept_unary_unary = call
        intercept_unary_stream = call
        intercept_stream_unary = call
        intercept_stream_stream = call
    return grpc.intercept_channel(channel, Auth())
