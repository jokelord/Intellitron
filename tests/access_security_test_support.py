"""Opt-in authenticated clients for existing real-main-app regression tests."""
from access_security_account_ids import ACCOUNT_ID
from dataclasses import dataclass
import hashlib
import secrets
from fastapi.testclient import TestClient
from backend.security.config import load_credentials, load_gateway_secret, load_security_config
from backend.security.sessions import AccessSecurityRuntime, COOKIE_NAME
from test_access_security_config import security_data, write_config


@dataclass
class AuthorizedTestAccess:
    runtime: AccessSecurityRuntime
    headers: dict[str,str]
    monkeypatch: object
    base_url: str = 'https://192.168.1.88:8443'

    def install(self,app):
        self.monkeypatch.setattr(app.state,'access_security_runtime',self.runtime,raising=False)

    def client(self,app):
        self.install(app)
        return TestClient(app,base_url=self.base_url,headers=self.headers,client=('127.0.0.1',12345))


def provision_test_access(tmp_path,monkeypatch):
    """Create private test files; inject a real policy + token-bound runtime."""
    data=security_data(); data['access']['bypass_ips']=[]
    cfg=load_security_config(write_config(tmp_path,data),tmp_path)
    directory=cfg.access.credentials_file.parent
    directory.mkdir(parents=True,mode=0o700)
    token=secrets.token_urlsafe(32); secret=secrets.token_urlsafe(32)
    cfg.access.credentials_file.write_text('credentials:\n- ip: 8daee8fa-3228-4e4d-8b46-61c78be766aa\n  token_sha256: '+hashlib.sha256(token.encode()).hexdigest()+'\n')
    cfg.access.credentials_file.chmod(0o600)
    cfg.gateway.shared_secret_file.write_text(secret+'\n'); cfg.gateway.shared_secret_file.chmod(0o600)
    runtime=AccessSecurityRuntime(cfg,credentials=load_credentials(cfg),gateway_secret=load_gateway_secret(cfg))
    sid=runtime.login('192.168.1.21',ACCOUNT_ID,token)
    return AuthorizedTestAccess(runtime,{
        'host':'192.168.1.88:8443','origin':'https://192.168.1.88:8443',
        'x-llm-client-ip':'192.168.1.21','x-llm-gateway-key':secret,
        'cookie':COOKIE_NAME+'='+sid,
    },monkeypatch)
