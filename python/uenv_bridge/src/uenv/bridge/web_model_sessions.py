"""Web-owned live model sessions; no model weights, trainer, or task scheduler."""
import asyncio
from copy import deepcopy
import hmac
import json
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4
from aiohttp import web, WSMsgType
from .platform_identity import IdentityError
from .web_access import PRINCIPAL
from .web_identity import bearer


class ModelSessions:
    relay_route = '/api/model-sessions/{session_id}/v1/chat/completions'

    def __init__(self, settings, get_store, registry, run_record, stop_run):
        self.settings = settings
        self.get_store, self.registry, self.run_record = get_store, registry, run_record
        self.entries = {}
        self.stop_run = stop_run
        self.reconnect_timeout = 120
        self.expirations = set()
        self.closing = False
        if settings is not None:
            if not isinstance(settings, dict) or set(settings) != {'origin','token_file','credential_ref'}:
                raise ValueError('INVALID_MODEL_SESSION_SETTINGS')
            from .client_identity import platform_origin
            platform_origin(settings['origin'])
            if not isinstance(settings['credential_ref'], str) or not settings['credential_ref'].startswith('console_'):
                raise ValueError('MODEL_SESSION_DELIVERED_CREDENTIAL_REQUIRED')
            self._token()

    def _token(self):
        path = Path(self.settings['token_file'])
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096 or path.stat().st_mode & 0o077:
            raise ValueError('INVALID_MODEL_SESSION_TOKEN')
        token = path.read_text().strip()
        if len(token) < 32:
            raise ValueError('INVALID_MODEL_SESSION_TOKEN')
        return token

    def worker_route(self, request):
        resource = request.match_info.route.resource
        return self.settings is not None and request.method == 'POST' and resource is not None and resource.canonical == self.relay_route

    def authorize_worker(self, request):
        if not hmac.compare_digest(bearer(request), self._token()):
            raise IdentityError('MODEL_SESSION_WORKER_AUTH_REQUIRED',401)

    def bind(self, principal, session_id, run_id, model, training=None):
        entry = self.entries.get(session_id)
        if entry is None or entry['principal'] != principal or entry['socket'].closed:
            raise IdentityError('MODEL_SESSION_NOT_FOUND',404)
        if entry['run_id'] not in {None,run_id}:
            raise IdentityError('MODEL_SESSION_ALREADY_BOUND',409)
        if entry['model'] is not None and (entry['model'] != model or entry.get('training') != training):
            raise IdentityError('MODEL_SESSION_CONFIG_CHANGED',409)
        self.get_store().authenticate(entry['token'])
        entry['run_id'], entry['model'] = run_id, deepcopy(model)
        entry['training'] = deepcopy(training)
        return {**deepcopy(model), 'endpoint':entry['endpoint'], 'credential_ref':self.settings['credential_ref']}

    async def _expire(self, identifier, entry, generation):
        await asyncio.sleep(self.reconnect_timeout)
        if self.entries.get(identifier) is entry and entry['generation'] == generation and entry['socket'].closed:
            self.entries.pop(identifier,None)
            entry['ready'].set()
            if entry['run_id']:
                # The existing Server stop owns reservation/sandbox cleanup.
                await self.stop_run(entry['run_id'])

    async def connect(self, request):
        if self.settings is None:
            raise IdentityError('MODEL_SESSIONS_NOT_CONFIGURED',503)
        principal = request[PRINCIPAL]
        identifier = request.headers.get('X-UEnv-Model-Session')
        previous = request.headers.get('X-UEnv-Model-Generation')
        if request.query or bool(identifier) != bool(previous):
            raise IdentityError('MODEL_SESSION_INVALID_RECONNECT',400)
        socket = web.WebSocketResponse(heartbeat=20, max_msg_size=8*1024*1024)
        if identifier:
            entry = self.entries.get(identifier)
            if entry is None or entry['principal'] != principal:
                raise IdentityError('MODEL_SESSION_NOT_FOUND',404)
            if previous != str(entry['generation']) or any(not future.done() for future in entry['pending'].values()):
                raise IdentityError('MODEL_SESSION_RECONNECT_UNSAFE',409)
            self.get_store().authenticate(entry['token'])
            if entry.get('expiry'): entry['expiry'].cancel()
            old_socket = entry['socket']
            entry['socket'] = socket
            entry['generation'] += 1
            await old_socket.close()
        else:
            if len(self.entries) >= 32 or sum(e['principal'].workspace_id == principal.workspace_id for e in self.entries.values()) >= 8:
                raise IdentityError('MODEL_SESSION_CAPACITY',429)
            identifier = uuid4().hex
            endpoint = self.settings['origin'].rstrip('/') + '/api/model-sessions/' + identifier + '/v1'
            entry = {'principal':principal,'token':bearer(request),'socket':socket,'pending':{},
                     'run_id':None,'model':None,'endpoint':endpoint,'count':0,'generations':set(),
                     'generation':1,'ready':asyncio.Event()}
            self.entries[identifier] = entry
        retain = False
        try:
            await socket.prepare(request)
            await socket.send_json({'session_id':identifier,'endpoint':entry['endpoint'],'generation':entry['generation']})
            entry['ready'].set()
            while True:
                message = await socket.receive()
                self.get_store().authenticate(entry['token'])
                if message.type != WSMsgType.TEXT:
                    # aiohttp can label transport EOF as code 1000. Only an
                    # actual CLOSE frame means the peer explicitly ended it.
                    retain = message.type in {WSMsgType.CLOSED,WSMsgType.ERROR} and not any(not f.done() for f in entry['pending'].values())
                    break
                value = message.json()
                self.registry.validate('ModelSessionResponse',value)
                pending = entry['pending'].get(value['request_id'])
                if pending is None or pending.done():
                    raise ValueError('MODEL_SESSION_UNEXPECTED_RESPONSE')
                pending.set_result(value)
        except asyncio.CancelledError:
            # aiohttp may cancel the request handler on abrupt peer loss.
            retain = (request.transport is None or request.transport.is_closing()) and not any(not f.done() for f in entry['pending'].values())
            raise
        except (ValueError,IdentityError):
            await socket.close(code=1008,message=b'MODEL_SESSION_REJECTED')
        finally:
            # A newer transport may already own the same endpoint. The old
            # handler must not remove it or deliver old replies into it.
            if entry['socket'] is socket:
                entry['ready'].clear()
                if retain and not self.closing:
                    expiry = asyncio.create_task(self._expire(identifier,entry,entry['generation']))
                    entry['expiry'] = expiry
                    self.expirations.add(expiry)
                    def finished(task):
                        self.expirations.discard(task)
                        if not task.cancelled() and task.exception():
                            import logging
                            logging.getLogger(__name__).error('Model session expiry cleanup failed',exc_info=task.exception())
                    expiry.add_done_callback(finished)
                else:
                    self.entries.pop(identifier,None)
                    entry['ready'].set()
                for pending in entry['pending'].values():
                    if not pending.done(): pending.set_exception(ConnectionError('MODEL_SESSION_DISCONNECTED'))
            await socket.close()
        return socket

    async def relay(self, request):
        self.authorize_worker(request)
        entry = self.entries.get(request.match_info['session_id'])
        if entry is None or not entry['run_id']:
            raise IdentityError('MODEL_SESSION_NOT_FOUND',404)
        if entry['socket'].closed:
            entry['ready'].clear()
        try:
            await asyncio.wait_for(entry['ready'].wait(),timeout=self.reconnect_timeout)
        except TimeoutError:
            raise IdentityError('MODEL_SESSION_RECONNECT_TIMEOUT',503) from None
        if self.entries.get(request.match_info['session_id']) is not entry or entry['socket'].closed:
            raise IdentityError('MODEL_SESSION_NOT_FOUND',404)
        self.get_store().authenticate(entry['token'])
        record = await self.run_record(entry['run_id'])
        if record['run'].get('workspace_id') != entry['principal'].workspace_id or record['stop_requested']:
            raise IdentityError('MODEL_SESSION_RUN_UNAVAILABLE',409)
        raw = await request.read()
        if len(raw)>8*1024*1024: raise ValueError('MODEL_REQUEST_TOO_LARGE')
        payload = json.loads(raw)
        model = entry['model']
        if not isinstance(payload,dict) or payload.get('model') != model['model_id']:
            raise IdentityError('MODEL_SESSION_MODEL_MISMATCH',403)
        generation_config = model['generation']
        if (set(payload)-{'model','messages','temperature','top_p','max_tokens','seed','stop','training','tools'}
                or any(payload.get(k) != generation_config[k] for k in ('temperature','top_p'))
                or type(payload.get('max_tokens')) is not int
                or not 1 <= payload['max_tokens'] <= generation_config['max_output_tokens']
                or payload.get('stop',[]) != generation_config['stop']):
            raise IdentityError('MODEL_SESSION_GENERATION_MISMATCH',403)
        if len(entry['pending'])>=8 or entry['count']>=10000:
            raise IdentityError('MODEL_SESSION_CAPACITY',429)
        generation = request.headers.get('X-UEnv-Generation-ID','')
        if payload.get('training') != entry.get('training') or (entry.get('training') and not generation):
            raise IdentityError('MODEL_SESSION_TRAINING_MISMATCH',403)
        if generation and generation in entry['generations']:
            raise IdentityError('MODEL_GENERATION_ALREADY_DISPATCHED',409)
        if generation: entry['generations'].add(generation)
        frame = {'request_id':uuid4().hex,'generation_id':generation,'payload':payload}
        self.registry.validate('ModelSessionRequest',frame)
        future = asyncio.get_running_loop().create_future()
        entry['pending'][frame['request_id']] = future
        entry['count'] += 1
        try:
            await entry['socket'].send_json(frame)
            value = await asyncio.wait_for(future,timeout=900)
            self.get_store().authenticate(entry['token'])
            latest=await self.run_record(entry['run_id'])
            if latest['stop_requested']: raise IdentityError('MODEL_SESSION_RUN_UNAVAILABLE',409)
            return web.json_response(value['payload'],status=value['status'])
        except (TimeoutError,ConnectionError):
            raise web.HTTPBadGateway(text='MODEL_SESSION_OUTCOME_UNKNOWN') from None
        finally:
            entry['pending'].pop(frame['request_id'],None)

    async def close(self, app):
        self.closing = True
        for task in self.expirations: task.cancel()
        if self.expirations: await asyncio.gather(*self.expirations,return_exceptions=True)
        for entry in list(self.entries.values()): await entry['socket'].close()
        self.entries.clear()
