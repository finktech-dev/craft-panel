"""Async lifecycle of the Minecraft process and its console."""

from __future__ import annotations

import asyncio
import uuid
import contextlib
import json
import locale
import logging
import os
import re
import subprocess
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

import psutil

from app.core.config import Settings, settings
from app.core.privacy import redact_personal_paths
from app.services import rcon
from app.services.crash_analyzer import crash_analyzer
from app.services.discord_service import discord_service
from app.services.external_server_service import ExternalServerDetector, request_graceful_stop
from app.services.server_settings_file import read_server_settings
from app.services.progress import ProgressCallback, StepPlan, report
from app.websocket.manager import ConnectionManager, connection_manager

logger = logging.getLogger(__name__)
_COMMAND_MAX_LENGTH: Final = 1_000
_READ_CHUNK_BYTES: Final = 64 * 1024
# Longer console lines are cut; the rest is drained and dropped.
_MAX_LINE_BYTES: Final = 16 * 1024
_PLAYER_JOIN_RE: Final = re.compile(
    r"(?:\[(?:minecraft|net\.minecraft\.server).*?\]:?\s+|^|\b)([a-zA-Z0-9_]{2,16})\s+joined the game",
    re.IGNORECASE,
)
_PLAYER_LEAVE_RE: Final = re.compile(
    r"(?:\[(?:minecraft|net\.minecraft\.server).*?\]:?\s+|^|\b)([a-zA-Z0-9_]{2,16})\s+left the game",
    re.IGNORECASE,
)
_PLAYER_DEATH_RE: Final = re.compile(
    r"(?:\[(?:net\.minecraft\.server\.MinecraftServer|minecraft/MinecraftServer)\]:?\s+)([a-zA-Z0-9_]{2,16})\s+(was\s+\w+|fell\s+\w+|hit\s+the\s+ground|drowned|suffocated|burned|went\s+up\s+in\s+flames|tried\s+to\s+swim|starved|died|withered|froze|discovered\s+the\s+floor)(.*)",
    re.IGNORECASE,
)
_ADVANCEMENT_RE: Final = re.compile(
    r"(?:\[(?:net\.minecraft\.server\.MinecraftServer|minecraft/MinecraftServer)\]:?\s+)([a-zA-Z0-9_]{2,16})\s+has\s+(made the advancement|completed the challenge|reached the goal)\s+\[(.*?)\]",
    re.IGNORECASE,
)
_SERVER_READY_RE: Final = re.compile(
    r"Done \([0-9.]+s\)!|Listening on /",
    re.IGNORECASE,
)
_STOPPING_RE: Final = re.compile(r"Stopping (?:the )?server", re.IGNORECASE)
_CRASH_RE: Final = re.compile(r"This crash report has been saved to|Encountered an unexpected exception", re.IGNORECASE)
_PLAYER_LIST_RE: Final = re.compile(r"There are \d+ of a max(?: of)? \d+ players online:\s*(.*)", re.IGNORECASE)

# Java writes its console to this file instead of a pipe: if the panel freezes or closes,
# Java never blocks waiting for someone to read its output.
_CONSOLE_FILENAME: Final = ".server_console.log"
_CONSOLE_POLL_SECONDS: Final = 0.25
# How much of the console a restarted panel shows again when it takes a running server back.
_ADOPT_HISTORY_BYTES: Final = 128 * 1024


# CreateProcess flag, not always exposed by the stdlib ``subprocess`` module.
_CREATE_BREAKAWAY_FROM_JOB: Final = 0x01000000
# CreateProcess fails with this when a job forbids breaking away from it.
_ERROR_ACCESS_DENIED: Final = 5


def _windows_creation_flags(*, breakaway: bool) -> int:
    """Windows flags that keep the server off the panel's console and, when allowed, out of its job."""
    # CREATE_NO_WINDOW keeps the server's own hidden console, which the graceful-stop
    # Ctrl+C helper still needs to attach to; it is never swapped for DETACHED_PROCESS.
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if breakaway:
        flags |= _CREATE_BREAKAWAY_FROM_JOB
    return flags


def _detached_launch_options(*, breakaway: bool = True) -> dict[str, Any]:
    """Launch the server so a panel that closes — or crashes — never drags it down.

    On Windows CREATE_NO_WINDOW alone keeps the server off the panel's console but does
    NOT take it out of the panel's Job Object: if the panel runs inside a job with
    "kill on close" (common under Windows Terminal, the VS Code terminal and some Python
    launchers), the whole job — the server included — dies the instant the panel does.
    CREATE_BREAKAWAY_FROM_JOB is what actually lets the server outlive an abrupt panel
    death. Some jobs forbid the breakaway; :func:`_create_detached_process` then retries
    with ``breakaway=False``.
    """
    if os.name == "nt":
        return {"creationflags": _windows_creation_flags(breakaway=breakaway)}
    return {"start_new_session": True}


async def _create_detached_process(
    create: Callable[[dict[str, Any]], Coroutine[Any, Any, Any]],
) -> Any:
    """Create the detached server process, retrying without job breakaway if Windows denies it.

    ``create`` takes the launch-options dict and returns the new process. When the panel's
    job forbids breakaway, CreateProcess fails with ERROR_ACCESS_DENIED; the server then
    launches as before (and, inside such a job, may still not outlive a panel crash).
    """
    try:
        return await create(_detached_launch_options(breakaway=True))
    except OSError as error:
        if getattr(error, "winerror", None) != _ERROR_ACCESS_DENIED:
            raise
        logger.warning(
            "The panel's job forbids breakaway; the server may not outlive a panel crash. "
            "Launching without it."
        )
        return await create(_detached_launch_options(breakaway=False))


def _decode_console(raw: bytes) -> str:
    """UTF-8 first; a Windows program printing in the local code page (ANSI) falls back to it."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode(locale.getpreferredencoding(False) or "cp1252", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


class _ConsoleFile:
    """The server's console file read as it grows, like a pipe.

    ``read`` waits for new bytes and returns ``b""`` only once the process ended
    and everything it wrote was read.
    """

    def __init__(self, path: Path, finished: Callable[[], bool], position: int = 0) -> None:
        self._path = path
        self._finished = finished
        self.position = position

    def _read_now(self, size: int) -> bytes:
        try:
            with self._path.open("rb") as handle:
                handle.seek(self.position)
                data = handle.read(size)
        except OSError:
            return b""
        self.position += len(data)
        return data

    async def read(self, size: int) -> bytes:
        while True:
            data = await asyncio.to_thread(self._read_now, size)
            if data:
                return data
            if self._finished():
                # One last look: the process may have written right before ending.
                return await asyncio.to_thread(self._read_now, size)
            await asyncio.sleep(_CONSOLE_POLL_SECONDS)


def _console_tail(path: Path, max_bytes: int) -> tuple[list[str], int]:
    """The last complete lines of the console file, and where the next unread line starts."""
    try:
        with path.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            start = max(0, size - max_bytes)
            handle.seek(start)
            data = handle.read()
    except OSError:
        return [], 0
    end = data.rfind(b"\n") + 1
    complete = data[:end]
    if start > 0:
        complete = complete.split(b"\n", 1)[-1] if b"\n" in complete else b""
    lines = [_decode_console(line).rstrip("\r") for line in complete.split(b"\n") if line.strip()]
    return lines, start + end


def _console_says_ready(path: Path) -> bool:
    """Whether Minecraft already printed its "Done" line in this console file."""
    tail = ""
    try:
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                text = tail + _decode_console(chunk)
                if _SERVER_READY_RE.search(text):
                    return True
                tail = text[-200:]
    except OSError:
        return False
    return False


class AdoptedProcess:
    """A server that an earlier panel session started and left running.

    There are no pipes to it, only its PID: commands go through RCON and its
    console is followed from the file. Its exit code is unknown.
    """

    stdin = None

    def __init__(self, process: psutil.Process) -> None:
        self._process = process
        self.pid = process.pid
        self._ended = False

    @property
    def returncode(self) -> int | None:
        if not self._ended:
            try:
                self._ended = not self._process.is_running() or self._process.status() == psutil.STATUS_ZOMBIE
            except psutil.Error:
                self._ended = True
        return 0 if self._ended else None

    async def wait(self) -> None:
        while self.returncode is None:
            await asyncio.sleep(1.0)

    def kill(self) -> None:
        try:
            family = [*self._process.children(recursive=True), self._process]
        except psutil.Error:
            family = [self._process]
        for member in family:
            with contextlib.suppress(psutil.Error):
                member.kill()


# Steps announced through ``progress`` callbacks. ``ready`` is reported by the
# caller while it waits for Minecraft's "Done" line, outside the lifecycle lock.
_READY_STEP: Final = ("ready", "Esperando a que cargue el mundo")
START_STEPS: Final[StepPlan] = (
    ("connect", "Preparando la dirección para tus amigos"),
    ("start", "Encendiendo el servidor"),
    _READY_STEP,
)
RESTART_STEPS: Final[StepPlan] = (
    ("stop", "Apagando el servidor"),
    ("start", "Encendiendo el servidor"),
    _READY_STEP,
)
GRACEFUL_RESTART_STEPS: Final[StepPlan] = (
    ("notice", "Avisando a los jugadores"),
    ("save", "Guardando el mundo"),
    ("stop", "Apagando el servidor"),
    ("start", "Encendiendo el servidor"),
    _READY_STEP,
)


class ServerState(StrEnum):
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    CRASHED = "CRASHED"
    # Saving and shutting down (a /stop from the panel or from the game).
    STOPPING = "STOPPING"
    # The process ended before Minecraft finished loading: it never got to be on.
    START_FAILED = "START_FAILED"


class ServerProcessError(RuntimeError):
    """Java process operation error."""

    status_code = 503


_BUSY_PHRASES = {
    "inicio": "se está encendiendo",
    "detención": "se está apagando",
    "reinicio": "se está reiniciando",
    "reinicio suave": "se está reiniciando",
}


def busy_message(operation: str | None) -> str:
    """User-facing text for a lifecycle operation already running."""
    phrase = _BUSY_PHRASES.get(operation or "", "está ocupado")
    return f"Ahora el servidor {phrase}. Esperá a que termine."


class ServerBusyError(ServerProcessError):
    """Another start/stop/restart operation is already in progress."""

    status_code = 409


class ServerStartTimeoutError(ServerProcessError):
    """The process is alive but Minecraft has not reported it is ready yet."""

    status_code = 504


class ExternalServerRunningError(ServerProcessError):
    """A server the panel did not start is already running (run.bat, previous session...)."""

    status_code = 409


class ServerSettingsFileError(ServerProcessError):
    """craftpanel.txt names a start script or Java that cannot be used."""

    status_code = 409


def _describe_countdown(seconds: int) -> str:
    """"90 segundos", "2 minutos": how long until a restart, for the chat."""
    if seconds >= 120 and seconds % 60 == 0:
        return f"{seconds // 60} minutos"
    return f"{seconds} segundos"


def server_java_bin_directory(configured: Settings) -> Path | None:
    """Folder of the Java the server should use: craftpanel.txt's, else the best one found.

    "Best" is the lowest installed Java that is new enough for the server's Minecraft
    version (tools/java, JAVA_HOME, PATH, the registry, Program Files or the Minecraft
    Launcher's own runtime), so a Java that is not on PATH still works.
    """
    if (chosen := configured.server_java_executable) is not None:
        return chosen.parent
    from app.services.runtime_discovery import RuntimeDiscoveryService  # noqa: PLC0415 - avoids an import cycle

    try:
        status = RuntimeDiscoveryService(configured).server_java()
    except Exception:  # noqa: BLE001 - detection must never block a start; PATH still applies
        logger.warning("Java detection failed; using the Java on PATH.", exc_info=True)
        status = None
    if status is not None and status.state == "available" and status.executable:
        return Path(status.executable).parent
    return configured.server_java_bin_directory


def server_environment(configured: Settings) -> dict[str, str]:
    """Environment for the server process: the chosen Java goes first on PATH."""
    environment = os.environ.copy()
    java_bin = server_java_bin_directory(configured)
    if java_bin is not None:
        environment["PATH"] = f"{java_bin}{os.pathsep}{environment.get('PATH', '')}"
    return environment


@dataclass(frozen=True, slots=True)
class TerminalLine:
    timestamp: str
    stream: str
    message: str
    # Grows by one per line, so a reconnecting browser can skip the lines it already shows.
    seq: int = 0


class MinecraftServerManager:
    """Sole authority over the server process on the host.

    All process and I/O operations use ``asyncio`` APIs: the panel's event
    loop is never blocked while Java is running.
    """

    _instance: "MinecraftServerManager | None" = None

    def __new__(
        cls,
        configured_settings: Settings | None = None,
        websocket_manager: ConnectionManager | None = None,
    ) -> "MinecraftServerManager":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(
        self,
        configured_settings: Settings | None = None,
        websocket_manager: ConnectionManager | None = None,
    ) -> None:
        if getattr(self, "_initialized", False):
            return

        self._settings = configured_settings or settings
        self._websocket_manager = websocket_manager or connection_manager
        self._external_detector = ExternalServerDetector(self._settings)
        self._process: asyncio.subprocess.Process | AdoptedProcess | None = None
        # Taken back from an earlier panel session: its exit code is unknown, so the log decides.
        self._adopted = False
        self._saw_stopping = False
        self._saw_crash = False
        # Showing old console lines again after taking a server back: no notifications for them.
        self._replaying = False
        self._state = ServerState.STOPPED
        self._online_players: dict[str, str] = {}
        self._log_buffer: deque[TerminalLine] = deque(maxlen=self._settings.log_buffer_size)
        self._log_seq = 0
        # Line numbers restart with the panel; browsers compare this to know when that happened.
        self.log_session = uuid.uuid4().hex[:12]
        self._lock = asyncio.Lock()
        # Serializes whole lifecycle operations; _lock only guards process creation.
        self._lifecycle_lock = asyncio.Lock()
        self._lifecycle_operation: str | None = None
        self._restart_cancelled = False
        self._reader_tasks: set[asyncio.Task[None]] = set()
        # Fire-and-forget work (Discord messages, crash listeners): kept so the GC cannot drop it mid-run.
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._watcher_task: asyncio.Task[None] | None = None
        # Wall-clock start of the current session; a crash report older than this is not its cause.
        self._session_started_at: float | None = None
        self._stop_requested = False
        self._dev_mode: bool = False
        self._start_requested_time: float | None = None
        self._ready_notified: bool = False
        self._last_join_notified: dict[str, float] = {}
        self._last_leave_notified: dict[str, float] = {}
        self._last_death_notified: dict[str, float] = {}
        self._crash_listeners: list[Callable[[], Coroutine[Any, Any, None]]] = []
        self._initialized = True

    @property
    def state(self) -> ServerState:
        return self._state

    @property
    def start_failed(self) -> bool:
        """The last start ended before Minecraft finished loading."""
        return self._state == ServerState.START_FAILED

    @property
    def dev_mode(self) -> bool:
        return self._dev_mode

    def _spawn(self, coroutine: Coroutine[Any, Any, Any], name: str) -> None:
        task = asyncio.create_task(coroutine, name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @property
    def console_log_path(self) -> Path:
        assert self._settings.panel_directory is not None
        return self._settings.panel_directory / _CONSOLE_FILENAME

    @property
    def lifecycle_operation(self) -> str | None:
        """Name of the lifecycle operation in progress, if any."""
        return self._lifecycle_operation

    @contextlib.asynccontextmanager
    async def _exclusive_lifecycle(self, operation: str) -> AsyncIterator[None]:
        # Reject instead of queueing: a queued stop must never hit a freshly restarted server.
        if self._lifecycle_lock.locked():
            raise ServerBusyError(busy_message(self._lifecycle_operation))
        async with self._lifecycle_lock:
            self._lifecycle_operation = operation
            try:
                yield
            finally:
                self._lifecycle_operation = None

    @property
    def process_pid(self) -> int | None:
        """Launcher PID; MetricsService resolves Java when it is a child process."""
        return self._process.pid if self.is_running and self._process is not None else None

    def add_crash_listener(self, listener: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Run ``listener`` each time the server ends on its own (not a requested stop or kill)."""
        if listener not in self._crash_listeners:
            self._crash_listeners.append(listener)

    async def log_system(self, message: str) -> None:
        """Show a panel message in the console, like the panel's own start/stop notes."""
        await self._record_log("system", message)

    @property
    def history(self) -> list[dict[str, Any]]:
        return [asdict(line) for line in self._log_buffer]

    def get_online_players(self) -> list[dict[str, Any]]:
        if not self.is_running:
            self._online_players.clear()
            return []
        return [
            {
                "username": name,
                "avatar_url": f"https://mc-heads.net/avatar/{name}/40",
                "connected_since": since,
            }
            for name, since in self._online_players.items()
        ]

    async def start(self, dev_mode: bool = False, progress: ProgressCallback | None = None) -> bool:
        """Start the server; return ``False`` if a process was already running."""
        async with self._exclusive_lifecycle("inicio"):
            report(progress, "start", "Abriendo el servidor de Minecraft.")
            return await self._start_process(dev_mode)

    async def _finish_previous_session(self) -> None:
        """Let the old process's watcher record its end before a new start overwrites the session flags.

        The watcher also drains the old console reader, so the console file is not truncated while
        it still has lines to read. Must run outside ``_lock``: the watcher takes it.
        """
        previous = self._watcher_task
        if previous is None or previous.done() or self.is_running:
            return
        try:
            await asyncio.wait_for(asyncio.shield(previous), timeout=15.0)
        except Exception:  # noqa: BLE001 - never block a start on it (TimeoutError included)
            logger.warning("The previous server session took too long to finish; starting anyway.")

    async def _start_process(self, dev_mode: bool) -> bool:
        await self._finish_previous_session()
        async with self._lock:
            if self.is_running:
                return False

            self._online_players.clear()
            self._dev_mode = dev_mode

            if not self._settings.server_directory or not self._settings.server_directory.is_dir():
                raise ServerProcessError(
                    f"No existe el directorio del servidor: {self._settings.server_directory}"
                )
            file_settings = await asyncio.to_thread(read_server_settings, self._settings)
            if problem := file_settings.launch_problem:
                raise ServerSettingsFileError(problem)
            if file_settings.java and not Path(file_settings.java).is_file():
                raise ServerSettingsFileError(
                    "No encontramos el Java elegido en craftpanel.txt. "
                    "Corregilo en Ajustes › Tu servidor o dejalo vacío."
                )
            if (memory := file_settings.value("memory")) is not None:
                await asyncio.to_thread(self._apply_memory, memory)
            if not self._settings.server_start_script.is_file():
                raise ServerProcessError(
                    f"No encontramos {self._settings.server_start_script.name} en la carpeta del servidor. "
                    "Revisá «Archivo para encender» en Ajustes › Tu servidor."
                )

            external = await asyncio.to_thread(self._external_detector.detect)
            if external is not None:
                raise ExternalServerRunningError(external.explanation)

            self._state = ServerState.STARTING
            self._stop_requested = False
            self._start_requested_time = asyncio.get_running_loop().time()
            self._session_started_at = time.time()
            self._ready_notified = False
            self._adopted = False
            self._saw_stopping = self._saw_crash = False
            console_path = self.console_log_path
            try:
                environment = await asyncio.to_thread(server_environment, self._settings)
                await asyncio.to_thread(self._enable_rcon)
                console = await asyncio.to_thread(console_path.open, "wb")
                try:
                    # Detached from the panel: its own hidden console, output to a file, and
                    # broken out of the panel's job. It keeps running and never blocks if the
                    # panel freezes, closes, restarts or crashes.
                    self._process = await _create_detached_process(
                        lambda options: asyncio.create_subprocess_exec(
                            *self._settings.server_start_command,
                            cwd=str(self._settings.server_directory),
                            stdin=asyncio.subprocess.PIPE,
                            stdout=console,
                            stderr=asyncio.subprocess.STDOUT,
                            env=environment,
                            **options,
                        )
                    )
                finally:
                    console.close()
            except OSError as error:
                self._state = ServerState.START_FAILED
                await self._record_log("system", f"No se pudo iniciar el servidor: {redact_personal_paths(str(error))}")
                raise ServerProcessError("No se pudo crear el proceso del servidor.") from error

            process = self._process
            reader = self._create_reader_task(
                self._read_stream(_ConsoleFile(console_path, lambda: process.returncode is not None), "stdout")
            )
            self._watcher_task = asyncio.create_task(
                self._watch_process(process, reader), name="minecraft-process-watcher"
            )
            await asyncio.to_thread(self._external_detector.remember_panel_process, process.pid)
            await self._broadcast_status()
            if not self._dev_mode:
                self._spawn(discord_service.send_server_starting(), "discord-server-starting")
            return True

    def _server_properties_path(self) -> Path:
        assert self._settings.server_directory is not None
        return self._settings.server_directory / "server.properties"

    def _enable_rcon(self) -> None:
        """Turn RCON on when it is off, so a restarted panel can still send commands."""
        from app.services.protected_paths import ProtectedPathError, require_not_protected  # noqa: PLC0415 - import cycle

        path = self._server_properties_path()
        updates = rcon.updates_to_enable(rcon.read_properties(path))
        if updates is None:
            return
        try:
            require_not_protected(path, configured=self._settings)
            rcon.write_properties(path, updates)
        except (ProtectedPathError, OSError) as error:
            logger.info("RCON stays off (%s): a restarted panel could not send commands to this server.", error)

    def _rcon_settings(self) -> rcon.RconSettings | None:
        try:
            return rcon.rcon_settings(rcon.read_properties(self._server_properties_path()))
        except Exception:  # noqa: BLE001 - a broken file only means no RCON
            return None

    async def _send_rcon(self, command: str) -> str:
        rcon_settings = await asyncio.to_thread(self._rcon_settings)
        if rcon_settings is None:
            raise ServerProcessError(
                "El panel no puede mandarle comandos a este servidor: RCON está apagado en server.properties. "
                "Apagalo y volvé a encenderlo desde el panel."
            )
        try:
            answer = await asyncio.to_thread(rcon.run_command, rcon_settings, command)
        except rcon.RconError as error:
            raise ServerProcessError(str(error)) from error
        # RCON answers do not reach the console file; show them like console output.
        for line in answer.splitlines():
            if line.strip():
                await self._record_log("stdout", line)
        return answer

    async def _refresh_players_from_rcon(self) -> bool:
        """Ask who is online (``list``); False when RCON does not answer."""
        rcon_settings = await asyncio.to_thread(self._rcon_settings)
        if rcon_settings is None:
            return False
        try:
            answer = await asyncio.to_thread(rcon.run_command, rcon_settings, "list")
        except rcon.RconError:
            return False
        match = _PLAYER_LIST_RE.search(answer)
        names = [name.strip() for name in match.group(1).split(",") if name.strip()] if match else []
        now = datetime.now(UTC).isoformat()
        self._online_players = {name: now for name in names}
        return True

    async def adopt_running_server(self) -> bool:
        """Take back the server an earlier panel session started and left running.

        Called when the panel starts. The process must be the very one the panel
        launched (same PID and start time); its console is followed from the file
        and commands go through RCON.
        """
        async with self._lock:
            if self._process is not None:
                return False
            found = await asyncio.to_thread(self._external_detector.remembered_process)
            if found is None:
                return False
            process = AdoptedProcess(found)
            console_path = self.console_log_path
            history, position = await asyncio.to_thread(_console_tail, console_path, _ADOPT_HISTORY_BYTES)
            ready = await asyncio.to_thread(_console_says_ready, console_path)
            self._process = process
            self._adopted = True
            self._stop_requested = False
            self._saw_stopping = self._saw_crash = False
            self._dev_mode = False
            self._online_players.clear()
            self._replaying = True
            try:
                for line in history:
                    await self._record_log("stdout", line)
            finally:
                self._replaying = False
            # RCON only answers once the world is loaded.
            ready = await self._refresh_players_from_rcon() or ready
            self._ready_notified = ready
            self._state = ServerState.RUNNING if ready else ServerState.STARTING
            with contextlib.suppress(psutil.Error):
                self._session_started_at = found.create_time()
            reader = self._create_reader_task(
                self._read_stream(
                    _ConsoleFile(console_path, lambda: process.returncode is not None, position), "stdout"
                )
            )
            self._watcher_task = asyncio.create_task(
                self._watch_process(process, reader), name="minecraft-process-watcher"
            )
        await self.log_system("El servidor siguió encendido mientras el panel estaba cerrado. Lo retomamos.")
        await self._broadcast_status()
        return True

    def _stop_with_panel(self) -> bool:
        try:
            return bool(read_server_settings(self._settings).effective("stop_with_panel"))
        except Exception:  # noqa: BLE001 - when in doubt, stop it: an invisible server is worse
            return True

    def stop_for_closing_window(self) -> None:
        """The panel's window is closing and Windows ends it within seconds.

        Runs on Windows' console thread, so it only sends the stop request and
        returns: the detached server saves and stops on its own, with no hurry.
        """
        process = self._process
        if process is None or process.returncode is not None or not self._stop_with_panel():
            return
        self._stop_requested = True
        rcon_settings = self._rcon_settings()
        if rcon_settings is not None:
            try:
                rcon.run_command(rcon_settings, "stop", timeout=2.0)
                return
            except rcon.RconError:
                pass
        # RCON is not up yet (still loading): press Ctrl+C in the server's own console.
        request_graceful_stop(process.pid)

    def _apply_memory(self, memory_gb: int) -> None:
        """craftpanel.txt's memory is the source of truth: write it into user_jvm_args.txt before starting."""
        from app.services.jvm_args import JvmArgsMissingError, apply_ram
        from app.services.protected_paths import ProtectedPathError

        try:
            apply_ram(self._settings, memory_gb)
        except JvmArgsMissingError:
            logger.info("No user_jvm_args.txt; the start script decides the server's memory.")
        except ProtectedPathError:
            logger.info("user_jvm_args.txt is protected in craftpanel.txt; its memory is left as it is.")
        except OSError as error:
            raise ServerProcessError(f"No se pudo poner la memoria en user_jvm_args.txt: {error}") from error
        except ValueError as error:
            raise ServerSettingsFileError(
                "No pudimos preparar la memoria del servidor en user_jvm_args.txt. "
                "Abrilo con el Bloc de notas, revisá que esté bien y guardalo de nuevo."
            ) from error

    async def stop(self) -> bool:
        """Request a clean stop through the Minecraft console."""
        async with self._exclusive_lifecycle("detención"):
            return await self._request_stop()

    async def _request_stop(self) -> bool:
        if not self.is_running:
            return False
        self._stop_requested = True
        try:
            await self.send_command("/stop")
        except BaseException:
            # The stop never reached the server: a later exit is not a requested one.
            self._stop_requested = False
            raise
        if self._state in (ServerState.RUNNING, ServerState.STARTING):
            self._state = ServerState.STOPPING
            await self._broadcast_status()
        return True

    async def restart(self, dev_mode: bool | None = None, progress: ProgressCallback | None = None) -> bool:
        """Stop (forcing it after the grace period) and start again as one atomic operation.

        Returns ``False`` when a kill cancelled the restart before the new start.
        ``progress`` receives the ``stop`` and ``start`` steps of :data:`RESTART_STEPS`.
        """
        async with self._exclusive_lifecycle("reinicio"):
            self._restart_cancelled = False
            return await self._restart_process(self._dev_mode if dev_mode is None else dev_mode, progress)

    async def graceful_restart(
        self,
        countdown_seconds: int = 10,
        dev_mode: bool | None = None,
        progress: ProgressCallback | None = None,
    ) -> bool:
        """Restart the server, warning players in chat and saving the world.

        ``progress`` receives the steps of :data:`GRACEFUL_RESTART_STEPS` except ``ready``.
        """
        async with self._exclusive_lifecycle("reinicio suave"):
            # Reset on entry, before the countdown: a kill during it must cancel this restart.
            self._restart_cancelled = False
            target_dev_mode = self._dev_mode if dev_mode is None else dev_mode
            if self.is_running:
                await self._announce_restart(countdown_seconds, progress)
            return await self._restart_process(target_dev_mode, progress)

    async def _announce_restart(self, countdown_seconds: int, progress: ProgressCallback | None = None) -> None:
        try:
            when = _describe_countdown(countdown_seconds)
            report(progress, "notice", f"Avisamos en el chat: reinicio en {when}.")
            await self.send_command(
                f"/say §c[Servidor] El servidor se reiniciará en {when}. ¡Guarden sus cosas!"
            )
            if countdown_seconds > 5:
                await asyncio.sleep(countdown_seconds - 5)
                report(progress, "notice", "Avisamos en el chat: reinicio en 5 segundos.")
                await self.send_command("/say §e[Servidor] Reinicio en 5 segundos...")
                await asyncio.sleep(4)
                await self.send_command("/say §4[Servidor] Reiniciando ahora...")
                await asyncio.sleep(1)
            else:
                await asyncio.sleep(countdown_seconds)

            report(progress, "save", "Guardando el mundo en el disco.")
            with contextlib.suppress(Exception):
                await self.send_command("/save-all flush")
                await asyncio.sleep(1.5)
        except Exception:
            pass

    async def _restart_process(self, dev_mode: bool, progress: ProgressCallback | None = None) -> bool:
        if self.is_running:
            report(progress, "stop", "Esperando a que el servidor se apague.")
            await self._request_stop()
            try:
                await asyncio.wait_for(
                    self.wait_until_stopped(), timeout=self._settings.graceful_stop_timeout_seconds
                )
            except TimeoutError:
                report(progress, "stop", "No respondió a tiempo; forzamos el cierre.")
                await self._kill_process()
                await self.wait_until_stopped()
        if self._restart_cancelled:
            await self._record_log("system", "Reinicio cancelado: se forzó la detención del servidor.")
            return False
        report(progress, "start", "Abriendo el servidor de Minecraft.")
        if not await self._start_process(dev_mode):
            raise ServerProcessError("El servidor seguía en ejecución y no pudo reiniciarse.")
        return True

    async def kill(self) -> bool:
        """Kill the process tree when a clean shutdown does not respond.

        Deliberately bypasses the lifecycle lock so it always works as an emergency
        stop; if a restart is in progress, its pending start is cancelled.
        """
        if self._lifecycle_lock.locked():
            self._restart_cancelled = True
        return await self._kill_process()

    async def _kill_process(self) -> bool:
        process = self._process
        if process is None or process.returncode is not None:
            return False

        self._stop_requested = True
        if os.name == "nt":
            # Use the absolute path: a damaged PATH must not break the emergency stop.
            system_root = os.environ.get("SystemRoot", r"C:\Windows")
            try:
                taskkill = await asyncio.create_subprocess_exec(
                    os.path.join(system_root, "System32", "taskkill.exe"),
                    "/PID",
                    str(process.pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await taskkill.wait()
            except OSError as error:
                logger.warning("taskkill unavailable (%s); killing only the launcher process.", error)
                process.kill()
        else:
            process.kill()
        return True

    async def send_command(self, command: str) -> str | None:
        """Write a single command to STDIN without using a shell.

        A server taken back from an earlier panel session has no STDIN: the
        command goes through RCON and its answer is returned (and shown).
        """
        normalized_command = command.strip()
        if not normalized_command:
            raise ServerProcessError("El comando no puede estar vacío.")
        if "\n" in command or "\r" in command:
            raise ServerProcessError("El comando debe ocupar una sola línea.")
        if len(normalized_command) > _COMMAND_MAX_LENGTH:
            raise ServerProcessError("El comando supera el límite de 1000 caracteres.")

        process = self._process
        if process is None or process.returncode is not None:
            raise ServerProcessError("El servidor no está en ejecución.")
        if process.stdin is None:
            return await self._send_rcon(normalized_command)

        try:
            process.stdin.write(f"{normalized_command}\n".encode("utf-8"))
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionError) as error:
            raise ServerProcessError("La consola del servidor ya no acepta comandos.") from error
        return None

    async def send_command_and_wait_for_log(
        self,
        command: str,
        expected_text: str,
        timeout_seconds: float = 30.0,
    ) -> None:
        """Run a command and wait for its confirmation in the console.

        Used so a backup does not compress files while Minecraft is still
        flushing pending world changes to disk.
        """
        sent_at = datetime.now(UTC).isoformat()
        await self.send_command(command)
        deadline = asyncio.get_running_loop().time() + timeout_seconds

        while asyncio.get_running_loop().time() < deadline:
            if any(
                line.timestamp >= sent_at and expected_text.casefold() in line.message.casefold()
                for line in self._log_buffer
            ):
                return
            await asyncio.sleep(0.1)

        raise ServerProcessError(
            f"El servidor no confirmó '{command}' dentro de {timeout_seconds:.0f} segundos."
        )

    async def shutdown(self) -> None:
        """Shut the process down cleanly when FastAPI stops."""
        # The panel is going away: never let an in-flight restart start a new process.
        self._restart_cancelled = True
        if not self.is_running:
            return
        if not await asyncio.to_thread(self._stop_with_panel):
            # stop_with_panel = false: the detached server keeps running; the next panel takes it back.
            logger.info("Leaving the server running (stop_with_panel = false).")
            return

        process = self._process
        assert process is not None
        await self._request_stop()
        try:
            await asyncio.wait_for(process.wait(), timeout=self._settings.graceful_stop_timeout_seconds)
        except TimeoutError:
            logger.warning("El servidor no respondió a /stop; se forzará su cierre.")
            await self._kill_process()
            await process.wait()

    async def wait_until_ready(self, timeout_seconds: float = 120.0) -> None:
        """Wait for Minecraft's readiness line without guessing a fixed startup delay."""
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            if self._state == ServerState.RUNNING:
                return
            if self._state == ServerState.STOPPING:
                raise ServerProcessError("El servidor se está apagando.")
            if not self.is_running:
                raise ServerProcessError("El servidor se cerró antes de terminar de encender.")
            await asyncio.sleep(0.2)
        raise ServerStartTimeoutError("El servidor todavía no terminó de encender.")

    async def wait_until_stopped(self) -> None:
        """Cooperatively wait for the current process to exit."""
        process = self._process
        if process is not None and process.returncode is None:
            await process.wait()

    def _create_reader_task(self, coroutine: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(coroutine)
        self._reader_tasks.add(task)
        task.add_done_callback(self._reader_tasks.discard)
        return task

    async def _read_stream(self, stream: asyncio.StreamReader, stream_name: str) -> None:
        # Read raw chunks instead of ``readline``: a single console line longer
        # than asyncio's 64 KiB limit would kill the reader, the pipe would fill
        # up and Minecraft would freeze while writing its next log line.
        buffer = b""
        skipping = False
        while chunk := await stream.read(_READ_CHUNK_BYTES):
            buffer += chunk
            *lines, buffer = buffer.split(b"\n")
            for raw_line in lines:
                if skipping:
                    skipping = False
                    continue
                await self._record_raw_line(stream_name, raw_line)
            if len(buffer) > _MAX_LINE_BYTES:
                if not skipping:
                    await self._record_raw_line(stream_name, buffer[:_MAX_LINE_BYTES], truncated=True)
                    skipping = True
                buffer = b""
        if buffer and not skipping:
            await self._record_raw_line(stream_name, buffer)

    async def _record_raw_line(self, stream_name: str, raw_line: bytes, *, truncated: bool = False) -> None:
        line = _decode_console(raw_line).rstrip("\r\n")
        if truncated:
            line += " … (línea recortada, era demasiado larga)"
        try:
            await self._record_log(stream_name, line)
        except Exception:
            # One bad line must never stop draining the pipe.
            logger.exception("Could not process a console line")

    async def _watch_process(
        self,
        process: asyncio.subprocess.Process | AdoptedProcess,
        reader: asyncio.Task[None] | None = None,
    ) -> None:
        exit_code = await process.wait()
        # Only this process's own reader: the next session's reader must not delay or be awaited here.
        if reader is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader

        async with self._lock:
            if self._process is not process:
                # Replaced before this watcher finished (start waits for it, so this is a timeout path).
                logger.warning("A previous server process ended after a new one was started.")
                return
            self._process = None
            was_ready = self._ready_notified
            session_started_at = self._session_started_at
            self._online_players.clear()
            self._ready_notified = False
            self._start_requested_time = None
            self._last_join_notified.clear()
            self._last_leave_notified.clear()
            self._last_death_notified.clear()
            # An exit code of 0 (or unknown, for a server taken back) after "Stopping the server" with no
            # crash line is a /stop, also one typed in the game. Otherwise the log decides.
            clean_exit = self._saw_stopping and not self._saw_crash and exit_code in (0, None)
            if self._stop_requested or clean_exit:
                self._state = ServerState.STOPPED
            elif not was_ready:
                self._state = ServerState.START_FAILED
            else:
                self._state = ServerState.CRASHED
            self._adopted = False

        await asyncio.to_thread(self._external_detector.forget_panel_process)
        ending = f" con código {exit_code}" if exit_code is not None else ""
        await self._record_log("system", f"Proceso del servidor finalizado{ending}.")
        if self._state == ServerState.START_FAILED:
            await self._record_log(
                "system", "El servidor se cerró antes de terminar de encender. Revisá los últimos mensajes de la consola."
            )
        await self._broadcast_status()
        if not self._dev_mode:
            if self._state == ServerState.STOPPED:
                self._spawn(discord_service.send_server_stopped(), "discord-server-stopped")
            elif self._state == ServerState.CRASHED:
                crash_report = await crash_analyzer.get_latest_crash_report(since=session_started_at)
                self._spawn(discord_service.send_crash(crash_report), "discord-server-crashed")
        # Test runs (dev mode) never trigger automatic restarts; neither does a server that never came up.
        crashed = self._state == ServerState.CRASHED and not self._dev_mode
        self._dev_mode = False
        if crashed:
            for listener in tuple(self._crash_listeners):
                self._spawn(listener(), "server-crash-listener")

    async def _record_log(self, stream: str, message: str) -> None:
        # Java and mods print absolute paths; never show the host's user folder in the console.
        message = redact_personal_paths(message)
        self._log_seq += 1
        line = TerminalLine(
            timestamp=datetime.now(UTC).isoformat(),
            stream=stream,
            message=message,
            seq=self._log_seq,
        )
        self._log_buffer.append(line)
        if not self._replaying:
            # Replayed history from an adopted server must not set these flags: an old
            # "Stopping the server" line would otherwise mislabel a later crash as a clean stop.
            if _STOPPING_RE.search(message):
                self._saw_stopping = True
                if self._state in (ServerState.RUNNING, ServerState.STARTING):
                    # A /stop typed in the game (or by a plugin) shows up here first.
                    self._state = ServerState.STOPPING
                    await self._broadcast_status()
            if _CRASH_RE.search(message):
                self._saw_crash = True
        if self._replaying:
            # Old lines shown again after taking a server back: no joins, no Discord messages.
            await self._websocket_manager.broadcast_json({"type": "log", "line": asdict(line)})
            return

        # Detect when the server finishes starting up ("Done (X.XXs)!")
        if not self._ready_notified and _SERVER_READY_RE.search(message):
            self._ready_notified = True
            if self._state != ServerState.STOPPING:
                self._state = ServerState.RUNNING
            await self._broadcast_status()

            if not self._dev_mode:
                elapsed_sec = None
                if self._start_requested_time is not None:
                    elapsed_sec = round(asyncio.get_running_loop().time() - self._start_requested_time, 1)

                conn_addr = None
                conn_file = self._settings.panel_directory / ".server_connection.json" if self._settings.panel_directory else None
                if conn_file and conn_file.is_file():
                    try:
                        conn_addr = json.loads(conn_file.read_text(encoding="utf-8")).get("public_address")
                    except Exception:
                        pass
                self._spawn(
                    discord_service.send_server_started(public_address=conn_addr, elapsed_seconds=elapsed_sec),
                    "discord-server-started",
                )

        # Track player join and leave events (debounced against duplicates)
        join_m = _PLAYER_JOIN_RE.search(message)
        if join_m:
            player_name = join_m.group(1)
            now_ts = asyncio.get_running_loop().time()
            if now_ts - self._last_join_notified.get(player_name, 0.0) > 4.0:
                self._last_join_notified[player_name] = now_ts
                self._online_players[player_name] = line.timestamp
                if not self._dev_mode:
                    self._spawn(discord_service.send_player_join(player_name), "discord-player-join")
        else:
            leave_m = _PLAYER_LEAVE_RE.search(message)
            if leave_m:
                player_name = leave_m.group(1)
                now_ts = asyncio.get_running_loop().time()
                if now_ts - self._last_leave_notified.get(player_name, 0.0) > 4.0:
                    self._last_leave_notified[player_name] = now_ts
                    self._online_players.pop(player_name, None)
                    if not self._dev_mode:
                        self._spawn(discord_service.send_player_leave(player_name), "discord-player-leave")
            else:
                death_m = _PLAYER_DEATH_RE.search(message)
                if death_m:
                    player_name = death_m.group(1)
                    now_ts = asyncio.get_running_loop().time()
                    death_text = f"{player_name} {death_m.group(2)}{death_m.group(3)}".strip()
                    if now_ts - self._last_death_notified.get(player_name, 0.0) > 4.0:
                        self._last_death_notified[player_name] = now_ts
                        if not self._dev_mode:
                            self._spawn(discord_service.send_player_death(player_name, death_text), "discord-player-death")
                else:
                    adv_m = _ADVANCEMENT_RE.search(message)
                    if adv_m:
                        player_name = adv_m.group(1)
                        adv_type_raw = adv_m.group(2).lower()
                        adv_title = adv_m.group(3)
                        adv_kind = "desafío" if "challenge" in adv_type_raw else ("meta" if "goal" in adv_type_raw else "logro")
                        if not self._dev_mode:
                            self._spawn(discord_service.send_advancement(player_name, adv_title, adv_kind), "discord-player-adv")

        await self._websocket_manager.broadcast_json({"type": "log", "line": asdict(line)})

    async def _broadcast_status(self) -> None:
        await self._websocket_manager.broadcast_json(
            {
                "type": "status",
                "state": self._state,
                "pid": self._process.pid if self._process else None,
                "dev_mode": self._dev_mode,
                "start_failed": self.start_failed,
            }
        )


server_manager = MinecraftServerManager()
