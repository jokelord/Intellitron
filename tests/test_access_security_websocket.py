"""Authorization owns subscriptions, never the independent Session Hub producer."""
from access_security_account_ids import ACCOUNT_ID
import asyncio
import json
import pytest
from fastapi import FastAPI, WebSocket
from backend.api.asr import create_asr_router
from backend.api.session_hub import router as hub_router
from backend.agent.session_hub import AgentSessionHub
from backend.request_lifecycle import RequestLifecycleRegistry
from backend.session_hub_runtime import SessionHubRuntime, SessionProducerPublisher
from backend.security.middleware import AccessSecurityMiddleware
from test_access_security_sessions import runtime
from test_access_security_http import HEADERS, ORIGIN


def scope_for(app, *, kind='websocket', path='/socket', cookie=None, origin=True):
    headers = dict(HEADERS)
    if origin: headers.update(ORIGIN)
    if cookie: headers['cookie'] = '__Host-llm_access='+cookie
    return {'type':kind,'asgi':{'version':'3.0','spec_version':'2.4'},'app':app,
            'scheme':'wss' if kind=='websocket' else 'https','server':('192.168.1.88',8443),
            'client':('127.0.0.1',12345),'path':path,'raw_path':path.encode(),'root_path':'',
            'query_string':b'','headers':[(key.encode(),value.encode()) for key,value in headers.items()],
            'method':'GET','http_version':'1.1','subprotocols':[]}


async def run_connection(app, scope):
    incoming = asyncio.Queue(); outgoing = asyncio.Queue()
    await incoming.put({'type':'websocket.connect'} if scope['type']=='websocket' else {'type':'http.request','body':b''})
    task = asyncio.create_task(app(scope,incoming.get,outgoing.put))
    return task,outgoing


async def next_message(queue):
    return await asyncio.wait_for(queue.get(),2)


@pytest.mark.asyncio
@pytest.mark.parametrize('origin',[True,False])
async def test_asr_rejects_before_accept_or_hardware(origin):
    app = FastAPI(); obj,_ = runtime(); app.state.access_security_runtime = obj
    class Service:
        async def run_websocket(self, websocket):
            raise AssertionError('unauthorized ASR must never enter hardware service')
    app.state.asr_service = Service(); app.include_router(create_asr_router('/socket'))
    app.add_middleware(AccessSecurityMiddleware)
    task, queue = await run_connection(app,scope_for(app,origin=origin))
    assert await next_message(queue) == {'type':'websocket.close','code':1008}
    await asyncio.wait_for(task,2)


@pytest.mark.asyncio
@pytest.mark.parametrize('invalidate',['logout','expiry'])
async def test_active_websocket_revocation_closes_1008_and_cleans_own_socket(invalidate):
    app = FastAPI(); obj,now = runtime(mutate=lambda d:d['sessions'].update(connection_recheck_seconds=0.01))
    app.state.access_security_runtime = obj; cleaned = asyncio.Event()
    @app.websocket('/socket')
    async def socket(websocket:WebSocket):
        await websocket.accept()
        try: await websocket.receive_text()
        finally: cleaned.set()
    app.add_middleware(AccessSecurityMiddleware)
    sid = obj.login('192.168.1.21',ACCOUNT_ID,'valid-token')
    task,queue = await run_connection(app,scope_for(app,cookie=sid))
    assert (await next_message(queue))['type'] == 'websocket.accept'
    if invalidate == 'logout': obj.logout(sid)
    else: now[0] += 43200
    assert (await next_message(queue))['code'] == 1008
    await asyncio.wait_for(task,2)
    assert cleaned.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('invalidate',['logout','expiry'])
async def test_real_hub_sse_detaches_and_replays_independent_producer(invalidate):
    app = FastAPI(); obj,now = runtime(mutate=lambda d:d['sessions'].update(connection_recheck_seconds=0.01))
    app.state.access_security_runtime = obj
    hub = AgentSessionHub(); hubs = SessionHubRuntime()
    entry = hubs.register(session_id='chat-security',kind='chat',hub=hub)
    app.state.session_hub_runtime = hubs; app.include_router(hub_router)
    app.add_middleware(AccessSecurityMiddleware)
    registry = RequestLifecycleRegistry()
    reservation = registry.reserve(request_id='request-security',request_kind='chat',context_identity='chat-security',payload_fingerprint='a'*64)
    token = hub.claim_producer()
    publisher = SessionProducerPublisher(entry=entry,request_id='request-security',producer_token=token,
        request_lifecycle_registry=registry,reservation_token=reservation.registration_token)
    proceed = asyncio.Event()
    async def producer():
        publisher.accept({'type':'timeline_event','event':{'kind':'turn_started','turn_index':1}})
        publisher.publish({'type':'content','content':'before logout'})
        await proceed.wait()
        publisher.publish({'type':'content','content':'after logout'})
        publisher.finish('completed')
    producing = asyncio.create_task(producer())
    sid = obj.login('192.168.1.21',ACCOUNT_ID,'valid-token')
    path='/v1/session/chat-security/events'
    task,queue = await run_connection(app,scope_for(app,kind='http',path=path,cookie=sid))
    assert (await next_message(queue))['status'] == 200
    frames=[]
    while not any(b'before logout' in frame for frame in frames):
        frames.append((await next_message(queue)).get('body',b''))
    if invalidate == 'logout': obj.logout(sid)
    else: now[0] += 43200
    await asyncio.wait_for(task,2)
    assert hub.subscriber_count == 0
    assert hub.capture_active_producer() is token
    assert not producing.done()
    assert hubs.resolve('chat-security') is entry
    proceed.set(); await producing
    # A new authorized connection uses the real replay endpoint and immutable journal.
    renewed=obj.login('192.168.1.21',ACCOUNT_ID,'valid-token')
    replay,queue = await run_connection(app,scope_for(app,kind='http',path=path,cookie=renewed))
    await asyncio.wait_for(replay,2)
    messages=[]
    while not queue.empty(): messages.append(queue.get_nowait())
    wire=b''.join(message.get('body',b'') for message in messages).decode()
    records=[json.loads(part[6:]) for part in wire.split('\n\n') if part.startswith('data: ')]
    assert [record['type'] for record in records] == ['request_accepted','timeline_event','content','content','done']
    assert records[0]['request_id'] == records[-1]['request_id'] == 'request-security'
    assert records[-1]['status'] == 'completed'
    assert records[3]['content'] == 'after logout'


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['127.0.0.1', '192.168.1.88'])
@pytest.mark.parametrize('enabled', [True, False])
async def test_gateway_local_admin_websocket_needs_no_cookie_only_when_enabled(source, enabled):
    app = FastAPI()
    obj, _ = runtime(mutate=lambda d:d['access'].update(local_admin_bypass=enabled, bypass_ips=[]))
    app.state.access_security_runtime = obj
    @app.websocket('/socket')
    async def socket(websocket:WebSocket):
        await websocket.accept()
        await websocket.close()
    app.add_middleware(AccessSecurityMiddleware)
    scope = scope_for(app)
    scope['headers'] = [(key, source.encode() if key == b'x-llm-client-ip' else value) for key, value in scope['headers']]
    task, queue = await run_connection(app, scope)
    message = await next_message(queue)
    if enabled:
        assert message['type'] == 'websocket.accept'
    else:
        assert message == {'type':'websocket.close', 'code':1008}
    await asyncio.wait_for(task, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['origin', 'gateway-key', 'forwarded-header', 'peer'])
async def test_local_admin_websocket_preserves_transport_trust_and_origin(case):
    app = FastAPI(); obj, _ = runtime(); app.state.access_security_runtime = obj
    @app.websocket('/socket')
    async def socket(websocket:WebSocket):
        raise AssertionError('invalid local-admin transport must never enter handler')
    app.add_middleware(AccessSecurityMiddleware)
    scope = scope_for(app, origin=case != 'origin')
    scope['headers'] = [(key, b'127.0.0.1' if key == b'x-llm-client-ip' else value) for key, value in scope['headers']]
    if case == 'gateway-key':
        scope['headers'] = [(key,value) for key,value in scope['headers'] if key != b'x-llm-gateway-key']
    elif case == 'forwarded-header':
        scope['headers'].append((b'x-forwarded-for', b'127.0.0.1'))
    elif case == 'peer':
        scope['client'] = ('192.168.1.21',12345)
    task, queue = await run_connection(app, scope)
    assert await next_message(queue) == {'type':'websocket.close','code':1008}
    await asyncio.wait_for(task, 2)
