"""Política browser-facing e forwarding opaco do produto local."""

from __future__ import annotations

import http.client
import json
import mimetypes
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlsplit

from ..streaming import (
    DOCUMENT_IO_CHUNK_BYTES,
    MAX_DOCUMENT_BYTES,
    SeekableContent,
    StreamBody,
    as_seekable_content,
)


_CANONICAL_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_PHOTO_ID = re.compile(r"PHOTO-[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}")
_ASSET_PATH = re.compile(r"/assets/[A-Za-z0-9][A-Za-z0-9._-]*")
_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; font-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}

__all__ = [
    "DOCUMENT_IO_CHUNK_BYTES",
    "MAX_DOCUMENT_BYTES",
    "ProductBridge",
    "SeekableContent",
]


@dataclass(frozen=True, slots=True)
class BridgeResponse:
    status: int
    headers: MappingProxyType
    body: bytes | StreamBody


def _response(status: int, body: bytes, content_type: str, *, cache: str) -> BridgeResponse:
    headers = {
        "Content-Type": content_type,
        "Content-Length": str(len(body)),
        "Cache-Control": cache,
        **_SECURITY_HEADERS,
    }
    return BridgeResponse(status, MappingProxyType(headers), body)


def _error(status: int, code: str, message: str) -> BridgeResponse:
    body = json.dumps(
        {"error": {"code": code, "message": message}},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return _response(
        status,
        body,
        "application/json; charset=utf-8",
        cache="no-store",
    )


def _canonical_path(target: str) -> str:
    if type(target) is not str or not target.startswith("/") or any(ord(character) < 32 or character.isspace() for character in target) or "%" in target or "\\" in target:
        raise ValueError("target inválido")
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError("target inválido")
    return parsed.path


def _is_spa_path(path: str) -> bool:
    if path == "/":
        return True
    segments = path.removeprefix("/").split("/")
    return all(segment not in {"", ".", ".."} for segment in segments)


_RECOVERY_UPLOAD_TARGETS = frozenset({"/v1/recovery/verify", "/v1/recovery/staging"})
_SETTING_KIND = re.compile(r"[A-Z][A-Z_]{2,40}_V1")
_ASSET_ROLES = frozenset({"PRIMARY_LOGO", "SYMBOL", "WATERMARK", "SIGNATURE_IMAGE", "PROFESSIONAL_SEAL", "BACKGROUND", "DEFAULT_WORD_TEMPLATE"})
_ASSET_UPLOAD = re.compile(r"/v1/installation/assets/(" + "|".join(sorted(_ASSET_ROLES)) + r")")
_TEST_DOCUMENT = "/v1/installation/test-document"
_ASSET_CONTENT = re.compile(r"/v1/installation/assets/(" + "|".join(sorted(_ASSET_ROLES)) + r")/content")


def _proxy_target(path: str, method: str) -> str | None:
    if path == "/app-api/v1/workspaces" and method in {"GET", "POST"}:
        return "/v1/workspaces"
    if path == "/app-api/v1/recovery" and method == "GET":
        return "/v1/recovery"
    if path == "/app-api/v1/ai-assistant/status" and method == "GET":
        return "/v1/ai-assistant/status"
    # Recuperação (#183): sem estas rotas, proteger ou restaurar uma perícia
    # continuaria exigindo terminal — bloqueador de produto.
    installation_prefix = "/app-api/v1/installation/"
    if path.startswith(installation_prefix):
        remainder = path[len(installation_prefix):].split("/")
        if remainder == ["settings"] and method == "GET":
            return "/v1/installation/settings"
        if remainder == ["test-document"] and method == "GET":
            return "/v1/installation/test-document"
        if len(remainder) == 2 and remainder[0] == "settings" and _SETTING_KIND.fullmatch(remainder[1]) and method == "PUT":
            return f"/v1/installation/settings/{remainder[1]}"
        if len(remainder) == 3 and remainder[0] == "settings" and _SETTING_KIND.fullmatch(remainder[1]) and ((remainder[2] == "history" and method == "GET") or (remainder[2] == "restore" and method == "POST")):
            return f"/v1/installation/settings/{remainder[1]}/{remainder[2]}"
        if len(remainder) == 2 and remainder[0] == "assets" and remainder[1] in _ASSET_ROLES and method == "POST":
            return f"/v1/installation/assets/{remainder[1]}"
        if len(remainder) == 3 and remainder[0] == "assets" and remainder[1] in _ASSET_ROLES and ((remainder[2] in {"content", "history"} and method == "GET") or (remainder[2] in {"removal", "restore"} and method == "POST")):
            return f"/v1/installation/assets/{remainder[1]}/{remainder[2]}"
        return None
    recovery_prefix = "/app-api/v1/recovery/"
    if path.startswith(recovery_prefix):
        remainder = path[len(recovery_prefix) :].split("/")
        if len(remainder) == 1 and remainder[0] in {"verify", "staging"} and method == "POST":
            return f"/v1/recovery/{remainder[0]}"
        if (
            len(remainder) == 2
            and _CANONICAL_UUID.fullmatch(remainder[0])
            and remainder[1] in {"promote", "discard", "abandon"}
            and method == "POST"
        ):
            return f"/v1/recovery/{remainder[0]}/{remainder[1]}"
        return None
    prefix = "/app-api/v1/workspaces/"
    if path.startswith(prefix):
        remainder = path[len(prefix) :].split("/")
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "materials" and method in {"GET", "POST"}:
            return f"/v1/workspaces/{remainder[0]}/materials"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "backup" and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/backup"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "case-analysis" and method in {"GET", "POST"}:
            return f"/v1/workspaces/{remainder[0]}/{remainder[1]}"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "case-analysis" and remainder[2] in {"items", "reviews"} and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/case-analysis/{remainder[2]}"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "case-analysis" and ((remainder[2] == "intake" and method == "GET") or (remainder[2] in {"questions", "document-inventory"} and method == "POST")):
            return f"/v1/workspaces/{remainder[0]}/case-analysis/{remainder[2]}"
        # #266: estado da derivacao de cada documento e nova tentativa explicita.
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "material-processing" and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/material-processing"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "material-processing" and _CANONICAL_UUID.fullmatch(remainder[2]) and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/material-processing/{remainder[2]}"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "pje-intake" and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/{remainder[1]}"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:] == ["pje-intake", "availability"] and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/pje-intake/availability"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "pericial-planning" and method in {"GET", "POST", "PUT"}:
            return f"/v1/workspaces/{remainder[0]}/{remainder[1]}"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "inspection-session" and method in {"GET", "POST", "PUT"}:
            return f"/v1/workspaces/{remainder[0]}/{remainder[1]}"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "inspection-session" and remainder[2] in {"visit-context", "successor", "reuse"} and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/inspection-session/{remainder[2]}"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:] == ["inspection-session", "reuse-candidates"] and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/inspection-session/reuse-candidates"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] in {"offline-inspection", "offline-sync"} and method in ({"GET", "POST", "PUT"} if remainder[1] == "offline-inspection" else {"POST"}):
            return f"/v1/workspaces/{remainder[0]}/{remainder[1]}"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "offline-inspection" and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/offline-inspection/{remainder[2]}"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:] == ["offline-device", "revoke"] and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/offline-device/revoke"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "offline-device" and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/offline-device"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:] == ["offline-device", "replace"] and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/offline-device/replace"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "technical-snapshot" and method in {"GET", "POST", "PUT"}:
            return f"/v1/workspaces/{remainder[0]}/{remainder[1]}"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "technical-snapshot" and remainder[2] in {"evidence-proposals", "evidence-reviews", "method-selections", "finding-proposals", "finding-reviews", "successor"} and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/technical-snapshot/{remainder[2]}"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "construction-defect-analysis" and method in {"GET", "POST"}:
            return f"/v1/workspaces/{remainder[0]}/{remainder[1]}"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "photo-library" and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/photo-library"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "photo-library" and remainder[2] in {"photos", "descriptions", "selection", "removals"} and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/photo-library/{remainder[2]}"
        if len(remainder) == 5 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:3] == ["photo-library", "photos"] and _PHOTO_ID.fullmatch(remainder[3]) and remainder[4] == "thumbnail" and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/photo-library/photos/{remainder[3]}/thumbnail"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "property-record" and method in {"GET", "PUT"}:
            return f"/v1/workspaces/{remainder[0]}/property-record"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:] == ["property-record", "proposals"] and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/property-record/proposals"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "settings-snapshot" and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/settings-snapshot"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:] == ["settings-snapshot", "refresh"] and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/settings-snapshot/refresh"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "process-number" and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/process-number"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "process-participants" and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/process-participants"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:] == ["process-participants", "decisions"] and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/process-participants/decisions"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "site-location" and method in {"GET", "PUT"}:
            return f"/v1/workspaces/{remainder[0]}/{remainder[1]}"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:] == ["site-location", "confirmation"] and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/site-location/confirmation"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "expert-profile" and method in {"GET", "PUT"}:
            return f"/v1/workspaces/{remainder[0]}/{remainder[1]}"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "report-snapshot" and method in {"GET", "POST", "PUT"}:
            return f"/v1/workspaces/{remainder[0]}/{remainder[1]}"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "delivery-snapshot" and method in {"GET", "POST"}:
            return f"/v1/workspaces/{remainder[0]}/{remainder[1]}"
        # #291: situacao do fluxo, somente leitura.
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "workflow-status" and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/workflow-status"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "budget-snapshot" and method in {"GET", "POST"}:
            return f"/v1/workspaces/{remainder[0]}/{remainder[1]}"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "delivery-templates" and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/{remainder[1]}"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "delivery-supporting-files" and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/{remainder[1]}"
        if len(remainder) == 2 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "inspection-photos" and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/inspection-photos"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "pericial-planning" and remainder[2] in {"decisions", "successor"} and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/pericial-planning/{remainder[2]}"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:] == ["report-snapshot", "reviews"] and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/report-snapshot/reviews"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "construction-defect-analysis" and remainder[2] in {"pathology-reviews", "successor"} and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/construction-defect-analysis/{remainder[2]}"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:] == ["report-snapshot", "versions"] and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/report-snapshot/versions"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:] == ["report-snapshot", "draft-amendments"] and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/report-snapshot/draft-amendments"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:] == ["delivery-templates", "default"] and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/delivery-templates/default"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "report-snapshot" and remainder[2] in {"sources", "audit-trail", "preflight"} and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/report-snapshot/{remainder[2]}"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "delivery-snapshot" and remainder[2] in {"render", "package-artifacts", "reviews", "finalize", "deliver", "reissue"} and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/delivery-snapshot/{remainder[2]}"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:] == ["delivery-snapshot", "history"] and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/delivery-snapshot/history"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:] == ["budget-snapshot", "history"] and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/budget-snapshot/history"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "budget-snapshot" and remainder[2] in {"items", "effort-estimates", "travel-estimates", "third-party-estimates", "proposals", "court-approvals", "expenses", "payments", "close"} and method == "POST":
            return f"/v1/workspaces/{remainder[0]}/budget-snapshot/{remainder[2]}"
        if len(remainder) == 4 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1:3] == ["delivery-snapshot", "artifacts"] and _CANONICAL_UUID.fullmatch(remainder[3]) and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/delivery-snapshot/artifacts/{remainder[3]}"
        if len(remainder) == 3 and _CANONICAL_UUID.fullmatch(remainder[0]) and remainder[1] == "materials" and _CANONICAL_UUID.fullmatch(remainder[2]) and method == "GET":
            return f"/v1/workspaces/{remainder[0]}/materials/{remainder[2]}"
        if (
            len(remainder) == 3
            and _CANONICAL_UUID.fullmatch(remainder[0])
            and remainder[1:]
            == [
                "process-metadata",
                "source-span-confirmations",
            ]
            and method == "POST"
        ):
            return f"/v1/workspaces/{remainder[0]}/process-metadata/source-span-confirmations"
    process_case_suffix = "/process-case"
    if method in {"GET", "POST"} and path.startswith(prefix) and path.endswith(process_case_suffix):
        workspace_id = path[len(prefix) : -len(process_case_suffix)]
        if _CANONICAL_UUID.fullmatch(workspace_id):
            return f"/v1/workspaces/{workspace_id}/process-case"
    process_metadata_suffix = "/process-metadata"
    if method == "GET" and path.startswith(prefix) and path.endswith(process_metadata_suffix):
        workspace_id = path[len(prefix) : -len(process_metadata_suffix)]
        if _CANONICAL_UUID.fullmatch(workspace_id):
            return f"/v1/workspaces/{workspace_id}/process-metadata"
    if method == "GET" and path.startswith(prefix):
        workspace_id = path[len(prefix) :]
        if _CANONICAL_UUID.fullmatch(workspace_id):
            return f"/v1/workspaces/{workspace_id}"
    return None


class ProductBridge:
    """Executa somente política HTTP e forwarding; não interpreta domínio."""

    def __init__(
        self,
        *,
        frontend_root: str | Path,
        public_origin: str,
        upstream_address: tuple[str, int],
        token: str,
        max_body_bytes: int,
        max_document_body_bytes: int,
        request_timeout_seconds: float,
        recovery_mutation_supported: bool,
    ):
        root = Path(frontend_root).resolve()
        if not root.is_dir() or not (root / "index.html").is_file():
            raise ValueError("build frontend inválido")
        if not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", public_origin):
            raise ValueError("origem local inválida")
        if type(upstream_address) is not tuple or len(upstream_address) != 2 or upstream_address[0] != "127.0.0.1" or type(upstream_address[1]) is not int or not 1 <= upstream_address[1] <= 65_535:
            raise ValueError("upstream local inválido")
        if type(token) is not str or len(token) < 32:
            raise ValueError("token local inválido")
        if type(max_body_bytes) is not int or not 1 <= max_body_bytes <= 1_048_576:
            raise ValueError("limite de body inválido")
        if type(max_document_body_bytes) is not int or not 1 <= max_document_body_bytes <= MAX_DOCUMENT_BYTES:
            raise ValueError("limite de documento inválido")
        if type(recovery_mutation_supported) is not bool:
            raise TypeError("autoridade de recuperação inválida")
        self._frontend_root = root
        self._public_origin = public_origin
        self._public_host = public_origin.removeprefix("http://")
        self._upstream_address = upstream_address
        self._token = token
        self._max_body_bytes = max_body_bytes
        self._max_document_body_bytes = max_document_body_bytes
        self._request_timeout_seconds = request_timeout_seconds
        self._recovery_mutation_supported = recovery_mutation_supported

    def is_unsupported_recovery_mutation(self, method: str, target: str) -> bool:
        """Consult the application authority before acquiring a recovery body."""

        if self._recovery_mutation_supported:
            return False
        try:
            normalized_method = method.upper()
            path = _canonical_path(target)
        except (AttributeError, TypeError, ValueError):
            return False
        upstream_target = _proxy_target(path, normalized_method)
        return normalized_method == "POST" and (
            upstream_target == "/v1/recovery/staging"
            or bool(
                upstream_target
                and re.fullmatch(
                    rf"/v1/recovery/{_CANONICAL_UUID.pattern}/(promote|discard|abandon)",
                    upstream_target,
                )
            )
        )

    def request_body_limit(self, method: str, target: str) -> int:
        """Mantém JSON no teto legado e amplia somente o POST documental exato."""

        try:
            normalized_method = method.upper()
            path = _canonical_path(target)
        except (AttributeError, TypeError, ValueError):
            return self._max_body_bytes
        upstream_target = _proxy_target(path, normalized_method)
        if normalized_method == "POST" and upstream_target is not None and upstream_target.endswith(("/materials", "/inspection-photos", "/delivery-templates", "/delivery-supporting-files")):
            return self._max_document_body_bytes
        if normalized_method == "POST" and upstream_target in _RECOVERY_UPLOAD_TARGETS:
            return self._max_document_body_bytes
        if normalized_method == "POST" and upstream_target is not None and _ASSET_UPLOAD.fullmatch(upstream_target):
            return self._max_document_body_bytes
        return self._max_body_bytes

    def _response_body_limit(self, method: str, upstream_target: str) -> int:
        # O pacote de backup embute todo o conteúdo privado do workspace: sem o
        # teto documental a resposta seria truncada e a exportação, inalcançável.
        if method == "POST" and re.fullmatch(
            rf"/v1/workspaces/{_CANONICAL_UUID.pattern}/backup", upstream_target
        ):
            return self._max_document_body_bytes
        if method == "GET" and re.fullmatch(
            rf"/v1/workspaces/{_CANONICAL_UUID.pattern}/materials/"
            rf"{_CANONICAL_UUID.pattern}",
            upstream_target,
        ):
            return self._max_document_body_bytes
        if method == "GET" and re.fullmatch(
            rf"/v1/workspaces/{_CANONICAL_UUID.pattern}/delivery-snapshot/artifacts/"
            rf"{_CANONICAL_UUID.pattern}", upstream_target,
        ):
            return self._max_document_body_bytes
        if method == "GET" and (_ASSET_CONTENT.fullmatch(upstream_target) or upstream_target == _TEST_DOCUMENT):
            return self._max_document_body_bytes
        return self._max_body_bytes

    def _upstream_timeout_for(self, method: str, upstream_target: str) -> float:
        # Operações locais pesadas (empacotamento de backup com PDFs reais,
        # conversão Word 16 -> PDF e verificação/promoção de recovery) podem
        # legitimamente ultrapassar 30 s sem que o serviço local esteja fora.
        if method == "POST" and (
            re.fullmatch(
                rf"/v1/workspaces/{_CANONICAL_UUID.pattern}/(?:backup|delivery-snapshot/render)",
                upstream_target,
            )
            or upstream_target in _RECOVERY_UPLOAD_TARGETS
            or re.fullmatch(
                rf"/v1/recovery/sessions/{_CANONICAL_UUID.pattern}/promote",
                upstream_target,
            )
        ):
            return max(self._request_timeout_seconds, 180.0)
        return self._request_timeout_seconds

    def __repr__(self) -> str:
        return f"ProductBridge(public_origin={self._public_origin!r})"

    def _browser_request_allowed(self, method: str, headers: dict[str, str]) -> bool:
        if headers.get("host") != self._public_host:
            return False
        origin = headers.get("origin")
        fetch_site = headers.get("sec-fetch-site")
        if method in {"POST", "PUT"}:
            return origin == self._public_origin and fetch_site == "same-origin"
        if origin is not None and origin != self._public_origin:
            return False
        return fetch_site is None or fetch_site in {"none", "same-origin"}

    def _static(self, path: str, method: str) -> BridgeResponse:
        if method not in {"GET", "HEAD"}:
            return _error(405, "METHOD_NOT_ALLOWED", "método não permitido")
        if path == "/assets" or path.startswith("/assets/"):
            if _ASSET_PATH.fullmatch(path) is None:
                return _error(404, "NOT_FOUND", "recurso local não encontrado")
            candidate = self._frontend_root / path.removeprefix("/")
            cache = "public, max-age=31536000, immutable"
        elif _is_spa_path(path):
            candidate = self._frontend_root / "index.html"
            cache = "no-store"
        else:
            return _error(404, "NOT_FOUND", "recurso local não encontrado")
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self._frontend_root) or not resolved.is_file():
            return _error(404, "NOT_FOUND", "recurso local não encontrado")
        body = resolved.read_bytes()
        content_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
        if resolved.suffix == ".js":
            content_type = "text/javascript"
        response = _response(status=200, body=body, content_type=content_type, cache=cache)
        if method == "HEAD":
            return BridgeResponse(response.status, response.headers, b"")
        return response

    def _forward(
        self,
        method: str,
        upstream_target: str,
        headers: dict[str, str],
        body: bytes | SeekableContent,
    ) -> BridgeResponse:
        recovery_upload = method == "POST" and upstream_target in _RECOVERY_UPLOAD_TARGETS
        asset_upload = method == "POST" and _ASSET_UPLOAD.fullmatch(upstream_target) is not None
        request_limit = self._max_document_body_bytes if (method == "POST" and upstream_target.endswith(("/materials", "/inspection-photos", "/delivery-templates", "/delivery-supporting-files"))) or recovery_upload or asset_upload else self._max_body_bytes
        body_size = len(body) if type(body) is bytes else as_seekable_content(body).byte_size
        if body_size > request_limit:
            return _error(400, "INVALID_PRODUCT_REQUEST", "requisição local inválida")
        upstream_headers = {
            "Host": f"{self._upstream_address[0]}:{self._upstream_address[1]}",
            "X-Local-API-Token": self._token,
        }
        if method in {"POST", "PUT"}:
            content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            is_document = upstream_target.endswith("/materials")
            is_photo = upstream_target.endswith("/inspection-photos")
            is_template = upstream_target.endswith("/delivery-templates")
            is_supporting = upstream_target.endswith("/delivery-supporting-files")
            template_types = {"application/vnd.openxmlformats-officedocument.wordprocessingml.document", "application/vnd.ms-word.document.macroenabled.12"}
            supporting_types = {"application/pdf", "image/jpeg", "image/png", *template_types}
            asset_types = {"image/jpeg", "image/png", *template_types}
            if content_type not in ({"application/pdf"} if is_document else {"image/jpeg", "image/png"} if is_photo else template_types if is_template else supporting_types if is_supporting else {"application/octet-stream"} if recovery_upload else asset_types if asset_upload else {"application/json"}):
                return _error(400, "INVALID_PRODUCT_REQUEST", "requisição local inválida")
            if is_document or is_photo or is_template or is_supporting or asset_upload:
                filename = headers.get("x-document-filename", "")
                if not filename or len(filename) > 1024 or not filename.isascii() or any(ord(character) < 33 or ord(character) > 126 for character in filename):
                    return _error(400, "INVALID_PRODUCT_REQUEST", "requisição local inválida")
                upstream_headers["X-Document-Filename"] = filename
            if asset_upload:
                expected = headers.get("x-expected-revision", "")
                if expected != "none" and not (expected.isascii() and expected.isdecimal() and len(expected) <= 9):
                    return _error(400, "INVALID_PRODUCT_REQUEST", "requisição local inválida")
                upstream_headers["X-Expected-Revision"] = expected
            upstream_headers["Content-Type"] = content_type
            upstream_headers["Content-Length"] = str(body_size)
        connection = http.client.HTTPConnection(
            *self._upstream_address,
            timeout=self._upstream_timeout_for(method, upstream_target),
        )
        retained_connection = False
        try:
            if type(body) is SeekableContent:
                body.rewind()
                upstream_body = body.stream
            else:
                upstream_body = body or None
            connection.request(method, upstream_target, body=upstream_body, headers=upstream_headers)
            upstream = connection.getresponse()
            response_limit = self._response_body_limit(method, upstream_target)
            is_document_read = response_limit == self._max_document_body_bytes and method == "GET"
            if is_document_read and upstream.status == 200:
                raw_length = upstream.getheader("Content-Length") or ""
                content_type = (upstream.getheader("Content-Type") or "").split(";", 1)[0].strip().lower()
                allowed_delivery_types = {
                    "application/pdf",
                    "image/jpeg",
                    "image/png",
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    "application/vnd.ms-word.document.macroenabled.12",
                }
                delivery_read = "/delivery-snapshot/artifacts/" in upstream_target
                asset_read = _ASSET_CONTENT.fullmatch(upstream_target) is not None
                test_document = upstream_target == _TEST_DOCUMENT
                allowed = (
                    allowed_delivery_types if delivery_read
                    else {"image/jpeg", "image/png"} if asset_read
                    else {"application/vnd.openxmlformats-officedocument.wordprocessingml.document", "application/vnd.ms-word.document.macroenabled.12"} if test_document
                    else {"application/pdf"}
                )
                if not raw_length.isascii() or not raw_length.isdecimal() or int(raw_length) > response_limit or content_type not in allowed:
                    return _error(502, "INVALID_LOCAL_API_RESPONSE", "resposta local inválida")
                length = int(raw_length)
                retained_connection = True
                body_stream = StreamBody(upstream, length, connection.close)
                headers_out = MappingProxyType(
                    {
                        "Content-Type": content_type,
                        "Content-Length": str(length),
                        "Cache-Control": "no-store",
                        **_SECURITY_HEADERS,
                    }
                )
                return BridgeResponse(upstream.status, headers_out, body_stream)
            response_body = upstream.read(response_limit + 1)
            if len(response_body) > response_limit:
                return _error(502, "INVALID_LOCAL_API_RESPONSE", "resposta local inválida")
            content_type = upstream.getheader("Content-Type") or "application/json; charset=utf-8"
            return _response(
                upstream.status,
                response_body,
                content_type,
                cache="no-store",
            )
        except (OSError, TimeoutError, http.client.HTTPException):
            return _error(503, "LOCAL_API_UNAVAILABLE", "serviço local indisponível")
        finally:
            if not retained_connection:
                connection.close()

    def handle(
        self,
        method: str,
        target: str,
        headers: dict[str, str],
        body: bytes | SeekableContent,
    ) -> BridgeResponse:
        try:
            normalized_method = method.upper()
            path = _canonical_path(target)
            normalized_headers = {key.lower(): value for key, value in headers.items()}
            if not self._browser_request_allowed(normalized_method, normalized_headers):
                return _error(
                    403,
                    "FORBIDDEN_PRODUCT_REQUEST",
                    "requisição local não autorizada",
                )
            upstream_target = _proxy_target(path, normalized_method)
            if path == "/app-api" or path.startswith("/app-api/"):
                if upstream_target is None:
                    status = 405 if path == "/app-api/v1/workspaces" else 404
                    return _error(status, "NOT_FOUND", "rota local não disponível")
                if self.is_unsupported_recovery_mutation(normalized_method, target):
                    return _error(
                        501,
                        "RECOVERY_PLATFORM_UNSUPPORTED",
                        "a recuperacao mutavel de workspace e suportada somente no Windows",
                    )
                return self._forward(
                    normalized_method,
                    upstream_target,
                    normalized_headers,
                    body,
                )
            return self._static(path, normalized_method)
        except (OSError, TypeError, ValueError):
            return _error(400, "INVALID_PRODUCT_REQUEST", "requisição local inválida")
