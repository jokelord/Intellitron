"""Pure ASGI admission before every HTTP/WS route and business side effect."""
import asyncio
from ipaddress import ip_address
import json
from .policy import (canonical_client_ipv4, is_allowed_lan, is_local_admin_source,
                     local_http_authorities, valid_host, valid_origin)
from .sessions import AccessDenied, AccessSecurityRuntime, COOKIE_NAME

_AUTH_EXEMPTIONS = {('GET','/auth/status'), ('POST','/auth/login'), ('POST','/auth/logout')}


def _headers(scope):
    values = {}
    for key, value in scope.get('headers', ()):
        key = key.lower()
        values.setdefault(key, []).append(value.decode('latin1'))
    return values


def _single(headers, key):
    values = headers.get(key, ())
    if len(values) != 1:
        raise AccessDenied(403, 'gateway_rejected')
    return values[0]


def _cookie(headers):
    # Multiple Cookie lines are valid in HTTP/2, but a duplicate authorization cookie is not.
    cookies = [item.strip().partition('=') for line in headers.get(b'cookie', ()) for item in line.split(';')]
    matches = [value for name, sep, value in cookies if name == COOKIE_NAME and sep]
    if len(matches) != 1:
        return None
    value = matches[0]
    if len(value) != 43 or any(character not in 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_' for character in value):
        return None
    return value


class AccessSecurityMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        kind = scope.get('type')
        if kind not in ('http', 'websocket'):
            await self.app(scope, receive, send)
            return
        headers = _headers(scope)
        if scope.get('path') == '/internal/healthz':
            client = scope.get('client')
            try:
                local = client and ip_address(client[0]).version == 4 and ip_address(client[0]).is_loopback
            except ValueError:
                local = False
            foreign = any(key == b'forwarded' or key.startswith(b'x-forwarded-') or key in
                          (b'x-real-ip',b'x-llm-client-ip',b'x-llm-gateway-key') for key in headers)
            if kind == 'http' and scope.get('method') in ('GET','HEAD') and local and not foreign:
                await self.app(scope, receive, send)
            else:
                await self._reject(kind, send, 403, 'gateway_rejected')
            return
        runtime = getattr(scope.get('app').state, 'access_security_runtime', None) if scope.get('app') else None
        if not isinstance(runtime, AccessSecurityRuntime):
            await self._reject(kind, send, 503, 'security_unavailable')
            return
        try:
            if any(key == b'forwarded' or key.startswith(b'x-forwarded-') or key == b'x-real-ip' for key in headers):
                raise AccessDenied(403, 'gateway_rejected')
            client = scope.get('client')
            local_peer = client and ip_address(client[0]).version == 4 and ip_address(client[0]).is_loopback
            gateway_identity = b'x-llm-gateway-key' in headers or b'x-llm-client-ip' in headers
            local_hosts = local_http_authorities(runtime.local_frontend_port) | local_http_authorities(runtime.local_backend_port)
            local = (runtime.config.access.local_admin_bypass and local_peer and not gateway_identity
                     and _single(headers,b'host') in local_hosts)
            origin_required = kind == 'websocket' or scope.get('method') not in ('GET','HEAD','OPTIONS')
            if local:
                # A browser cannot choose the TCP peer. Never accept a claimed
                # source IP or a gateway key on this independent local channel.
                ip = str(ip_address(client[0]))
                if origin_required or b'origin' in headers:
                    origins = {'http://' + host for host in local_http_authorities(runtime.local_frontend_port)}
                    if _single(headers,b'origin') not in origins:
                        raise AccessDenied(403,'origin_rejected')
                cookie = None
            else:
                if not client or client[0] != runtime.config.gateway.trusted_peer_ipv4:
                    raise AccessDenied(403, 'gateway_rejected')
                if not runtime.gateway_matches(_single(headers,b'x-llm-gateway-key')):
                    raise AccessDenied(403, 'gateway_rejected')
                ip = canonical_client_ipv4(_single(headers,b'x-llm-client-ip'))
                if not (is_allowed_lan(runtime.config,ip) or is_local_admin_source(runtime.config,ip)) or not valid_host(runtime.config,_single(headers,b'host')):
                    raise AccessDenied(403, 'gateway_rejected')
                if (origin_required or b'origin' in headers) and not valid_origin(runtime.config,_single(headers,b'origin')):
                    raise AccessDenied(403,'origin_rejected')
                cookie = _cookie(headers)
            admission = runtime.admit(ip,cookie)
            exempt = kind == 'http' and (scope.get('method'),scope.get('path')) in _AUTH_EXEMPTIONS
            if not admission.authenticated and not exempt:
                raise AccessDenied(401,'authentication_required')
        except (ValueError, AccessDenied) as exc:
            status, code = (exc.status_code,exc.code) if isinstance(exc,AccessDenied) else (403,'gateway_rejected')
            await self._reject(kind,send,status,code)
            return
        scope.setdefault('state',{}).update(access_admission=admission,access_cookie=cookie)
        if kind == 'http' and (scope.get('method'),scope.get('path')) == ('POST','/auth/login'):
            body = bytearray()
            for value in headers.get(b'content-length', ()):
                try:
                    if int(value) < 0 or int(value) > runtime.config.login.max_body_bytes:
                        raise AccessDenied(413,'request_body_too_large')
                except (ValueError,AccessDenied):
                    await self._reject(kind,send,413,'request_body_too_large')
                    return
            while True:
                message = await receive()
                if message['type'] == 'http.disconnect':
                    return
                if message['type'] != 'http.request':
                    continue
                chunk = message.get('body',b'')
                if len(body) + len(chunk) > runtime.config.login.max_body_bytes:
                    await self._reject(kind,send,413,'request_body_too_large')
                    return
                body.extend(chunk)
                if not message.get('more_body',False):
                    break
            delivered = False
            async def buffered_receive():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {'type':'http.request','body':bytes(body),'more_body':False}
                return await receive()
            await self.app(scope,buffered_receive,send)
            return
        if admission.method == 'token':
            await self._with_recheck(scope,receive,send,runtime,admission)
        else:
            await self.app(scope,receive,send)

    async def _with_recheck(self,scope,receive,send,runtime,admission):
        # The downstream task owns only this transport. Hub producers are independently owned.
        connected = asyncio.Event()
        send_lock = asyncio.Lock()
        revoked = False
        terminal = False
        async def tracked_send(message):
            nonlocal terminal
            async with send_lock:
                if revoked or terminal:
                    return
                # A send can commit to the transport before its await returns.
                # Reserve terminal state before awaiting so cancellation cannot
                # cause a second close/final body after a partially completed send.
                if message['type'] == 'websocket.close' or (
                    message['type'] == 'http.response.body' and not message.get('more_body', False)
                ):
                    terminal = True
                await send(message)
                if message['type'] == 'websocket.accept':
                    connected.set()
                elif message['type'] == 'http.response.start' and any(
                    name.lower() == b'content-type' and value.lower().startswith(b'text/event-stream')
                    for name,value in message.get('headers',())
                ):
                    connected.set()
        async def watch():
            await connected.wait()
            while True:
                await asyncio.sleep(runtime.config.sessions.connection_recheck_seconds)
                if not runtime.admit(admission.client_ip,admission.session_id).authenticated:
                    return
        application = asyncio.create_task(self.app(scope,receive,tracked_send))
        watcher = asyncio.create_task(watch())
        try:
            done,_ = await asyncio.wait((application,watcher),return_when=asyncio.FIRST_COMPLETED)
            if application in done:
                await application
            else:
                await watcher
                revoked = True
                application.cancel()
                # Let in-flight transport sends and cancellation cleanup settle
                # before the middleware sends its own terminal frame. The task
                # is a subscriber transport, never the independent Hub producer.
                await asyncio.gather(application, return_exceptions=True)
                async with send_lock:
                    if not terminal:
                        terminal = True
                        if scope['type'] == 'websocket':
                            await send({'type':'websocket.close','code':1008,'reason':'authorization expired'})
                        else:
                            await send({'type':'http.response.body','body':b'','more_body':False})
        finally:
            for task in (application,watcher):
                if not task.done():
                    task.cancel()
            await asyncio.gather(application,watcher,return_exceptions=True)

    @staticmethod
    async def _reject(kind,send,status,code):
        if kind == 'websocket':
            await send({'type':'websocket.close','code':1008})
            return
        body = json.dumps({'error':code}).encode()
        await send({'type':'http.response.start','status':status,'headers':[
            (b'content-type',b'application/json'),(b'content-length',str(len(body)).encode()),
            (b'cache-control',b'no-store')]})
        await send({'type':'http.response.body','body':body})
