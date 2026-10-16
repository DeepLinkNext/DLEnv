"""Outbound transport for the existing local model HTTP endpoint.

A connection never opens a listener or restarts/replays uncertain generation.
VeRL continues to own ModelGateway/VerlSampler and all token/version semantics.
"""
import asyncio
import json
from urllib.parse import urlsplit
from aiohttp import ClientSession, ClientTimeout, WSMsgType, TCPConnector, WSServerHandshakeError, ClientError
from uenv.sdk.tls import context


class OutboundModelSession:
    def __init__(self, manager, endpoint, *, headers=None):
        parsed = urlsplit(endpoint)
        if parsed.scheme not in {'http','https'} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('INVALID_LOCAL_MODEL_ENDPOINT')
        if parsed.scheme == 'http' and parsed.hostname not in {'127.0.0.1','localhost','::1'}:
            raise ValueError('LOCAL_MODEL_HTTP_REQUIRES_LOOPBACK')
        self.manager, self.endpoint = manager, endpoint.rstrip('/')
        self.headers = headers or {}
        self.client = self.socket = self.reader = None
        self.active = set()
        self.seen = set()

    async def __aenter__(self):
        self.client = ClientSession(trust_env=False, connector=TCPConnector(ssl=context()),
                                    timeout=ClientTimeout(total=900))
        try:
            self.descriptor = await self._connect()
            self.reader = asyncio.create_task(self._read())
            return self
        except BaseException:
            await self.__aexit__(None,None,None)
            raise

    async def _connect(self, previous=None):
        deadline = asyncio.get_running_loop().time() + (120 if previous else 900)
        headers = self.manager.authorization_headers()
        if previous:
            headers.update({'X-UEnv-Model-Session':previous['session_id'],
                            'X-UEnv-Model-Generation':str(previous['generation'])})
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise ConnectionError('MODEL_SESSION_RECONNECT_TIMEOUT')
            try:
                socket = await asyncio.wait_for(self.client.ws_connect(
                    self.manager.origin + '/api/model-sessions', headers=headers,
                    heartbeat=20, max_msg_size=8*1024*1024), min(20,remaining))
                try:
                    descriptor = await socket.receive_json(timeout=min(30,remaining))
                    self.manager.registry.validate('ModelSessionDescriptor', descriptor)
                    if previous and (descriptor['session_id'] != previous['session_id']
                            or descriptor['endpoint'] != previous['endpoint']
                            or descriptor['generation'] != previous['generation']+1):
                        raise ValueError('MODEL_SESSION_RECONNECT_IDENTITY_MISMATCH')
                except BaseException:
                    await socket.close()
                    raise
                self.socket = socket
                return descriptor
            except WSServerHandshakeError as error:
                if error.status not in {429,502,503,504}: raise
            except (ClientError,TimeoutError):
                if not previous: raise
            await asyncio.sleep(min(.5,max(0,deadline-asyncio.get_running_loop().time())))

    async def _respond(self, frame):
        try:
            headers = {**self.headers, 'X-UEnv-Generation-ID':frame['generation_id']}
            async with self.client.post(self.endpoint + '/chat/completions', json=frame['payload'],
                    headers=headers, allow_redirects=False) as response:
                raw = bytearray()
                async for chunk in response.content.iter_chunked(64*1024):
                    raw.extend(chunk)
                    if len(raw) > 8*1024*1024:
                        raise ValueError('MODEL_RESPONSE_TOO_LARGE')
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise ValueError('MODEL_RESPONSE_INVALID')
                reply = {'request_id':frame['request_id'], 'status':response.status, 'payload':payload}
        except asyncio.CancelledError:
            raise
        except Exception:
            reply = {'request_id':frame['request_id'], 'status':502, 'payload':{'error':'LOCAL_MODEL_UNAVAILABLE'}}
        await self.socket.send_json(reply)

    async def wait(self, operation):
        """Fail the existing caller lifecycle when its non-replayable link ends."""
        task = asyncio.ensure_future(operation)
        try:
            done, _ = await asyncio.wait((task,self.reader),return_when=asyncio.FIRST_COMPLETED)
            if self.reader in done:
                raise ConnectionError('MODEL_SESSION_DISCONNECTED')
            return await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)

    async def _read(self):
        try:
            while True:
                try:
                    async for message in self.socket:
                        if message.type != WSMsgType.TEXT:
                            break
                        frame = message.json()
                        self.manager.registry.validate('ModelSessionRequest', frame)
                        if frame['request_id'] in self.seen or len(self.seen) >= 10000 or len(self.active) >= 8:
                            raise ValueError('MODEL_SESSION_REQUEST_REJECTED')
                        self.seen.add(frame['request_id'])
                        task = asyncio.create_task(self._respond(frame))
                        self.active.add(task)
                        def finished(done):
                            self.active.discard(done)
                            if not done.cancelled(): done.exception()
                        task.add_done_callback(finished)
                except (ClientError,ConnectionError):
                    pass
                # Only reconnect a broken transport. Explicit close/auth/protocol
                # rejection terminates this lifecycle; never replay model work.
                if self.active or self.socket.close_code != 1006:
                    return
                self.descriptor = await self._connect(self.descriptor)
        finally:
            for task in self.active: task.cancel()
            if self.active: await asyncio.gather(*self.active, return_exceptions=True)
            await self.socket.close()

    async def __aexit__(self, *args):
        if self.reader:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        if self.socket: await self.socket.close()
        if self.client: await self.client.close()
