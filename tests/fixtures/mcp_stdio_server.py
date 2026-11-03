"""Deterministic real JSON-RPC fixture: no network or external MCP services."""
import json
import os
import subprocess
import sys
import threading
import time

mode=sys.argv[1] if len(sys.argv)>1 else 'normal'
write_lock=threading.Lock(); stopped={}; value=0
schema={'type':'object','properties':{'value':{'type':['integer','string']},'seconds':{'type':'number'}},'additionalProperties':False}
names=['state','echo','wait','no_reply','error','structured','bad_output','media','links','spawn']
tools=[{'name':name,'description':'Complete description '+name,'inputSchema':schema,**({'outputSchema':{'type':'object','required':['answer'],'properties':{'answer':{'type':'integer'}}}} if name in ('structured','bad_output') else {})} for name in names]

def send(message):
    with write_lock:
        sys.stdout.write(json.dumps(message)+'\n');sys.stdout.flush()

def response(rid,result): send({'jsonrpc':'2.0','id':rid,'result':result})

def call(rid,params):
    global value
    name=params['name']; args=params.get('arguments',{}); stop=stopped.setdefault(rid,threading.Event())
    if name in ('wait','no_reply'):
        stop.wait(args.get('seconds',10))
        if stop.is_set():
            if name=='no_reply': return
            response(rid,{'isError':True,'content':[{'type':'text','text':'cancelled and cleaned'}]}); return
    if name=='state':
        if os.environ.get('MCP_CHANGE_FILE') and args.get('value')=='change':
            open(os.environ['MCP_CHANGE_FILE'],'w').close()
            send({'jsonrpc':'2.0','method':'notifications/tools/list_changed'})
        if 'value' in args: value=args['value']
        result={'content':[{'type':'text','text':str(value)}]}
    elif name=='error': result={'isError':True,'content':[{'type':'text','text':'diagnostic one'},{'type':'text','text':'diagnostic two'}],'structuredContent':{'reason':'failed'}}
    elif name=='structured': result={'content':[],'structuredContent':{'answer':42}}
    elif name=='bad_output': result={'content':[{'type':'text','text':'retain me'}],'structuredContent':{'answer':'wrong'}}
    elif name=='media': result={'content':[{'type':'image','data':'AAAA','mimeType':'image/png'}]}
    elif name=='links': result={'content':[{'type':'resource_link','uri':'file:///never-fetch','name':'link'}]}
    elif name=='spawn':
        child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],start_new_session=True)
        result={'content':[{'type':'text','text':str(child.pid)}]}
    else: result={'content':[{'type':'text','text':json.dumps(args)},{'type':'text','text':'second'}]}
    response(rid,result)

for line in sys.stdin:
    m=json.loads(line); method=m.get('method'); rid=m.get('id')
    if method=='initialize':
        if mode=='hang_start' or (os.environ.get('MCP_HANG_START_FILE') and os.path.exists(os.environ['MCP_HANG_START_FILE'])): time.sleep(60)
        response(rid,{'protocolVersion':'2025-11-25','capabilities':{'tools':{'listChanged':True}},'serverInfo':{'name':'fixture','version':'1'}})
    elif method=='tools/list':
        if mode=='malformed':
            sys.stdout.write('{bad json}\n');sys.stdout.flush();continue
        if mode=='oversize':
            sys.stdout.write('x'*10000);sys.stdout.flush();continue
        cursor=m.get('params',{}).get('cursor')
        if mode=='empty': response(rid,{'tools':[]})
        elif mode=='loop': response(rid,{'tools':[],'nextCursor':'same'})
        else:
            chosen=tools
            if mode=='changed' and os.environ.get('MCP_CHANGE_FILE') and os.path.exists(os.environ['MCP_CHANGE_FILE']): chosen=tools+[{'name':'new','inputSchema':{'type':'object'}}]
            response(rid,{'tools':chosen[5:] if cursor else chosen[:5],**({} if cursor else {'nextCursor':'next'})})
    elif method=='tools/call': threading.Thread(target=call,args=(rid,m['params']),daemon=True).start()
    elif method=='notifications/cancelled': stopped.setdefault(m['params']['requestId'],threading.Event()).set()
    elif rid is not None: send({'jsonrpc':'2.0','id':rid,'error':{'code':-32601,'message':'unsupported'}})
