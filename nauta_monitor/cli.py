from __future__ import annotations

import argparse
import json
import math
import shlex
import subprocess
import sys
import textwrap
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from nauta_monitor import __version__
from nauta_monitor.calc import format_hours, hours_from_credit
from nauta_monitor.client import PortalError, QueryError, SecurePortalClient
from nauta_monitor.config import Config, ConfigError, load_config
from nauta_monitor.display import console, render_account, render_sessions
from nauta_monitor.history import append_sample, load_recent
from nauta_monitor.parser import AccountInfo, parse_account_info
from nauta_monitor.snapshot import read_snapshot, write_snapshot
from nauta_monitor.speedtest import FastClient, SpeedResult, SpeedtestError

_EXIT_OK = 0
_EXIT_ERROR = 1
_EXIT_CONFIG = 2

_DAY_GAP_SECONDS = 2 * 3600
_DAYS_WINDOW = 7
_DAY_NAMES = ["Lu", "Ma", "Mi", "Ju", "Vi", "Sa", "Do"]

# Colores estándar del terminal: texto normal (blanco) y acentos puntuales.
_ACCENT = "cyan"
_MUTED = "dim"
_WARN = "yellow"
_DANGER = "red"

_PIXEL_SPINNER = ("▘", "▝", "▗", "▖")
_SPEED_ERROR_HINTS = (
    ("No se pudo contactar con fast.com", "Sin conexión a fast.com"),
    ("no devolvió servidores", "fast.com no respondió"),
    ("No se pudo medir la velocidad de descarga", "No se pudo medir la descarga"),
    ("No se pudo medir la velocidad de subida", "No se pudo medir la subida"),
)


def _short_speed_error(message: str) -> str:
    for needle, short in _SPEED_ERROR_HINTS:
        if needle in message:
            return short
    return textwrap.shorten(message, width=48, placeholder="…")


def _hours_style(hours: float | None) -> str:
    if hours is None:
        return _MUTED
    if hours >= 24:
        return "bold green"
    if hours >= 12:
        return f"bold {_WARN}"
    return f"bold {_DANGER}"


def _consumption_by_day(history: list[tuple[float, float]]) -> dict[date, float]:
    by_day: dict[date, float] = {}
    ordered = sorted(history, key=lambda item: item[0])
    for (start, previous), (end, current) in zip(ordered, ordered[1:]):
        if end - start > _DAY_GAP_SECONDS:
            continue
        drop = max(0.0, previous - current)
        if drop <= 0:
            continue
        day = datetime.fromtimestamp(end).date()
        by_day[day] = by_day.get(day, 0.0) + drop
    return by_day


def _consumption_rate(by_day: dict[date, float]) -> float | None:
    if len(by_day) < 2:
        return None
    return sum(by_day.values()) / _DAYS_WINDOW


def _days_left(hours: float | None, rate: float | None) -> tuple[str, str | None]:
    if hours is None or rate is None:
        return "Aún sin historial suficiente", None
    if rate <= 0:
        return "Sin consumo reciente", None
    days_left_val = hours / rate
    end_date = (datetime.now() + timedelta(days=days_left_val)).strftime("%d/%m/%Y")
    days = round(days_left_val)
    unit = "día" if days == 1 else "días"
    return f"{rate:.1f} h/día · ≈ {days} {unit}", end_date


def _week_chart(by_day: dict[date, float], width: int = 15) -> list[str]:
    today = datetime.now().date()
    days = [today - timedelta(days=i) for i in range(_DAYS_WINDOW - 1, -1, -1)]
    peak = max(by_day.values()) if by_day else 0.0
    lines: list[str] = []
    for day in days:
        label = _DAY_NAMES[day.weekday()]
        value = by_day.get(day)
        if value is None:
            lines.append(f" [{_MUTED}]{label} {'—':>4} {'░' * width}[/]")
            continue
        exact = value / peak * width if peak > 0 else 0.0
        full = round(exact)
        color = f"bold {_ACCENT}" if day == today else _ACCENT
        empty = max(0, width - full)
        bar = f"[{color}]{'█' * full}[/][{_MUTED}]{'░' * empty}[/]"
        number = f"[bold]{value:4.1f}[/]" if day == today else f"{value:4.1f}"
        lines.append(f" {label} {number} {bar}")
    return lines


@dataclass
class WatchState:
    account: AccountInfo | None = None
    hours: float | None = None
    speed: SpeedResult | None = None
    last_saldo_at: float = 0.0
    last_speedtest_at: float = 0.0
    status: str = "Iniciando..."
    alerted: bool = False
    history: list[tuple[float, float]] = field(default_factory=list)
    speedtest_running: bool = False
    speed_error: str | None = None
    last_saldo_success_at: int | None = None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nauta-monitor",
        description="Monitor de cuenta Nauta Hogar: saldo, horas restantes y velocidad real.",
        epilog=(
            "Ejemplos:\n"
            "  nauta-monitor                # Panel en vivo\n"
            "  nauta-monitor status         # Consulta única\n"
            "  nauta-monitor init           # Configuración interactiva\n"
            "  nauta-monitor doctor         # Diagnóstico del sistema\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"nauta-monitor {__version__}")
    parser.add_argument(
        "--config", default=None, help="Ruta al archivo de configuración (por defecto: config.toml)."
    )
    parser.add_argument(
        "--verbose", action="store_true", help="Muestra el HTML crudo de la consulta para depurar."
    )

    subparsers = parser.add_subparsers(dest="command", metavar="[comando]")

    status = subparsers.add_parser("status", help="Consulta única y salir (ideal para scripts).")
    status.add_argument("--json", action="store_true", help="Salida en formato JSON.")
    status.add_argument("--no-speedtest", action="store_true", help="Omite la prueba de velocidad.")
    status.add_argument("--no-history", action="store_true", help="No guarda en el historial.")

    watch = subparsers.add_parser("watch", help="Bucle continuo con panel en vivo (comando por defecto).")
    watch.add_argument("--interval", type=int, default=None, help="Segundos entre consultas de saldo.")
    watch.add_argument(
        "--speedtest-interval", type=int, default=None, help="Segundos entre pruebas de velocidad."
    )
    watch.add_argument("--no-speedtest", action="store_true", help="Desactiva las pruebas de velocidad.")
    watch.add_argument("--history", default=None, help="Ruta del archivo de historial.")
    watch.add_argument("--snapshot", default=None, help="Publica el último estado en este archivo JSON.")
    watch.add_argument(
        "--auto-connect", action="store_true",
        help="Inicia la sesión de navegación Nauta al arrancar el monitor.",
    )

    init = subparsers.add_parser("init", help="Asistente interactivo para crear config.toml.")
    init.add_argument("--force", action="store_true", help="Sobrescribir config.toml existente.")

    doctor = subparsers.add_parser("doctor", help="Diagnóstico de configuración, red y conectividad.")

    # Sin subcomando se ejecuta `watch`, así que su namespace necesita las mismas opciones.
    parser.set_defaults(
        interval=None, speedtest_interval=None, no_speedtest=False, history=None, snapshot=None,
        auto_connect=False,
    )

    return parser


def _account_to_dict(account: AccountInfo, hours: float | None, speed: SpeedResult | None) -> dict:
    return {
        "account_status": account.account_status,
        "credit_cup": account.credit,
        "hours": hours,
        "expiration_date": account.expiration_date,
        "access_areas": account.access_areas,
        "last_sessions": [
            {
                "start": session.start.isoformat() if session.start else None,
                "end": session.end.isoformat() if session.end else None,
                "duration_seconds": session.duration,
            }
            for session in account.last_sessions
        ],
        "speed": {
            "download_mbps": speed.download_mbps if speed else None,
            "upload_mbps": speed.upload_mbps if speed else None,
            "ping_ms": speed.ping_ms if speed else None,
            "jitter_ms": speed.jitter_ms if speed else None,
            "server": speed.server if speed else None,
            "ip": speed.ip if speed else None,
        },
    }


def _run_speedtest(config: Config) -> SpeedResult:
    s = config.speedtest
    client = FastClient(
        api_url=s.api_url,
        token=s.token,
        connections=s.connections,
        max_duration=s.max_duration,
        max_mb=s.max_mb,
    )
    return client.run()


def _sample_dict(config: Config, state: WatchState) -> dict:
    return {
        "username": config.username,
        "account_status": state.account.account_status if state.account else None,
        "credit": state.account.credit if state.account else None,
        "hours": state.hours,
        "download_mbps": state.speed.download_mbps if state.speed else None,
        "upload_mbps": state.speed.upload_mbps if state.speed else None,
        "ping_ms": state.speed.ping_ms if state.speed else None,
    }


def command_status(config: Config, args: argparse.Namespace) -> int:
    client = SecurePortalClient(interface=config.portal_interface)
    try:
        portal = client.init_session()
        raw = client.query_account_raw(config.username, config.password, portal)
    except PortalError as exc:
        console.print(f"[red]{exc}[/red]")
        console.print("[yellow]Sugerencia:[/yellow] Asegúrate de estar conectado a la red Nauta (WiFi/cable de ETECSA).")
        console.print("[yellow]          [/yellow] Usa [bold]nauta-monitor doctor[/bold] para diagnóstico detallado.")
        return _EXIT_ERROR
    if args.verbose:
        console.print(f"[dim]--- HTML ---\n{raw}\n--- (fin) ---[/dim]")

    account = parse_account_info(raw)
    hours = hours_from_credit(account.credit, config.cup_per_hour)
    speed = None
    if not args.no_speedtest and config.speedtest_interval > 0:
        try:
            speed = _run_speedtest(config)
        except SpeedtestError as exc:
            console.print(f"[yellow]Speedtest: {exc}[/yellow]")
            console.print("[dim]El speedtest usa fast.com y necesita internet activo (sesión Nauta iniciada).[/dim]")

    if args.json:
        console.print_json(json.dumps(_account_to_dict(account, hours, speed)))
    else:
        console.print(render_account(account, hours, speed))
        if account.last_sessions:
            console.print()
            console.print(render_sessions(account))

    if not args.no_history:
        state = WatchState(account=account, hours=hours, speed=speed)
        try:
            append_sample(config.history_path, _sample_dict(config, state))
        except Exception:
            pass
    return _EXIT_OK


def _refresh_saldo(config: Config, state: WatchState) -> bool:
    client = SecurePortalClient(interface=config.portal_interface)
    try:
        portal = client.init_session()
        account = client.query_account(config.username, config.password, portal)
        if account.credit is None or not math.isfinite(account.credit) or account.credit < 0:
            raise QueryError("El portal no devolvió un saldo válido.")
        hours = hours_from_credit(account.credit, config.cup_per_hour)
        now = time.time()
        state.account = account
        state.hours = hours if math.isfinite(hours) and hours >= 0 else None
        state.last_saldo_success_at = int(now)
        if state.hours is not None:
            state.history.append((now, state.hours))
        state.status = "Saldo actualizado"
        return True
    except PortalError as exc:
        # Do not keep presenting a previous balance as current after losing
        # access to the Nauta portal.
        state.account = None
        state.hours = None
        state.status = f"Error al consultar saldo: {exc}"
        return False


def _refresh_speedtest(config: Config, state: WatchState, on_done=None) -> None:
    try:
        state.speed = _run_speedtest(config)
        state.speed_error = None
        state.status = "Speedtest completado"
    except SpeedtestError as exc:
        state.speed_error = str(exc)
        state.status = f"Speedtest falló: {exc}"
    finally:
        state.speedtest_running = False
    if on_done is not None:
        on_done(state)


def _start_speedtest(config: Config, state: WatchState, on_done=None) -> None:
    state.speedtest_running = True
    state.speed_error = None
    threading.Thread(
        target=_refresh_speedtest,
        args=(config, state),
        kwargs={"on_done": on_done},
        daemon=True,
    ).start()


def _check_alert(config: Config, state: WatchState, out: Console = console) -> None:
    if state.hours is None:
        return
    low = state.hours <= config.alerts.min_balance_hours
    if low and not state.alerted:
        state.alerted = True
        message = f"Nauta: quedan {format_hours(state.hours)} ({state.hours:.1f} h)"
        out.print(f"[bold red]{message}[/bold red]")
        if config.alerts.on_alert:
            try:
                subprocess.Popen(shlex.split(config.alerts.on_alert))
            except OSError:
                pass
    elif not low:
        state.alerted = False


def _watch_line(state: WatchState) -> str:
    parts = [f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]"]
    if state.account is not None:
        parts.append(f"estado={state.account.account_status or 'desconocido'}")
        parts.append(
            f"credito={state.account.credit:.2f} CUP"
            if state.account.credit is not None
            else "credito=N/A"
        )
        parts.append(f"horas={state.hours:.2f}" if state.hours is not None else "horas=N/A")
    speed = state.speed
    if speed is not None:
        if speed.download_mbps is not None:
            parts.append(f"desc={speed.download_mbps:.2f} Mbps")
        if speed.upload_mbps is not None:
            parts.append(f"sub={speed.upload_mbps:.2f} Mbps")
        if speed.ping_ms is not None:
            parts.append(f"ping={speed.ping_ms:.1f} ms")
    if state.status:
        parts.append(state.status)
    return " ".join(parts)


def _speed_cell(state: WatchState) -> str:
    if state.speedtest_running:
        frame = _PIXEL_SPINNER[int(time.monotonic() * 4) % len(_PIXEL_SPINNER)]
        return f"[bold {_ACCENT}]{frame}[/] Midiendo velocidad…"
    if state.speed_error:
        return f"[bold {_WARN}]⚠[/] {_short_speed_error(state.speed_error)}"
    speed = state.speed
    if speed is None:
        return f"[{_MUTED}]Sin medición[/]"
    parts: list[str] = []
    if speed.download_mbps is not None:
        parts.append(f"↓ {speed.download_mbps:.2f}")
    if speed.upload_mbps is not None:
        parts.append(f"↑ {speed.upload_mbps:.2f}")
    if not parts:
        return f"[{_MUTED}]—[/]"
    return f"[bold]{' · '.join(parts)}[/] [{_MUTED}]Mbps[/]"


def _watch_panel(state: WatchState) -> Panel:
    grid = Table(show_header=False, box=None, expand=False, padding=(0, 1))
    grid.add_column(no_wrap=True)
    grid.add_column(no_wrap=True)

    if state.account is None:
        grid.add_row(f"[{_ACCENT}]▸[/] [bold]Saldo[/]", state.status)
        return Panel(
            grid,
            title="Nauta Monitor",
            title_align="left",
            border_style=_ACCENT,
            box=box.HEAVY,
            expand=False,
        )

    account = state.account
    credit = (
        f"[bold]{account.credit:.2f}[/] [{_MUTED}]CUP[/]"
        if account.credit is not None
        else f"[{_MUTED}]—[/]"
    )
    grid.add_row(f"[{_ACCENT}]▸[/] [bold]Crédito[/]", credit)

    hours_text = format_hours(state.hours) if state.hours is not None else "—"
    grid.add_row(
        f"[{_ACCENT}]▸[/] [bold]Horas[/]",
        f"[{_hours_style(state.hours)}]{hours_text}[/]",
    )

    by_day = _consumption_by_day(state.history)
    rate = _consumption_rate(by_day)
    consumo_text, end_date = _days_left(state.hours, rate)
    grid.add_row(f"[{_ACCENT}]▸[/] [bold]Consumo[/]", consumo_text)
    if end_date and state.hours and state.hours > 0:
        grid.add_row(
            f"[{_ACCENT}]▸[/] [bold]Fin estimado[/]",
            f"[bold]{end_date}[/]",
        )

    grid.add_row(f"[{_ACCENT}]▸[/] [bold]Velocidad[/]", _speed_cell(state))

    renderables: list[object] = [grid]
    if by_day:
        renderables.append(Text("\n Consumo semanal (últimos 7 días)", style="bold"))
        renderables.append(Text.from_markup("\n".join(_week_chart(by_day))))
    else:
        renderables.append(
            Text("\n Sin historial suficiente para el gráfico", style=_MUTED)
        )

    return Panel(
        Group(*renderables),
        title="Nauta Monitor",
        title_align="left",
        border_style=_ACCENT,
        box=box.HEAVY,
        expand=False,
    )


def _watch_settings(config: Config, args: argparse.Namespace) -> tuple[int, int, str]:
    """Resuelve intervalos y ruta de historial combinando flags y configuración."""
    saldo_interval = args.interval if args.interval is not None else config.saldo_interval
    speedtest_interval = 0 if args.no_speedtest else config.speedtest_interval
    if args.speedtest_interval is not None:
        speedtest_interval = args.speedtest_interval
    history_path = args.history or config.history_path
    return saldo_interval, speedtest_interval, history_path


def _update(
    config: Config,
    state: WatchState,
    history_path: str,
    out: Console,
    interactive: bool,
    *,
    snapshot_path: str | None,
    saldo_interval: int,
) -> None:
    """Publica el resultado de cada intento; solo guarda muestras nuevas."""
    previous_snapshot = read_snapshot(snapshot_path) if snapshot_path else None
    success = _refresh_saldo(config, state)
    if snapshot_path:
        if success:
            credit = state.account.credit if state.account else None
            hours = state.hours
            account_status = state.account.account_status if state.account else None
            last_success_at = state.last_saldo_success_at
        else:
            credit = previous_snapshot["credit_cup"] if previous_snapshot else None
            hours = previous_snapshot["hours"] if previous_snapshot else None
            account_status = previous_snapshot["account_status"] if previous_snapshot else None
            last_success_at = previous_snapshot["last_success_at"] if previous_snapshot else None
        try:
            write_snapshot(snapshot_path, {
                "version": 1,
                "credit_cup": credit,
                "hours": hours,
                "account_status": account_status[:128] if account_status else None,
                "last_success_at": last_success_at,
                "last_attempt_at": last_success_at if success else int(time.time()),
                "result": "ok" if success else "error",
                "stale_after_seconds": max(0, saldo_interval) + 60,
            })
        except OSError as exc:
            print(f"No se pudo publicar el estado de Nauta: {exc}", file=sys.stderr)
    if success:
        append_sample(history_path, _sample_dict(config, state))
        _check_alert(config, state, out=out)
    if not interactive:
        out.print(_watch_line(state))


def command_watch(config: Config, args: argparse.Namespace) -> int:
    saldo_interval, speedtest_interval, history_path = _watch_settings(config, args)

    interactive = sys.stdout.isatty()
    out = console if interactive else Console(color_system=None)
    on_done = (lambda state: out.print(_watch_line(state))) if not interactive else None

    state = WatchState()
    if args.snapshot:
        previous = read_snapshot(args.snapshot)
        if previous and previous["last_success_at"] is not None:
            state.account = AccountInfo(
                account_status=previous.get("account_status"),
                credit=previous["credit_cup"],
            )
            state.hours = previous.get("hours")
            state.last_saldo_success_at = previous["last_success_at"]

    def update_saldo() -> None:
        _update(
            config, state, history_path, out, interactive,
            snapshot_path=args.snapshot, saldo_interval=saldo_interval,
        )

    for entry in load_recent(history_path, limit=500):
        hours = entry.get("hours")
        ts = entry.get("timestamp")
        if hours is None or not ts:
            continue
        try:
            epoch = datetime.fromisoformat(ts).timestamp()
        except ValueError:
            continue
        state.history.append((epoch, hours))
    if state.last_saldo_success_at is not None and state.hours is not None and not any(
        int(epoch) == state.last_saldo_success_at for epoch, _ in state.history
    ):
        state.history.append((float(state.last_saldo_success_at), state.hours))

    auto_connected = not args.auto_connect
    last_auto_connect_attempt = 0.0
    if args.auto_connect:
        from nauta_monitor.platform.linux.access_control import connect

        auto_connected = connect(args.config, lambda message: out.print(f"[Acceso Nauta] {message}"))
        last_auto_connect_attempt = time.monotonic()

    update_saldo()
    state.last_saldo_at = time.time()
    if speedtest_interval > 0:
        _start_speedtest(config, state, on_done)
    state.last_speedtest_at = time.time()

    live_ctx = (
        Live(
            console=console,
            refresh_per_second=4,
            screen=True,
            get_renderable=lambda: _watch_panel(state),
        )
        if interactive
        else nullcontext()
    )

    try:
        with live_ctx:
            while True:
                now = time.time()
                monotonic_now = time.monotonic()
                if args.auto_connect and not auto_connected and monotonic_now - last_auto_connect_attempt >= 300:
                    from nauta_monitor.platform.linux.access_control import connect

                    auto_connected = connect(
                        args.config, lambda message: out.print(f"[Acceso Nauta] {message}")
                    )
                    last_auto_connect_attempt = monotonic_now
                if now - state.last_saldo_at >= saldo_interval:
                    state.last_saldo_at = now
                    update_saldo()
                if speedtest_interval > 0 and now - state.last_speedtest_at >= speedtest_interval:
                    state.last_speedtest_at = now
                    _start_speedtest(config, state, on_done)
                time.sleep(1)
    except KeyboardInterrupt:
        console.print("\n[yellow]Monitor detenido.[/yellow]")
    return _EXIT_OK


def command_init(args: argparse.Namespace) -> int:
    import os
    from pathlib import Path

    config_path = Path(args.config) if args.config else Path("config.toml")
    if config_path.exists() and not getattr(args, "force", False):
        console.print(f"[yellow]Ya existe {config_path}. Usa --force para sobrescribir.[/yellow]")
        return _EXIT_CONFIG

    console.print("[bold]Asistente de configuración de nauta-monitor[/bold]\n")
    try:
        username = input("Usuario Nauta (ej. usuario@nauta.com.cu): ").strip()
    except EOFError:
        username = ""
    try:
        import getpass

        password = getpass.getpass("Contraseña (se guarda en config.toml): ").strip()
    except Exception:
        try:
            password = input("Contraseña: ").strip()
        except EOFError:
            password = ""

    if not username:
        console.print("[red]El usuario es obligatorio.[/red]")
        return _EXIT_CONFIG

    cup_per_hour = 12.5
    try:
        resp = input("CUP por hora [12.5]: ").strip()
        if resp:
            cup_per_hour = float(resp.replace(",", "."))
    except Exception:
        pass

    saldo_interval = 3600
    try:
        resp = input("Intervalo consulta saldo en segundos [3600]: ").strip()
        if resp:
            saldo_interval = int(resp)
    except Exception:
        pass

    speedtest_interval = 1800
    try:
        resp = input("Intervalo speedtest en segundos [1800, 0 para desactivar]: ").strip()
        if resp:
            speedtest_interval = int(resp)
    except Exception:
        pass

    content = f"""# Configuración generada por nauta-monitor init
# Puedes usar variables de entorno NAUTA_USERNAME / NAUTA_PASS como alternativa

[nauta]
username = "{username}"
password = "{password}"
cup_per_hour = {cup_per_hour}
saldo_interval = {saldo_interval}
speedtest_interval = {speedtest_interval}
history_path = "history.jsonl"

[speedtest]
# fast.com (Netflix): mide tu velocidad real de internet internacional.
api_url = "https://api.fast.com"
# token = ""  # Vacío usa el token público de fast.com
connections = 3
# Segundos por dirección (descarga y subida).
max_duration = 10
# Tope de datos por dirección, en MB.
max_mb = 50

[alerts]
min_balance_hours = 24
# on_alert = "notify-send 'Nauta' 'Quedan menos de 24 horas'"
"""
    try:
        config_path.write_text(content, encoding="utf-8")
        try:
            os.chmod(config_path, 0o600)
        except Exception:
            pass
        console.print(f"\n[green]Configuración guardada en {config_path}[/green]")
        console.print("[dim]Recomendado: chmod 600 config.toml si es multiusuario[/dim]")
        console.print("\nPrueba ahora: [bold]nauta-monitor status[/bold]")
        return _EXIT_OK
    except Exception as exc:
        console.print(f"[red]No se pudo guardar {config_path}: {exc}[/red]")
        return _EXIT_ERROR


def command_doctor(args: argparse.Namespace) -> int:
    from pathlib import Path
    import os

    console.print("[bold]Diagnóstico de nauta-monitor[/bold]\n")

    # Config
    config_path = Path(args.config) if args.config else Path("config.toml")
    console.print(f"[bold]1) Configuración[/bold]")
    console.print(f"   Archivo: {config_path} ({'existe' if config_path.exists() else 'NO EXISTE'})")
    try:
        config = load_config(args.config)
        console.print(f"   Usuario: {'configurado' if config.username else '[red]FALTA[/red]'}")
        console.print(f"   Contraseña: {'configurada' if config.password else '[red]FALTA[/red]'}")
        console.print(f"   cup_per_hour: {config.cup_per_hour}")
        console.print(
            f"   Interfaz del portal: {config.portal_interface or 'ruta predeterminada'}"
        )
        console.print(f"   saldo_interval: {config.saldo_interval}s, speedtest_interval: {config.speedtest_interval}s")
        console.print(f"   Historial: {config.history_path}")
    except ConfigError as exc:
        console.print(f"   [red]Error: {exc}[/red]")
        console.print("   [yellow]Sugerencia:[/yellow] Ejecuta [bold]nauta-monitor init[/bold] para crear la configuración.")
        return _EXIT_CONFIG

    if not config.username or not config.password:
        console.print("   [red]Faltan credenciales[/red]")
        console.print("   [yellow]Sugerencia:[/yellow] Añádelas a config.toml o usa NAUTA_USERNAME/NAUTA_PASS")
        return _EXIT_CONFIG

    # Network / Portal
    console.print(f"\n[bold]2) Portal ETECSA[/bold]")
    console.print(f"   Intentando conectar a https://secure.etecsa.net:8443 ...")
    try:
        client = SecurePortalClient(interface=config.portal_interface)
        portal = client.init_session()
        console.print("   [green]OK[/green] - Conexión al portal y formulario obtenidos")
        try:
            raw = client.query_account_raw(config.username, config.password, portal)
            account = parse_account_info(raw)
            hours = hours_from_credit(account.credit, config.cup_per_hour)
            console.print(f"   [green]OK[/green] - Consulta de cuenta exitosa")
            console.print(f"   Estado: {account.account_status or 'N/A'} | Crédito: {account.credit} CUP | Horas: {hours:.2f}")
        except PortalError as exc:
            console.print(f"   [red]FALLO[/red] al consultar cuenta: {exc}")
            console.print("   [yellow]Sugerencia:[/yellow] Revisa usuario/contraseña. Debes estar en red Nauta.")
            return _EXIT_ERROR
    except PortalError as exc:
        console.print(f"   [red]FALLO[/red]: {exc}")
        console.print("   [yellow]Sugerencia:[/yellow] Debes estar conectado a la red Nauta de ETECSA (no funciona desde internet pública).")
        console.print("                    Usa --verbose para más detalles.")
        return _EXIT_ERROR

    # Speedtest
    console.print(f"\n[bold]3) Speedtest[/bold]")
    if config.speedtest_interval == 0:
        console.print("   Desactivado (speedtest_interval=0)")
    else:
        console.print("   Probando fast.com...")
        try:
            speed = _run_speedtest(config)
            console.print(f"   [green]OK[/green] - ↓ {speed.download_mbps:.2f} Mbps | ↑ {speed.upload_mbps:.2f} Mbps | Ping {speed.ping_ms:.1f} ms")
        except Exception as exc:
            console.print(f"   [yellow]ADVERTENCIA[/yellow]: {exc}")
            console.print("   [dim]No es crítico. El monitor seguirá funcionando sin speedtest.[/dim]")

    # History
    console.print(f"\n[bold]4) Historial[/bold]")
    hist_path = Path(config.history_path)
    console.print(f"   Ruta: {hist_path} ({'existe' if hist_path.exists() else 'NO EXISTE'})")
    if hist_path.exists():
        try:
            recent = load_recent(hist_path, limit=10)
            console.print(f"   Muestras recientes: {len(recent)}")
        except Exception as exc:
            console.print(f"   [yellow]Error leyendo: {exc}[/yellow]")

    console.print(f"\n[green]Diagnóstico completado.[/green]")
    console.print("Todo listo para usar: [bold]nauta-monitor[/bold] o [bold]nauta-monitor status[/bold]")
    return _EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "init":
        return command_init(args)
    if args.command == "doctor":
        return command_doctor(args)

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        console.print(f"[red]{exc}[/red]")
        console.print("[yellow]Sugerencia:[/yellow] Ejecuta [bold]nauta-monitor init[/bold] para crear tu configuración.")
        console.print("[yellow]          [/yellow] O copia [bold]config.example.toml[/bold] a [bold]config.toml[/bold].")
        return _EXIT_CONFIG

    if not config.username or not config.password:
        console.print(
            "[red]Faltan credenciales. Defínelas en el archivo de configuración "
            "o con las variables de entorno NAUTA_USERNAME / NAUTA_PASS.[/red]"
        )
        console.print("[yellow]Sugerencia:[/yellow] Ejecuta [bold]nauta-monitor init[/bold] o [bold]nauta-monitor doctor[/bold].")
        return _EXIT_CONFIG

    if args.command is None:
        args.command = "watch"
    if args.command == "status":
        return command_status(config, args)
    if args.command == "watch":
        return command_watch(config, args)
    console.print("[red]Comando desconocido.[/red]")
    console.print("[dim]Usa [bold]nauta-monitor --help[/bold] para ver los comandos disponibles.[/dim]")
    return _EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())