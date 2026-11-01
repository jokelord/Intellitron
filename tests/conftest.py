"""Explicit test fixtures. Authorization is opt-in, never an autouse bypass."""
import pytest


@pytest.fixture
def access_security(tmp_path,monkeypatch):
    from access_security_test_support import provision_test_access
    import backend.main as main
    access=provision_test_access(tmp_path,monkeypatch)
    access.install(main.app)
    return access
