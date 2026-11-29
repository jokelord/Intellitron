"""The three exact browser authorization endpoints; global middleware owns trust."""
import json
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from backend.security.sessions import COOKIE_NAME, AccessDenied
from backend.security.accounts import AccountID

router = APIRouter(prefix='/auth', tags=['access'])


class LoginBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: AccountID
    token: str | None = Field(default=None, max_length=4096, strict=True, repr=False)
    password: str | None = Field(default=None, max_length=4096, strict=True, repr=False)

    @model_validator(mode='before')
    @classmethod
    def exactly_one_secret(cls, value):
        if not isinstance(value, dict) or set(value) not in (
            {'id', 'token'}, {'id', 'password'}
        ):
            raise ValueError('login requires exactly one secret field')
        if not isinstance(value.get('token', value.get('password')), str):
            raise ValueError('login secret must be a string')
        return value

    @property
    def secret(self) -> str:
        return self.token if self.token is not None else self.password


def _response(admission, status_code=200):
    return JSONResponse(admission.as_status(), status_code=status_code, headers={'Cache-Control':'no-store'})


@router.get('/status')
async def status(request: Request):
    return _response(request.state.access_admission)


@router.post('/login')
async def login(request: Request):
    runtime = request.app.state.access_security_runtime
    try:
        body = LoginBody.model_validate(json.loads(await request.body()))
    except (ValueError, ValidationError, UnicodeError):
        return JSONResponse({'error':'invalid_login_request'}, status_code=400, headers={'Cache-Control':'no-store'})
    ip = request.state.access_admission.client_ip
    prior_cookie = getattr(request.state, 'access_cookie', None)
    try:
        session_id = await runtime.login_async(
            ip, body.id, body.secret, replace_session_id=prior_cookie
        )
    except AccessDenied as exc:
        return JSONResponse({'error':exc.code}, status_code=exc.status_code, headers={'Cache-Control':'no-store'})
    response = _response(runtime.admit(ip, session_id))
    response.set_cookie(COOKIE_NAME, session_id, max_age=runtime.config.sessions.absolute_ttl_seconds,
                        secure=True, httponly=True, samesite='strict', path='/')
    return response


@router.post('/logout')
async def logout(request: Request):
    runtime = request.app.state.access_security_runtime
    admission = request.state.access_admission
    runtime.logout(request.state.access_cookie)
    response = _response(runtime.admit(admission.client_ip, None))
    response.delete_cookie(COOKIE_NAME, secure=True, httponly=True, samesite='strict', path='/')
    return response
