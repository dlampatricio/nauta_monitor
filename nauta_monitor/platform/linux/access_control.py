"""Inicio y cierre de la sesión de navegación Nauta desde el escritorio."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
from typing import Callable

try:
    import fcntl
except ImportError:  # pragma: no cover - backend is used only on Linux
    fcntl = None  # type: ignore[assignment]

from nauta_monitor.client import AccessSession, PortalError, SecurePortalClient
from nauta_monitor.config import ConfigError, load_config
from nauta_monitor.private_files import write_private_text
from nauta_monitor.security.credentials import config_path


def state_path() -> Path:
    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return state_home / "nauta-monitor" / "access.json"


@contextlib.contextmanager
def _access_lock():
    if fcntl is None:
        raise OSError("El control del portal requiere Linux.")
    directory = state_path().parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    lock_path = directory / "access.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _emit(event: str, message: str, *, error: bool = False, connected: bool | None = None) -> None:
    payload = {"event": event, "message": message, "ok": not error}
    payload["connected"] = connected
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def _save_session(session: AccessSession) -> None:
    write_private_text(state_path(), json.dumps({
        "version": 1,
        "username": session.username,
        "csrf_hw": session.csrf_hw,
        "wlan_user_ip": session.wlan_user_ip,
        "attribute_uuid": session.attribute_uuid,
        "cookies": [
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": path,
                "secure": secure,
                "expires": expires,
            }
            for name, value, domain, path, secure, expires in session.cookies
        ],
    }, ensure_ascii=False) + "\n")


def _load_session() -> AccessSession | None:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
        if data.get("version") != 1:
            return None
        fields = ("username", "csrf_hw", "wlan_user_ip", "attribute_uuid")
        if not all(isinstance(data.get(field), str) and data[field] for field in fields):
            return None
        cookies = data.get("cookies", [])
        if not isinstance(cookies, list):
            return None
        parsed_cookies = []
        for cookie in cookies:
            if (not isinstance(cookie, dict)
                    or not isinstance(cookie.get("name"), str)
                    or not isinstance(cookie.get("value"), str)
                    or not isinstance(cookie.get("domain", ""), str)
                    or not isinstance(cookie.get("path", "/"), str)
                    or not isinstance(cookie.get("secure", False), bool)):
                return None
            expires = cookie.get("expires")
            if expires is not None and not isinstance(expires, int):
                return None
            parsed_cookies.append((
                cookie["name"], cookie["value"], cookie.get("domain", ""),
                cookie.get("path", "/"), cookie.get("secure", False), expires,
            ))
        return AccessSession(
            **{field: data[field] for field in fields},
            cookies=tuple(parsed_cookies),
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _client(config_file: str | None) -> SecurePortalClient:
    config = load_config(config_file or config_path())
    return SecurePortalClient(interface=config.portal_interface)


def connect(config_file: str | None = None, progress: Callable[[str], None] | None = None) -> bool:
    try:
        with _access_lock():
            return _connect_locked(config_file, progress)
    except OSError as exc:
        if progress:
            progress("No se pudo asegurar la operación de conexión.")
        return False


def _connect_locked(config_file: str | None, progress: Callable[[str], None] | None) -> bool:
    if progress:
        progress("Preparando el inicio de sesión…")
    try:
        config = load_config(config_file or config_path())
        if not config.username or not config.password:
            raise ConfigError("No hay credenciales configuradas.")
        client = SecurePortalClient(interface=config.portal_interface)
        existing = _load_session()
        connected = client.is_connected()
        if existing is not None:
            if connected and existing.username == config.username:
                if progress:
                    progress("El plugin ya tiene una sesión de navegación activa.")
                return True
            if connected:
                client.disconnect(existing, progress=progress)
            state_path().unlink(missing_ok=True)
        elif connected:
            if progress:
                progress("La conexión ya está activa fuera de este plugin.")
            return True
        session = client.connect(config.username, config.password, progress=progress)
        try:
            _save_session(session)
        except OSError as exc:
            try:
                client.disconnect(session, progress=progress)
            except PortalError as logout_error:
                raise PortalError(
                    "El portal inició la sesión, no se pudo guardar su control local y el cierre de recuperación falló."
                ) from logout_error
            raise OSError(
                "El portal inició la sesión, pero el control local no se guardó; se cerró la sesión como precaución."
            ) from exc
        if progress:
            progress("Sesión de navegación iniciada.")
        return True
    except (ConfigError, OSError, PortalError, ValueError) as exc:
        if progress:
            progress(f"No se pudo conectar: {exc}")
        return False


def disconnect(config_file: str | None = None, progress: Callable[[str], None] | None = None) -> bool:
    try:
        with _access_lock():
            return _disconnect_locked(config_file, progress)
    except OSError:
        if progress:
            progress("No se pudo asegurar la operación de desconexión.")
        return False


def _disconnect_locked(config_file: str | None, progress: Callable[[str], None] | None) -> bool:
    if progress:
        progress("Buscando los datos de la sesión activa…")
    session = _load_session()
    if session is None:
        if progress:
            progress("No hay una sesión iniciada por este plugin para desconectar.")
        return False
    try:
        client = _client(config_file)
        client.disconnect(session, progress=progress)
        state_path().unlink(missing_ok=True)
        if progress:
            progress("Sesión de navegación cerrada.")
        return True
    except (ConfigError, OSError, PortalError, ValueError) as exc:
        if progress:
            progress(f"No se pudo desconectar: {exc}")
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nauta-monitor-access")
    parser.add_argument("--config", default=None, help="Ruta opcional al archivo de configuración.")
    parser.add_argument("action", choices=("connect", "disconnect", "status"))
    args = parser.parse_args(argv)
    if args.action == "status":
        session = None
        try:
            with _access_lock():
                session = _load_session()
                config = load_config(args.config or config_path())
                client = SecurePortalClient(interface=config.portal_interface)
                connected: bool | None = client.is_connected()
                message = "Hay conexión a Internet." if connected else "No hay una sesión de navegación activa."
                if session and not connected:
                    state_path().unlink(missing_ok=True)
                    session = None
        except (ConfigError, OSError, PortalError, ValueError):
            connected = None
            message = "No se pudo comprobar el estado de la conexión."
        _emit(
            "status",
            message,
            connected=connected,
        )
        print(json.dumps({"event": "ownership", "session_registered": bool(session)}), flush=True)
        return 0
    ok = connect(args.config, lambda message: _emit("progress", message)) if args.action == "connect" \
        else disconnect(args.config, lambda message: _emit("progress", message))
    _emit(
        "complete",
        "Operación finalizada." if ok else "La operación no se completó.",
        error=not ok,
        connected=ok if args.action == "connect" else not ok,
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
