from __future__ import annotations

import socket
import ssl
import sys
import re
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit

import urllib3
from urllib3.connection import HTTPConnection

import requests
from bs4 import BeautifulSoup

from requests.adapters import HTTPAdapter

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

from nauta_monitor.parser import AccountInfo, find_error, parse_account_info

BASE_URL = "https://secure.etecsa.net:8443"
CHECK_URL = "http://www.cubadebate.cu/"

_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-419,es;q=0.6",
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
}


class PortalError(Exception):
    pass


class PortalInitError(PortalError):
    pass


class QueryError(PortalError):
    pass


@dataclass
class PortalSession:
    csrf_hw: str
    wlan_user_ip: str


@dataclass
class AccessSession:
    username: str
    csrf_hw: str
    wlan_user_ip: str
    attribute_uuid: str
    cookies: tuple[tuple[str, str, str, str, bool, int | None], ...] = ()


def _etecsa_ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.set_ciphers("DEFAULT@SECLEVEL=0")
    return context


class _EtecsaAdapter(HTTPAdapter):
    def __init__(self, interface: str | None = None):
        self._interface = interface
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        kwargs["ssl_context"] = _etecsa_ssl_context()
        if self._interface:
            kwargs["socket_options"] = _interface_socket_options(self._interface)
        return super().init_poolmanager(*args, **kwargs)


def _interface_socket_options(interface: str) -> list[tuple[int, int, bytes]]:
    if sys.platform != "linux" or not hasattr(socket, "SO_BINDTODEVICE"):
        raise ValueError("La vinculación del portal a una interfaz requiere Linux.")
    socket_options = list(HTTPConnection.default_socket_options or ())
    socket_options.append((
        socket.SOL_SOCKET,
        socket.SO_BINDTODEVICE,
        interface.encode() + b"\0",
    ))
    return socket_options


class _InterfaceAdapter(HTTPAdapter):
    def __init__(self, interface: str | None = None):
        self._interface = interface
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        if self._interface:
            kwargs["socket_options"] = _interface_socket_options(self._interface)
        return super().init_poolmanager(*args, **kwargs)


class SecurePortalClient:
    def __init__(
        self,
        base_url: str | None = None,
        timeout: float = 20.0,
        interface: str | None = None,
    ):
        self._base_url = (base_url or BASE_URL).rstrip("/")
        self._query_servlet = f"{self._base_url}/EtecsaQueryServlet"
        self._session = requests.Session()
        self._session.headers.update(_HEADERS)
        self._session.verify = False
        self._session.mount("http://", _InterfaceAdapter(interface=interface))
        self._session.mount("https://", _EtecsaAdapter(interface=interface))
        self._timeout = timeout

    def init_session(self) -> PortalSession:
        try:
            response = self._session.get(self._base_url, timeout=self._timeout)
        except requests.RequestException as exc:
            raise PortalInitError(f"No se pudo acceder a {self._base_url}: {exc}") from exc
        form = self._extract_form(response.text)
        if form is None:
            raise PortalInitError(
                "No se encontró el formulario de acceso en el portal (¿estás conectado a la red ETECSA?). "
                "Inténtalo con --verbose para inspeccionar la respuesta."
            )
        csrf_hw = form.get("CSRFHW")
        wlan_user_ip = form.get("wlanuserip")
        if not csrf_hw or not wlan_user_ip:
            raise PortalInitError("El formulario del portal no incluye CSRFHW/wlanuserip.")
        return PortalSession(csrf_hw=csrf_hw, wlan_user_ip=wlan_user_ip)

    def query_account(self, username: str, password: str, portal: PortalSession) -> AccountInfo:
        return parse_account_info(self.query_account_raw(username, password, portal))

    def query_account_raw(self, username: str, password: str, portal: PortalSession) -> str:
        data = {
            "username": username,
            "password": password,
            "wlanuserip": portal.wlan_user_ip,
            "CSRFHW": portal.csrf_hw,
            "lang": "",
        }
        try:
            response = self._session.post(self._query_servlet, data=data, timeout=self._timeout)
        except requests.RequestException as exc:
            raise QueryError(f"Fallo al consultar {self._query_servlet}: {exc}") from exc
        error = find_error(response.text)
        if error:
            raise QueryError(f"El portal respondió con un error: {error}")
        return response.text

    def connect(self, username: str, password: str, progress=None) -> AccessSession:
        """Inicia navegación enviando el formulario de login descubierto en el portal."""
        if not username or not password:
            raise PortalInitError("Faltan el usuario o la contraseña de Nauta.")
        if progress:
            progress("Comprobando la red y localizando el portal cautivo…")
        try:
            response = self._get_captive_portal_page()
        except requests.RequestException as exc:
            raise PortalInitError(f"No se pudo detectar el portal cautivo: {exc}") from exc
        if progress:
            progress("Portal seguro de ETECSA detectado.")
        form_data = self._form_details(response.text)
        if form_data is None:
            raise PortalInitError(
                "No se detectó el formulario del portal cautivo. Comprueba que el WiFi ETECSA esté conectado "
                "y que aún no haya una sesión de navegación activa."
            )
        action, data, form_id = form_data
        if form_id != "formulario":
            if not action:
                raise PortalInitError("El formulario previo al login no indica su destino.")
            if progress:
                progress("Completando el formulario de redirección del portal…")
            try:
                response = self._session.post(
                    self._portal_action_url(response.url, action),
                    data=data,
                    timeout=self._timeout,
                    allow_redirects=False,
                )
                response = self._follow_portal_redirects(response)
            except requests.RequestException as exc:
                raise PortalInitError(f"No se pudo completar la preparación del portal: {exc}") from exc
            form_data = self._form_details(response.text, selector="form#formulario")
            if form_data is None:
                raise PortalInitError("No se encontró el formulario de credenciales del portal.")
            action, data, form_id = form_data
        if progress:
            progress("Formulario de credenciales y parámetros de sesión obtenidos.")
        if not action:
            raise PortalInitError("El formulario de inicio no indica su destino.")
        if "username" not in data or "password" not in data:
            raise PortalInitError("El formulario del portal no tiene los campos de usuario y contraseña.")
        csrf_hw = data.get("CSRFHW")
        wlan_user_ip = data.get("wlanuserip")
        if not csrf_hw or not wlan_user_ip:
            raise PortalInitError("El formulario de inicio no incluye CSRFHW/wlanuserip.")
        data.update({
            "CSRFHW": csrf_hw,
            "wlanuserip": wlan_user_ip,
            "username": username,
            "password": password,
        })
        if progress:
            progress("Enviando credenciales al portal ETECSA…")
        try:
            result = self._session.post(
                self._portal_action_url(response.url, action),
                data=data,
                timeout=self._timeout,
                allow_redirects=False,
            )
            result = self._follow_portal_redirects(result)
        except requests.RequestException as exc:
            raise QueryError(f"No se pudo enviar el inicio de sesión al portal: {exc}") from exc
        error = find_error(result.text)
        if error:
            raise QueryError(f"El portal rechazó el inicio de sesión: {error}")
        if "online.do" not in result.url:
            raise QueryError("El portal no confirmó el inicio de sesión.")
        location = result.headers.get("Location", "")
        payload = "\n".join((result.url, location, result.text))
        match = re.search(
            r"ATTRIBUTE_UUID(?:=|%3D)([^&\"'<>\s]+)",
            payload,
            flags=re.IGNORECASE,
        )
        soup = BeautifulSoup(result.text, "html5lib")
        uuid_input = soup.select_one('input[name="ATTRIBUTE_UUID"]')
        attribute_uuid = (
            unquote(match.group(1)) if match
            else (uuid_input.get("value", "") if uuid_input else "")
        )
        if not attribute_uuid:
            raise QueryError(
                "El portal confirmó la conexión, pero no entregó el identificador necesario para desconectar. "
                "La sesión podría seguir activa; comprueba el estado en el portal antes de volver a conectar."
            )
        if progress:
            progress("El portal confirmó la conexión.")
        cookies = tuple(
            (
                cookie.name, cookie.value, cookie.domain, cookie.path,
                cookie.secure, cookie.expires,
            )
            for cookie in self._session.cookies
            if cookie.domain.lstrip(".") in {"secure.etecsa.net", "etecsa.net"}
        )
        return AccessSession(
            username=username,
            csrf_hw=csrf_hw,
            wlan_user_ip=wlan_user_ip,
            attribute_uuid=attribute_uuid,
            cookies=cookies,
        )

    def disconnect(self, access: AccessSession, progress=None) -> None:
        """Cierra la sesión activa con los identificadores asociados al cliente."""
        if progress:
            progress("Enviando la solicitud de desconexión al portal…")
        for name, value, domain, path, secure, expires in access.cookies:
            self._session.cookies.set(
                name, value, domain=domain or None, path=path or "/", secure=secure, expires=expires,
            )
        try:
            response = self._session.post(
                f"{self._base_url}/LogoutServlet",
                params={
                    "CSRFHW": access.csrf_hw,
                    "username": access.username,
                    "ATTRIBUTE_UUID": access.attribute_uuid,
                    "wlanuserip": access.wlan_user_ip,
                },
                timeout=self._timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            # Requests may echo the query string (which contains session identifiers) in the error.
            raise QueryError(
                "Fallo de red al enviar la desconexión; los datos de sesión se mantuvieron privados."
            ) from None
        if "SUCCESS" not in response.text.upper():
            raise QueryError("El portal no confirmó la desconexión.")
        if progress:
            progress("El portal confirmó la desconexión.")

    def is_connected(self) -> bool:
        """Comprueba el portal cautivo sin enviar credenciales ni identificadores de sesión."""
        try:
            response = self._session.get(CHECK_URL, timeout=self._timeout, allow_redirects=False)
        except requests.RequestException as exc:
            raise PortalInitError("No se pudo comprobar la conexión actual.") from exc
        if response.is_redirect:
            target = urljoin(response.url, response.headers.get("Location", ""))
            if self._is_portal_url(target):
                return False
            return True
        return not self._is_portal_url(response.url)

    def _get_captive_portal_page(self):
        response = self._session.get(CHECK_URL, timeout=self._timeout, allow_redirects=False)
        if response.is_redirect:
            target = urljoin(response.url, response.headers.get("Location", ""))
            if self._is_portal_url(target):
                response = self._session.get(
                    target, timeout=self._timeout, allow_redirects=False,
                )
                response = self._follow_portal_redirects(response)
        self._validate_portal_url(response.url)
        return response

    def _follow_portal_redirects(self, response):
        for _ in range(5):
            if not response.is_redirect:
                return response
            target = self._portal_action_url(
                response.url, response.headers.get("Location", ""),
            )
            response = self._session.get(
                target, timeout=self._timeout, allow_redirects=False,
            )
        if response.is_redirect:
            raise PortalInitError("El portal excedió el límite de redirecciones.")
        return response

    def _is_portal_url(self, value: str) -> bool:
        parsed = urlsplit(value)
        base = urlsplit(self._base_url)
        return (
            parsed.scheme == "https"
            and parsed.hostname == base.hostname
            and parsed.port == base.port
        )

    def _validate_portal_url(self, value: str) -> None:
        if not self._is_portal_url(value):
            raise PortalInitError(
                "La red no condujo al portal seguro de ETECSA; por seguridad no se enviaron credenciales."
            )

    def _portal_action_url(self, page_url: str, action: str) -> str:
        target = urljoin(page_url, action)
        self._validate_portal_url(target)
        return target

    @staticmethod
    def _extract_form(html: str) -> dict | None:
        details = SecurePortalClient._form_details(html)
        return details[1] if details else None

    @staticmethod
    def _form_details(html: str, selector: str = "form#formulario") -> tuple[str, dict, str | None] | None:
        soup = BeautifulSoup(html, "html5lib")
        form = soup.select_one(selector)
        if form is None and selector == "form#formulario":
            form = soup.select_one("form[id]") or soup.select_one("form")
        elif form is None:
            form = soup.select_one("form[id]") or soup.select_one("form")
        if form is None:
            return None
        fields = {
            inp.get("name"): inp.get("value", "")
            for inp in form.select("input[name]")
            if inp.get("name")
        }
        return form.get("action", ""), fields, form.get("id")
