from __future__ import annotations

import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from nauta_monitor.client import AccessSession, PortalInitError, SecurePortalClient, _InterfaceAdapter

ASSETS = Path(__file__).parent / "assets"


def test_connect_discovers_form_and_submits_login_fields(monkeypatch):
    client = SecurePortalClient(base_url="https://secure.etecsa.net:8443")
    calls = []
    client._session.get = lambda url, **kwargs: SimpleNamespace(
        url="https://secure.etecsa.net:8443/nauta/login",
        text=(ASSETS / "login_page.html").read_text(encoding="utf-8"),
        is_redirect=False,
        headers={},
    )

    def post(url, *, data, timeout, **kwargs):
        calls.append((url, data, timeout))
        return SimpleNamespace(
            url="https://secure.etecsa.net:8443/online.do",
            text="ATTRIBUTE_UUID=uuid123&CSRFHW=csrf",
            is_redirect=False,
            headers={},
        )

    client._session.post = post
    progress = []
    session = client.connect("user@nauta.com.cu", "secret", progress.append)

    assert session == AccessSession(
        username="user@nauta.com.cu",
        csrf_hw="1fe3ee0634195096337177a0994723fb",
        wlan_user_ip="10.190.20.96",
        attribute_uuid="uuid123",
    )
    assert calls[0][0] == "https://secure.etecsa.net:8443//LoginServlet"
    assert calls[0][1]["username"] == "user@nauta.com.cu"
    assert calls[0][1]["password"] == "secret"
    assert calls[0][1]["CSRFHW"] == "1fe3ee0634195096337177a0994723fb"
    assert calls[0][1]["wlanuserip"] == "10.190.20.96"
    assert "confirmó la conexión" in progress[-1]


def test_disconnect_sends_session_identifiers_and_requires_confirmation():
    client = SecurePortalClient(base_url="https://secure.etecsa.net:8443")
    calls = []
    client._session.post = lambda url, *, params, timeout, **kwargs: (
        calls.append((url, params)) or SimpleNamespace(text="SUCCESS")
    )
    session = AccessSession(
        "user@nauta.com.cu", "csrf", "10.0.0.4", "uuid",
        (("sid", "session-cookie", "secure.etecsa.net", "/", True, 1893456000),),
    )

    client.disconnect(session)

    assert client._session.cookies.get("sid") == "session-cookie"
    assert calls == [(
        "https://secure.etecsa.net:8443/LogoutServlet",
        {
            "CSRFHW": "csrf",
            "username": "user@nauta.com.cu",
            "ATTRIBUTE_UUID": "uuid",
            "wlanuserip": "10.0.0.4",
        },
    )]


def test_connect_submits_captive_redirect_form_before_login():
    client = SecurePortalClient()
    redirect_page = """
      <form action="/nauta_etecsa/LoginURL/prepare" id="redirect" method="post">
        <input type="hidden" name="redirectToken" value="token">
      </form>
    """
    login_page = (ASSETS / "login_page.html").read_text(encoding="utf-8")
    responses = iter((
        SimpleNamespace(url="https://secure.etecsa.net:8443/redirect", text=redirect_page,
                        is_redirect=False, headers={}),
        SimpleNamespace(url="https://secure.etecsa.net:8443/login", text=login_page,
                        is_redirect=False, headers={}),
        SimpleNamespace(
            url="https://secure.etecsa.net:8443/online.do",
            text="ATTRIBUTE_UUID=uuid456&CSRFHW=csrf",
            is_redirect=False,
            headers={},
        ),
    ))
    get_calls = []
    client._session.get = lambda url, **kwargs: (get_calls.append(("get", url)) or next(responses))
    posts = []

    def post(url, *, data, timeout, **kwargs):
        posts.append((url, data))
        return next(responses)

    client._session.post = post
    result = client.connect("u", "p")

    assert result.attribute_uuid == "uuid456"
    assert get_calls == [("get", "http://www.cubadebate.cu/")]
    assert posts[0] == (
        "https://secure.etecsa.net:8443/nauta_etecsa/LoginURL/prepare",
        {"redirectToken": "token"},
    )
    assert posts[1][1]["username"] == "u"
    assert posts[1][1]["password"] == "p"


def test_connect_refuses_to_send_credentials_to_a_foreign_form_action():
    client = SecurePortalClient()
    client._session.get = lambda url, **kwargs: SimpleNamespace(
        url="https://secure.etecsa.net:8443/login",
        text="""
          <form id="formulario" action="https://attacker.example/login">
            <input name="username" value="">
            <input name="password" value="">
            <input name="CSRFHW" value="csrf">
            <input name="wlanuserip" value="10.0.0.2">
          </form>
        """,
        is_redirect=False,
        headers={},
    )
    client._session.post = lambda *args, **kwargs: pytest.fail("no se deben enviar credenciales")

    with pytest.raises(PortalInitError, match="portal seguro"):
        client.connect("user", "secret")


def test_connection_check_does_not_follow_redirects_to_other_https_sites():
    client = SecurePortalClient()
    client._session.get = lambda url, **kwargs: SimpleNamespace(
        url="http://www.cubadebate.cu/",
        is_redirect=True,
        headers={"Location": "https://www.cubadebate.cu/"},
    )

    assert client.is_connected()


def test_captive_detection_refuses_non_etecsa_redirects():
    client = SecurePortalClient()
    client._session.get = lambda url, **kwargs: SimpleNamespace(
        url="http://www.cubadebate.cu/",
        text="",
        is_redirect=True,
        headers={"Location": "https://attacker.example/login"},
    )
    client._session.post = lambda *args, **kwargs: pytest.fail("no se deben enviar credenciales")

    with pytest.raises(PortalInitError, match="portal seguro"):
        client.connect("user", "secret")


@pytest.mark.skipif(
    not hasattr(socket, "SO_BINDTODEVICE"),
    reason="SO_BINDTODEVICE solo está disponible en Linux",
)
def test_http_adapter_binds_the_captive_portal_check_to_the_configured_interface():
    adapter = _InterfaceAdapter(interface="wlo1")
    try:
        socket_options = adapter.poolmanager.connection_pool_kw["socket_options"]
        assert (
            socket.SOL_SOCKET,
            socket.SO_BINDTODEVICE,
            b"wlo1\0",
        ) in socket_options
    finally:
        adapter.close()
