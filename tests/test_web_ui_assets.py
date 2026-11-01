"""Configured image files use authenticated URLs, never a general file API."""
from dataclasses import replace
import re

import pytest
from fastapi.testclient import TestClient

from backend.config import ConfigLoader, WebUIConfig
from backend.security.sessions import AccessSecurityRuntime
import backend.main as main_mod


def image_config(*, user='', assistant='', welcome=''):
    current = ConfigLoader().load(reload=True)
    return replace(current, web_ui=WebUIConfig(
        message_avatar={'user_image_path':user, 'assistant_image_path':assistant, 'size_px':32},
        vision_welcome={'title':'欢迎', 'description':'说明', 'icon_image_path':welcome},
    ))


def test_config_returns_fetchable_web_ui_asset_urls_without_mutating_raw_config(monkeypatch, tmp_path, access_security):
    images = [tmp_path/name for name in ('me.jpg', 'assistant.png', 'welcome.webp')]
    for index, image in enumerate(images):
        image.write_bytes(f'image-{index}'.encode())
    replacement = image_config(user=str(images[0]), assistant=str(images[1]), welcome=str(images[2]))
    before_avatar = replacement.web_ui.message_avatar.copy()
    before_welcome = replacement.web_ui.vision_welcome.copy()
    monkeypatch.setattr(main_mod, 'reload_config', lambda:replacement)
    client = access_security.client(main_mod.app)
    response = client.get('/config')
    assert response.status_code == 200
    components = response.json()['webUI']['components']
    urls = [components['message_avatar']['user_image_path'],
            components['message_avatar']['assistant_image_path'],
            components['vision_welcome']['icon_image_path']]
    for index, url in enumerate(urls):
        assert re.fullmatch(r'/v1/webui/assets/[0-9a-f]{24}', url)
        fetched = client.get(url)
        assert fetched.status_code == 200
        assert fetched.content == images[index].read_bytes()
        assert fetched.headers['content-type'].startswith('image/')
    assert replacement.web_ui.message_avatar == before_avatar
    assert replacement.web_ui.vision_welcome == before_welcome
    assert str(tmp_path) not in str(components)


@pytest.mark.parametrize(('configured', 'relative_file'), [
    ('images/avatar.jpg', 'images/avatar.jpg'),
    ('frontend/public/avatar.jpg', 'frontend/public/avatar.jpg'),
    ('avatar.jpg', 'frontend/public/avatar.jpg'),
])
def test_configured_relative_files_and_public_files_use_same_asset_api(monkeypatch, tmp_path, access_security, configured, relative_file):
    image = tmp_path/relative_file
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b'configured-public-image')
    replacement = image_config(assistant=configured)
    monkeypatch.setattr(main_mod, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(main_mod, 'reload_config', lambda:replacement)
    client = access_security.client(main_mod.app)
    url = client.get('/config').json()['webUI']['components']['message_avatar']['assistant_image_path']
    assert re.fullmatch(r'/v1/webui/assets/[0-9a-f]{24}', url)
    assert client.get(url).content == b'configured-public-image'


@pytest.mark.parametrize(('configured', 'expected'), [
    ('public/avatar.jpg', '/avatar.jpg'),
    ('public/avatar.jpg?v=1#preview', '/avatar.jpg?v=1#preview'),
    ('public/avatar%20icon.jpg', '/avatar%20icon.jpg'),
])
def test_public_prefixed_paths_preserve_existing_static_url_semantics(monkeypatch, tmp_path, access_security, configured, expected):
    public = tmp_path/'frontend/public'
    public.mkdir(parents=True)
    (public/'avatar.jpg').write_bytes(b'public-image')
    (public/'avatar icon.jpg').write_bytes(b'public-image')
    replacement = image_config(user=configured, assistant=configured, welcome=configured)
    monkeypatch.setattr(main_mod, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(main_mod, 'reload_config', lambda:replacement)
    response = access_security.client(main_mod.app).get('/config')
    assert response.status_code == 200
    components = response.json()['webUI']['components']
    assert components['message_avatar']['user_image_path'] == expected
    assert components['message_avatar']['assistant_image_path'] == expected
    assert components['vision_welcome']['icon_image_path'] == expected
    assert replacement.web_ui.message_avatar['user_image_path'] == configured
    assert replacement.web_ui.vision_welcome['icon_image_path'] == configured


@pytest.mark.parametrize('configured', ['public/missing.jpg', 'public/../private.jpg', 'public/%2e%2e/private.jpg', 'public/escape.jpg'])
def test_public_prefixed_paths_do_not_allow_missing_or_outside_public_files(monkeypatch, tmp_path, configured):
    public = tmp_path/'frontend/public'
    public.mkdir(parents=True)
    private = tmp_path/'frontend/private.jpg'
    private.write_bytes(b'private-image')
    (public/'escape.jpg').symlink_to(private)
    monkeypatch.setattr(main_mod, 'PROJECT_ROOT', tmp_path)
    components = main_mod._serialize_web_ui_components(image_config(assistant=configured))
    assert components['message_avatar']['assistant_image_path'] is None


@pytest.mark.parametrize('value', [
    '/v1/webui/assets/0123456789abcdef01234567',
    '/api/backend/v1/webui/assets/0123456789abcdef01234567',
    'https://images.example/avatar.png', 'http://images.example/avatar.png',
    '//images.example/avatar.png', 'data:image/png;base64,ZXhhbXBsZQ==', 'blob:https://example.test/image',
])
def test_existing_web_url_semantics_are_preserved(monkeypatch, value):
    replacement = image_config(user=value, assistant=value, welcome=value)
    serialized = main_mod._serialize_web_ui_components(replacement)
    assert serialized['message_avatar']['user_image_path'] == value
    assert serialized['message_avatar']['assistant_image_path'] == value
    assert serialized['vision_welcome']['icon_image_path'] == value


@pytest.mark.parametrize('value', [
    '/var/private/missing-avatar.png', 'images/missing-avatar.png',
    '/var/private/invalid\0avatar.png',
    'C:\\private\\missing-avatar.png', 'C:/private/missing-avatar.png',
])
def test_config_omits_unresolved_filesystem_references(monkeypatch, tmp_path, access_security, value):
    replacement = image_config(user=value, assistant=value, welcome=value)
    monkeypatch.setattr(main_mod, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(main_mod, 'reload_config', lambda:replacement)
    response = access_security.client(main_mod.app).get('/config')
    assert response.status_code == 200
    components = response.json()['webUI']['components']
    assert components['message_avatar']['user_image_path'] is None
    assert components['message_avatar']['assistant_image_path'] is None
    assert components['vision_welcome']['icon_image_path'] is None
    assert replacement.web_ui.message_avatar['user_image_path'] == value
    assert replacement.web_ui.vision_welcome['icon_image_path'] == value


@pytest.mark.parametrize('value', ['/qwen.png', '/qwen.png?v=1#preview', '/qwen%20icon.png'])
def test_public_root_url_is_retained_only_when_backed_by_public_file(monkeypatch, tmp_path, value):
    public = tmp_path/'frontend/public'
    public.mkdir(parents=True)
    (public/'qwen.png').write_bytes(b'public-image')
    (public/'qwen icon.png').write_bytes(b'public-image')
    outside = tmp_path/'private.png'
    outside.write_bytes(b'private-image')
    (public/'escape.png').symlink_to(outside)
    monkeypatch.setattr(main_mod, 'PROJECT_ROOT', tmp_path)
    replacement = image_config(user=value, assistant='/missing.png', welcome='/escape.png')
    components = main_mod._serialize_web_ui_components(replacement)
    assert components['message_avatar']['user_image_path'] == value
    assert components['message_avatar']['assistant_image_path'] is None
    assert components['vision_welcome']['icon_image_path'] is None


@pytest.mark.parametrize('deleted', [False, True])
def test_config_does_not_return_local_path_when_registry_or_file_changes(monkeypatch, tmp_path, access_security, deleted):
    image = tmp_path/'avatar.png'
    image.write_bytes(b'image')
    replacement = image_config(assistant=str(image))
    original_registry = main_mod._web_ui_asset_registry
    def changed_registry(current):
        registry = original_registry(current)
        if deleted:
            image.unlink()
            return registry
        return {}
    monkeypatch.setattr(main_mod, '_web_ui_asset_registry', changed_registry)
    monkeypatch.setattr(main_mod, 'reload_config', lambda:replacement)
    response = access_security.client(main_mod.app).get('/config')
    assert response.status_code == 200
    assert response.json()['webUI']['components']['message_avatar']['assistant_image_path'] is None
    assert str(image) not in response.text


def test_asset_endpoint_uses_current_config_allowlist_and_revokes_old_file(monkeypatch, tmp_path, access_security):
    old = tmp_path/'old.png'; new = tmp_path/'new.png'
    old.write_bytes(b'old-image'); new.write_bytes(b'new-image')
    current = [image_config(assistant=str(old))]
    monkeypatch.setattr(main_mod, 'reload_config', lambda:current[0])
    client = access_security.client(main_mod.app)
    old_url = client.get('/config').json()['webUI']['components']['message_avatar']['assistant_image_path']
    assert client.get(old_url).content == b'old-image'
    current[0] = image_config(assistant=str(new))
    new_url = client.get('/config').json()['webUI']['components']['message_avatar']['assistant_image_path']
    assert new_url != old_url
    assert client.get(new_url).content == b'new-image'
    assert client.get(old_url).status_code == 404


def test_web_ui_assets_require_admission_and_cannot_expose_unconfigured_files(monkeypatch, tmp_path, access_security):
    image = tmp_path/'avatar.png'; image.write_bytes(b'allowed-image')
    secret = tmp_path/'unconfigured-private.txt'; secret.write_bytes(b'PRIVATE_SENTINEL')
    monkeypatch.setattr(main_mod, 'reload_config', lambda:image_config(assistant=str(image)))
    client = access_security.client(main_mod.app)
    url = client.get('/config').json()['webUI']['components']['message_avatar']['assistant_image_path']
    headers = {key:value for key,value in access_security.headers.items() if key != 'cookie'}
    anonymous = TestClient(main_mod.app, base_url=access_security.base_url, headers=headers, client=('127.0.0.1',12345))
    assert anonymous.get(url).status_code == 401
    assert client.get('/v1/webui/assets/'+main_mod._web_ui_asset_id(secret)).status_code == 404
    assert client.get('/v1/webui/assets/not-configured').status_code == 404
    assert client.get('/v1/webui/assets/..%2Funconfigured-private.txt').status_code == 404
    # A query argument cannot turn an allowed image ID into a file-path reader.
    assert client.get(url, params={'path':str(secret)}).content == b'allowed-image'


def test_configured_assets_also_work_through_strict_local_no_gateway_channel(monkeypatch, tmp_path, access_security):
    image = tmp_path/'local.png'; image.write_bytes(b'local-image')
    monkeypatch.setattr(main_mod, 'reload_config', lambda:image_config(welcome=str(image)))
    local_runtime = AccessSecurityRuntime(access_security.runtime.config, credentials={}, gateway_secret=None,
                                          local_frontend_port=13000, local_backend_port=18090)
    monkeypatch.setattr(main_mod.app.state, 'access_security_runtime', local_runtime)
    client = TestClient(main_mod.app, base_url='http://localhost:13000', client=('127.0.0.1',12345))
    url = client.get('/config').json()['webUI']['components']['vision_welcome']['icon_image_path']
    assert re.fullmatch(r'/v1/webui/assets/[0-9a-f]{24}', url)
    assert client.get(url).content == b'local-image'
    assert client.get(url, headers={'origin':'https://evil.example'}).status_code == 403
