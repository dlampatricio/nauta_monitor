import json

from nauta_monitor.client import AccessSession
from nauta_monitor.config import Config
from nauta_monitor.platform.linux import access_control


def test_access_state_is_private_and_can_be_loaded(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    session = AccessSession("user@nauta.com.cu", "csrf", "10.0.0.4", "uuid")

    access_control._save_session(session)

    path = tmp_path / "nauta-monitor/access.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text())["username"] == session.username
    assert access_control._load_session() == session


def test_connect_is_idempotent_for_a_registered_session(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    session = AccessSession("user@nauta.com.cu", "csrf", "10.0.0.4", "uuid")
    access_control._save_session(session)
    progress = []

    class Client:
        def __init__(self, interface=None):
            pass

        def is_connected(self):
            return True

    monkeypatch.setattr(access_control, "SecurePortalClient", Client)
    monkeypatch.setattr(
        access_control,
        "load_config",
        lambda _: Config(username=session.username, password="secret"),
    )

    assert access_control.connect(progress=progress.append)
    assert "sesión de navegación activa" in progress[-1]
