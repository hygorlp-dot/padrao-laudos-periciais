"""Servidor HTTP estritamente loopback para a Local API."""

from __future__ import annotations

import math
import socket
import tempfile
import time
from pathlib import Path
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread, Timer

from .transport import (
    DOCUMENT_IO_CHUNK_BYTES,
    MAX_DOCUMENT_BYTES,
    LocalApi,
    SeekableContent,
    _error,
    _parse_content_length,
)

# Recusar um body sem drená-lo fecha o socket com bytes pendentes; no Windows
# isso vira RST e o RST apaga a resposta já enviada. O dreno é limitado nas duas
# dimensões: nunca lê mais que o maior body admissível nem por mais que o prazo.
_LINGER_MAX_BYTES = 134_217_728
_LINGER_MAX_SECONDS = 1.0
_LINGER_CHUNK_BYTES = 65_536


@dataclass(frozen=True, slots=True)
class LocalServerConfig:
    host: str = "127.0.0.1"
    port: int = 0
    max_body_bytes: int = 1_048_576
    max_document_body_bytes: int = MAX_DOCUMENT_BYTES
    request_timeout_seconds: float = 5.0
    #: Onde o corpo grande é derramado. `None` = temporário do sistema, que é
    #: varrido e sincronizado por ferramentas de terceiros; material sigiloso
    #: em claro não deve morar lá. A composição aponta para o diretório de
    #: dados do próprio produto.
    spool_dir: str | None = None

    def __post_init__(self):
        if self.host != "127.0.0.1":
            raise ValueError("servidor exige bind loopback literal")
        if type(self.port) is not int:
            raise TypeError("porta local inválida")
        if self.port < 0 or self.port > 65_535:
            raise ValueError("porta local inválida")
        if (
            type(self.max_body_bytes) is not int
            or not 1 <= self.max_body_bytes <= 1_048_576
        ):
            raise ValueError("limite de body inválido")
        if (
            type(self.max_document_body_bytes) is not int
            or not 1 <= self.max_document_body_bytes <= MAX_DOCUMENT_BYTES
        ):
            raise ValueError("limite de documento inválido")
        if (
            isinstance(self.request_timeout_seconds, bool)
            or not isinstance(self.request_timeout_seconds, (int, float))
            or not math.isfinite(self.request_timeout_seconds)
            or self.request_timeout_seconds <= 0
            or self.request_timeout_seconds > 30
        ):
            raise ValueError("timeout local inválido")
        if self.spool_dir is not None:
            if type(self.spool_dir) is not str or not Path(self.spool_dir).is_dir():
                raise ValueError("diretório de spool inválido")


class _ThreadingLocalServer(ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True
    allow_reuse_address = False

    def __init__(self, *args, **kwargs):
        self.serve_ready = Event()
        super().__init__(*args, **kwargs)

    def service_actions(self):
        super().service_actions()
        self.serve_ready.set()

    def handle_error(self, _request, _client_address):
        return


class LocalApiServerStartError(RuntimeError):
    """Falha sanitizada ao iniciar a thread do listener já criado."""


def _handler_for(
    api: LocalApi,
    max_body_bytes: int,
    max_document_body_bytes: int,
    request_timeout_seconds: float,
    spool_dir: str | None = None,
):
    class LocalRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            super().setup()
            self.connection.settimeout(request_timeout_seconds)

        def parse_request(self):
            if not super().parse_request():
                return False
            try:
                canonical_request_line = (
                    self.command.encode("ascii")
                    + b" "
                    + self.path.encode("iso-8859-1")
                    + b" "
                    + self.protocol_version.encode("ascii")
                    + b"\r\n"
                )
            except UnicodeEncodeError:
                canonical_request_line = b""
            if self.raw_requestline != canonical_request_line:
                self.send_error(400)
                return False
            return True

        def handle_one_request(self):
            self._deadline_lock = Lock()
            self._deadline_active = True
            self._deadline_expired = False
            self._deadline_timer = Timer(
                request_timeout_seconds,
                self._expire_request_acquisition,
            )
            self._deadline_timer.daemon = True
            self._deadline_timer.start()
            try:
                return super().handle_one_request()
            finally:
                self._finish_request_acquisition()

        def _expire_request_acquisition(self):
            with self._deadline_lock:
                if not self._deadline_active:
                    return
                self._deadline_expired = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        def _extend_request_acquisition(self, seconds: float) -> None:
            deadline = getattr(self, "_deadline_timer", None)
            if deadline is None:
                return
            with self._deadline_lock:
                if not self._deadline_active or self._deadline_expired:
                    return
                deadline.cancel()
                extended = Timer(seconds, self._expire_request_acquisition)
                extended.daemon = True
                self._deadline_timer = extended
                try:
                    self.connection.settimeout(seconds)
                except OSError:
                    pass
                extended.start()

        def _finish_request_acquisition(self) -> bool:
            deadline = getattr(self, "_deadline_timer", None)
            if deadline is None:
                return not getattr(self, "_deadline_expired", False)
            with self._deadline_lock:
                self._deadline_active = False
                expired = self._deadline_expired
            deadline.cancel()
            deadline.join()
            self._deadline_timer = None
            return not expired

        def _write_response(self, response):
            is_head = getattr(self, "command", None) == "HEAD"
            self.request_version = self.protocol_version
            self.send_response_only(response.status)
            for name, value in response.headers.items():
                if is_head and name.lower() == "content-length":
                    value = "0"
                self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            if not is_head:
                try:
                    if type(response.body) is bytes:
                        self.wfile.write(response.body)
                    else:
                        try:
                            while block := response.body.stream.read(DOCUMENT_IO_CHUNK_BYTES):
                                self.wfile.write(block)
                        finally:
                            response.body.close()
                except ConnectionError:
                    pass
            self.close_connection = True

        def _handle_request(self):
            self._unread_body_bytes = 0
            if self.request_version != self.protocol_version:
                return _error(400, "INVALID_REQUEST")
            duplicate_sensitive_header = any(
                len(self.headers.get_all(name, [])) != 1
                for name in ("Host",)
            ) or any(
                len(self.headers.get_all(name, [])) > 1
                for name in (
                    "Content-Length",
                    "Content-Type",
                    "Origin",
                    "Transfer-Encoding",
                    "X-Document-Filename",
                    "X-Local-API-Token",
                )
            )
            raw_length = self.headers.get("Content-Length", "0")
            try:
                length = _parse_content_length(raw_length)
            except (TypeError, ValueError):
                length = -1
            if duplicate_sensitive_header:
                self._unread_body_bytes = max(length, 0)
                response = _error(400, "INVALID_REQUEST")
            else:
                # O teto vem da MESMA autoridade que `LocalApi.handle` usa. Derivar
                # de `is_document_upload` aqui deixava qualquer rota de teto ampliado
                # (recuperação) presa no teto JSON legado sobre HTTP real, embora
                # passasse nos testes in-process.
                body_limit = api.request_body_limit(self.command, self.path)
                if length < 0 or length > body_limit:
                    self._unread_body_bytes = max(length, 0)
                    self.close_connection = True
                    response = _error(400, "INVALID_REQUEST")
                elif api.is_unsupported_recovery_mutation(self.command, self.path):
                    # Authorize and reject before creating a spool or reading the
                    # package. The connection is closed after a bounded drain.
                    self._unread_body_bytes = length
                    self.close_connection = True
                    response = api.handle(
                        self.command,
                        self.path,
                        dict(self.headers.items()),
                        b"",
                    )
                else:
                    spool = None
                    try:
                        if length and api.is_large_binary_upload(self.command, self.path):
                            self._extend_request_acquisition(
                                max(request_timeout_seconds, 30.0)
                            )
                            spool = tempfile.SpooledTemporaryFile(max_size=1_048_576, mode="w+b", dir=spool_dir)
                            remaining = length
                            while remaining:
                                block = self.rfile.read(min(DOCUMENT_IO_CHUNK_BYTES, remaining))
                                if not block:
                                    return _error(400, "INVALID_REQUEST")
                                spool.write(block)
                                remaining -= len(block)
                            spool.seek(0)
                            body = SeekableContent(spool, length)
                        else:
                            body = self.rfile.read(length) if length else b""
                            if len(body) != length:
                                return _error(400, "INVALID_REQUEST")
                        if not self._finish_request_acquisition():
                            return _error(400, "INVALID_REQUEST")
                        response = api.handle(
                            self.command, self.path, dict(self.headers.items()), body
                        )
                    except (TimeoutError, OSError):
                        return _error(400, "INVALID_REQUEST")
                    finally:
                        if spool is not None:
                            spool.close()
            return response


        def _drain_refused_body(self):
            """Fechar com bytes ainda na fila força RST, e o RST DESCARTA a
            resposta já escrita — o cliente vê "conexão perdida" em vez da
            recusa honesta. Drenamos o que o par ainda envia, limitado em
            bytes E em tempo, para que a resposta chegue de fato.
            """
            pendente = getattr(self, "_unread_body_bytes", 0)
            if pendente <= 0:
                return
            restante = min(pendente, _LINGER_MAX_BYTES)
            prazo = time.monotonic() + _LINGER_MAX_SECONDS
            try:
                anterior = self.connection.gettimeout()
            except OSError:
                return
            try:
                while restante > 0:
                    folga = prazo - time.monotonic()
                    if folga <= 0:
                        break
                    self.connection.settimeout(folga)
                    bloco = self.connection.recv(min(_LINGER_CHUNK_BYTES, restante))
                    if not bloco:
                        break
                    restante -= len(bloco)
            except OSError:
                pass
            finally:
                self._unread_body_bytes = 0
                try:
                    self.connection.settimeout(anterior)
                except OSError:
                    pass

        def _dispatch(self):
            try:
                response = self._handle_request()
            except Exception:
                response = _error(
                    500,
                    "INTERNAL_SERVER_ERROR",
                    "falha interna da API local",
                )
            acquisition_complete = self._finish_request_acquisition()
            if not acquisition_complete:
                response = _error(400, "INVALID_REQUEST")
            try:
                self._write_response(response)
            except ConnectionError:
                self.close_connection = True
            self._drain_refused_body()

        def send_error(self, code, _message=None, _explain=None):
            self._finish_request_acquisition()
            if code == 501:
                response = _error(405, "METHOD_NOT_ALLOWED")
            else:
                response = _error(400, "INVALID_REQUEST")
            try:
                self._write_response(response)
            except ConnectionError:
                self.close_connection = True

        do_GET = _dispatch
        do_POST = _dispatch
        do_PUT = _dispatch
        do_PATCH = _dispatch
        do_DELETE = _dispatch
        do_OPTIONS = _dispatch

        def log_message(self, _format, *_args):
            return

    return LocalRequestHandler


class LocalApiServer:
    def __init__(
        self,
        api: LocalApi,
        config: LocalServerConfig | None = None,
    ):
        if type(api) is not LocalApi:
            raise TypeError("LocalApi inválida")
        self._config = LocalServerConfig() if config is None else config
        if type(self._config) is not LocalServerConfig:
            raise TypeError("configuração local inválida")
        if api.body_limits != (
            self._config.max_body_bytes,
            self._config.max_document_body_bytes,
        ):
            raise ValueError("limites do servidor e transporte divergem")
        self._recovery_mutation_supported = api.recovery_mutation_supported
        self._server = _ThreadingLocalServer(
            (self._config.host, self._config.port),
            _handler_for(
                api,
                self._config.max_body_bytes,
                self._config.max_document_body_bytes,
                self._config.request_timeout_seconds,
                self._config.spool_dir,
            ),
        )
        self._thread: Thread | None = None
        self._serve_stopped = Event()
        self._serve_error: Exception | None = None
        self._closed = False
        self._lifecycle_lock = Lock()

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._server.server_address
        return str(host), int(port)

    @property
    def recovery_mutation_supported(self) -> bool:
        return self._recovery_mutation_supported

    def start(self) -> tuple[str, int]:
        with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError("servidor local fechado")
            if self._thread is not None:
                raise RuntimeError("servidor local já iniciado")
            self._thread = Thread(
                target=self._serve,
                name="local-api-loopback",
                daemon=True,
            )
            try:
                self._thread.start()
            except RuntimeError as exc:
                self._thread = None
                self._closed = True
                self._server.server_close()
                raise LocalApiServerStartError(
                    "servidor local não pôde iniciar"
                ) from exc
            for _ in range(500):
                if self._server.serve_ready.wait(timeout=0.01):
                    break
                if self._serve_stopped.is_set():
                    break
            if not self._server.serve_ready.is_set():
                self._closed = True
                self._server.server_close()
                self._thread.join(timeout=5)
                self._thread = None
                raise LocalApiServerStartError("servidor local indisponivel")
            if self._serve_stopped.is_set() or not self._thread.is_alive():
                cause = self._serve_error
                self._closed = True
                self._server.server_close()
                self._thread.join(timeout=5)
                self._thread = None
                raise LocalApiServerStartError(
                    "servidor local indisponivel"
                ) from cause
            return self.address

    def _serve(self) -> None:
        try:
            self._server.serve_forever(poll_interval=0.01)
        except Exception as exc:
            self._serve_error = exc
        finally:
            self._serve_stopped.set()

    def close(self) -> None:
        with self._lifecycle_lock:
            if self._closed:
                return
            self._closed = True
            if self._thread is not None:
                self._server.shutdown()
                self._thread.join(timeout=5)
            self._server.server_close()
