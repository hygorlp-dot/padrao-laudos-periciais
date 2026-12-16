import http.client
import json
import math
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from threading import Event, Thread

import pytest

from scripts.backend_contract.product_bridge import server as product_bridge_server
from scripts.backend_contract.product_bridge.transport import ProductBridge, _proxy_target

from scripts.backend_contract.product_bridge.composition import build_product_runtime
from scripts.backend_contract.product_bridge.server import (
    ProductBridgeConfig,
    ProductBridgeServer,
    ProductBridgeServerStartError,
)

from tests.request_worker_probe import live_request_workers


TOKEN = "product-bridge-test-token-with-sufficient-entropy"


def frontend_build(tmp_path: Path) -> Path:
    root = tmp_path / "dist"
    assets = root / "assets"
    assets.mkdir(parents=True)
    (root / "index.html").write_text(
        '<!doctype html><div id="root"></div><script type="module" src="/assets/app.js"></script>',
        encoding="utf-8",
    )
    (assets / "app.js").write_text('document.title="Sistema Pericial";', encoding="utf-8")
    return root


PRODUCT_BRIDGE_CLIENT_TIMEOUT_SECONDS = 30.0


def request(
    runtime,
    method,
    target,
    *,
    headers=None,
    body=None,
    raw_body=None,
    timeout=PRODUCT_BRIDGE_CLIENT_TIMEOUT_SECONDS,
):
    """Issue a test-only request with a bounded socket-I/O timeout.

    ``HTTPConnection`` applies this bound to each blocking socket operation;
    it is not a wall-clock deadline for the complete request lifecycle.
    """

    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
        or timeout > 30
    ):
        raise ValueError("client operation timeout invalid")
    if body is not None and raw_body is not None:
        raise ValueError("request body is ambiguous")
    encoded = raw_body if raw_body is not None else (None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8"))
    request_headers = dict(headers or {})
    if encoded is not None:
        request_headers.setdefault("Content-Type", "application/octet-stream" if raw_body is not None else "application/json")
        request_headers.setdefault("Content-Length", str(len(encoded)))
    connection = http.client.HTTPConnection(*runtime.address, timeout=timeout)
    try:
        connection.request(method, target, body=encoded, headers=request_headers)
        response = connection.getresponse()
        payload = response.read()
        return response.status, dict(response.getheaders()), payload
    finally:
        connection.close()


def browser_mutation_headers(runtime):
    return {
        "Origin": runtime.origin,
        "Sec-Fetch-Site": "same-origin",
    }


def raw_request(runtime, payload: bytes) -> bytes:
    client = socket.create_connection(runtime.address, timeout=5)
    try:
        client.sendall(payload)
        client.shutdown(socket.SHUT_WR)
        chunks = []
        while chunk := client.recv(65_536):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        client.close()


def test_product_bridge_config_requires_literal_loopback():
    with pytest.raises(ValueError, match="loopback"):
        ProductBridgeConfig(host="0.0.0.0")
    with pytest.raises(ValueError, match="loopback"):
        ProductBridgeConfig(host="localhost")
    with pytest.raises(ValueError, match="porta"):
        ProductBridgeConfig(port=80)


@pytest.mark.parametrize("recovery_action", ("verify", "staging"))
def test_recovery_upload_spools_large_body_at_product_http_boundary(
    monkeypatch, tmp_path, recovery_action
):
    spool_dir = tmp_path / "product-data-spool"
    spool_dir.mkdir()
    created_spools = []
    spool_calls = []
    real_spooled_temporary_file = tempfile.SpooledTemporaryFile

    def tracked_spooled_temporary_file(*, max_size, mode, dir):
        spool_calls.append((max_size, mode, dir))
        spool = real_spooled_temporary_file(max_size=max_size, mode=mode, dir=dir)
        created_spools.append(spool)
        return spool

    monkeypatch.setattr(
        product_bridge_server.tempfile,
        "SpooledTemporaryFile",
        tracked_spooled_temporary_file,
    )
    bridge = ProductBridgeServer(
        frontend_root=frontend_build(tmp_path),
        upstream_address=("127.0.0.1", 9),
        token=TOKEN,
        recovery_mutation_supported=True,
        config=ProductBridgeConfig(
            max_body_bytes=1_048_576,
            max_document_body_bytes=3 * 1_048_576,
            spool_dir=str(spool_dir),
            upstream_timeout_seconds=0.1,
        ),
    )
    bridge.start()
    try:
        status, _headers, _body = request(
            bridge,
            "POST",
            f"/app-api/v1/recovery/{recovery_action}",
            headers={
                **browser_mutation_headers(bridge),
                "Content-Type": "application/octet-stream",
            },
            raw_body=b"x" * (2 * 1_048_576),
        )
    finally:
        bridge.close()

    assert status == 503
    assert spool_calls == [(1_048_576, "w+b", str(spool_dir))]
    assert created_spools[0]._rolled is True


@pytest.mark.parametrize(
    ("method", "target"),
    (
        ("PUT", "/app-api/v1/recovery/verify"),
        ("POST", "/app-api/v1/recovery/verify/extra"),
        (
            "POST",
            "/app-api/v1/recovery/11111111-1111-4111-8111-111111111111/promote",
        ),
    ),
)
def test_recovery_spool_authority_stays_limited_to_exact_upload_routes(
    monkeypatch, tmp_path, method, target
):
    spool_dir = tmp_path / "product-data-spool"
    spool_dir.mkdir()
    spool_calls = []
    real_spooled_temporary_file = tempfile.SpooledTemporaryFile

    def tracked_spooled_temporary_file(*, max_size, mode, dir):
        spool_calls.append((max_size, mode, dir))
        return real_spooled_temporary_file(max_size=max_size, mode=mode, dir=dir)

    monkeypatch.setattr(
        product_bridge_server.tempfile,
        "SpooledTemporaryFile",
        tracked_spooled_temporary_file,
    )
    bridge = ProductBridgeServer(
        frontend_root=frontend_build(tmp_path),
        upstream_address=("127.0.0.1", 9),
        token=TOKEN,
        recovery_mutation_supported=True,
        config=ProductBridgeConfig(
            max_body_bytes=1_048_576,
            max_document_body_bytes=3 * 1_048_576,
            spool_dir=str(spool_dir),
            upstream_timeout_seconds=0.1,
        ),
    )
    bridge.start()
    try:
        status, _headers, _body = request(
            bridge,
            method,
            target,
            headers={
                **browser_mutation_headers(bridge),
                "Content-Type": "application/octet-stream",
            },
            raw_body=b"x" * (2 * 1_048_576),
        )
    finally:
        bridge.close()

    assert status == 400
    assert spool_calls == []


@pytest.mark.parametrize(
    ("method", "resource"),
    (("GET", "expert-profile"), ("PUT", "expert-profile"), ("GET", "report-snapshot"), ("POST", "report-snapshot"), ("PUT", "report-snapshot")),
)
def test_product_bridge_allowlists_report_foundation_routes(method, resource):
    workspace = "11111111-1111-4111-8111-111111111111"
    assert _proxy_target(f"/app-api/v1/workspaces/{workspace}/{resource}", method) == f"/v1/workspaces/{workspace}/{resource}"


def test_product_bridge_allowlists_only_the_explicit_report_review_command():
    workspace = "11111111-1111-4111-8111-111111111111"
    path = f"/app-api/v1/workspaces/{workspace}/report-snapshot/reviews"
    assert _proxy_target(path, "POST") == f"/v1/workspaces/{workspace}/report-snapshot/reviews"
    assert _proxy_target(path, "PUT") is None
    amendment = f"/app-api/v1/workspaces/{workspace}/report-snapshot/draft-amendments"
    assert _proxy_target(amendment, "POST") == f"/v1/workspaces/{workspace}/report-snapshot/draft-amendments"


def test_product_bridge_allowlists_only_delivery_foundation_resources_and_commands():
    workspace = "11111111-1111-4111-8111-111111111111"
    for resource, method in (("delivery-templates", "POST"), ("delivery-supporting-files", "POST"), ("delivery-snapshot", "GET"), ("delivery-snapshot", "POST")):
        path = f"/app-api/v1/workspaces/{workspace}/{resource}"
        assert _proxy_target(path, method) == f"/v1/workspaces/{workspace}/{resource}"
    for action in ("render", "package-artifacts", "reviews", "finalize", "deliver", "reissue"):
        path = f"/app-api/v1/workspaces/{workspace}/delivery-snapshot/{action}"
        assert _proxy_target(path, "POST") == f"/v1/workspaces/{workspace}/delivery-snapshot/{action}"
        assert _proxy_target(path, "PUT") is None
    history = f"/app-api/v1/workspaces/{workspace}/delivery-snapshot/history"
    assert _proxy_target(history, "GET") == f"/v1/workspaces/{workspace}/delivery-snapshot/history"
    content_id = "22222222-2222-4222-8222-222222222222"
    artifact = f"/app-api/v1/workspaces/{workspace}/delivery-snapshot/artifacts/{content_id}"
    assert _proxy_target(artifact, "GET") == f"/v1/workspaces/{workspace}/delivery-snapshot/artifacts/{content_id}"


def test_product_bridge_allowlists_only_budget_snapshot_and_history() -> None:
    workspace = "11111111-1111-4111-8111-111111111111"
    snapshot = f"/app-api/v1/workspaces/{workspace}/budget-snapshot"
    history = f"{snapshot}/history"
    for method in ("GET", "POST"):
        assert _proxy_target(snapshot, method) == f"/v1/workspaces/{workspace}/budget-snapshot"
    assert _proxy_target(snapshot, "PUT") is None
    assert _proxy_target(history, "GET") == f"/v1/workspaces/{workspace}/budget-snapshot/history"
    assert _proxy_target(history, "POST") is None
    for action in (
        "items",
        "effort-estimates",
        "travel-estimates",
        "third-party-estimates",
        "proposals",
        "court-approvals",
        "expenses",
        "payments",
        "close",
    ):
        path = f"{snapshot}/{action}"
        assert _proxy_target(path, "POST") == f"/v1/workspaces/{workspace}/budget-snapshot/{action}"
        assert _proxy_target(path, "PUT") is None


@pytest.mark.parametrize("media_type", ("image/jpeg", "image/png"))
def test_delivery_image_response_streams_through_product_bridge(monkeypatch, tmp_path, media_type):
    payload = b"synthetic-verified-image"

    class Response:
        status = 200

        def getheader(self, name):
            return {"Content-Length": str(len(payload)), "Content-Type": media_type}.get(name)

        def read(self, _limit=None):
            return payload

    class Connection:
        def __init__(self, *_args, **_kwargs): pass
        def request(self, *_args, **_kwargs): pass
        def getresponse(self): return Response()
        def close(self): pass

    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    bridge = ProductBridge(
        frontend_root=frontend_build(tmp_path), public_origin="http://127.0.0.1:49152",
        upstream_address=("127.0.0.1", 49153), token=TOKEN, max_body_bytes=1024,
        max_document_body_bytes=1024, request_timeout_seconds=5,
        recovery_mutation_supported=True,
    )
    workspace = "11111111-1111-4111-8111-111111111111"
    content_id = "22222222-2222-4222-8222-222222222222"
    response = bridge.handle(
        "GET", f"/app-api/v1/workspaces/{workspace}/delivery-snapshot/artifacts/{content_id}",
        {"Host": "127.0.0.1:49152"}, b"",
    )
    assert response.status == 200
    assert response.headers["Content-Type"] == media_type


@pytest.mark.parametrize("value", (0, -1, 31, True, float("inf"), float("nan")))
def test_product_bridge_config_rejects_invalid_upstream_timeouts(value):
    with pytest.raises(ValueError, match="timeout upstream"):
        ProductBridgeConfig(upstream_timeout_seconds=value)


def test_product_bridge_serves_build_and_spa_deep_links_without_secret(tmp_path):
    root = frontend_build(tmp_path)
    runtime = build_product_runtime(tmp_path / "product.db", root, token=TOKEN)
    try:
        runtime.start()
        for target in ("/", "/pericias/11111111-1111-4111-8111-111111111111/vistoria"):
            status, headers, body = request(runtime, "GET", target)
            assert status == 200
            assert body == (root / "index.html").read_bytes()
            assert TOKEN.encode() not in body
            assert headers["Content-Security-Policy"].startswith("default-src 'self'")
            assert headers["X-Content-Type-Options"] == "nosniff"
            assert "Access-Control-Allow-Origin" not in headers
        status, _headers, body = request(runtime, "GET", "/assets/app.js")
        assert status == 200
        assert body == (root / "assets" / "app.js").read_bytes()
        assert TOKEN.encode() not in body
    finally:
        runtime.close()


def test_unknown_browser_route_loads_the_spa_router(tmp_path):
    root = frontend_build(tmp_path)
    runtime = build_product_runtime(tmp_path / "unknown-route.db", root, token=TOKEN)
    try:
        runtime.start()
        status, headers, body = request(runtime, "GET", "/teste-inexistente")
    finally:
        runtime.close()

    assert status == 200
    assert headers["Content-Type"] == "text/html"
    assert body == (root / "index.html").read_bytes()


def test_unknown_browser_route_supports_head_without_a_body(tmp_path):
    root = frontend_build(tmp_path)
    runtime = build_product_runtime(tmp_path / "unknown-head.db", root, token=TOKEN)
    try:
        runtime.start()
        status, headers, body = request(runtime, "HEAD", "/teste-inexistente")
    finally:
        runtime.close()

    assert status == 200
    assert headers["Content-Type"] == "text/html"
    assert headers["Content-Length"] == "0"
    assert body == b""


def test_missing_asset_never_falls_back_to_the_spa(tmp_path):
    root = frontend_build(tmp_path)
    runtime = build_product_runtime(tmp_path / "missing-asset.db", root, token=TOKEN)
    try:
        runtime.start()
        status, headers, body = request(runtime, "GET", "/assets/inexistente.js")
    finally:
        runtime.close()

    assert status == 404
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    assert body != (root / "index.html").read_bytes()
    assert json.loads(body)["error"]["code"] == "NOT_FOUND"


@pytest.mark.parametrize("target", ("/app-api", "/app-api/rota-inexistente"))
def test_unknown_app_api_route_never_falls_back_to_the_spa(tmp_path, target):
    root = frontend_build(tmp_path)
    runtime = build_product_runtime(tmp_path / "unknown-api.db", root, token=TOKEN)
    try:
        runtime.start()
        status, headers, body = request(runtime, "GET", target)
    finally:
        runtime.close()

    assert status == 404
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    assert body != (root / "index.html").read_bytes()
    assert json.loads(body)["error"]["code"] == "NOT_FOUND"


def test_non_get_browser_route_never_falls_back_to_the_spa(tmp_path):
    root = frontend_build(tmp_path)
    runtime = build_product_runtime(tmp_path / "unknown-post.db", root, token=TOKEN)
    try:
        runtime.start()
        status, headers, body = request(
            runtime,
            "POST",
            "/teste-inexistente",
            headers=browser_mutation_headers(runtime),
            body={"name": "não é navegação"},
        )
    finally:
        runtime.close()

    assert status == 405
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    assert body != (root / "index.html").read_bytes()
    assert json.loads(body)["error"]["code"] == "METHOD_NOT_ALLOWED"


@pytest.mark.parametrize(
    "headers",
    (
        {},
        {"Origin": "https://attacker.example", "Sec-Fetch-Site": "cross-site"},
        {"Origin": "null", "Sec-Fetch-Site": "same-origin"},
        {"Origin": "http://127.0.0.1:1", "Sec-Fetch-Site": "same-origin"},
    ),
)
def test_browser_facing_mutation_fails_closed_without_exact_product_origin(tmp_path, headers):
    runtime = build_product_runtime(tmp_path / "blocked.db", frontend_build(tmp_path), token=TOKEN)
    try:
        runtime.start()
        status, response_headers, body = request(
            runtime,
            "POST",
            "/app-api/v1/workspaces",
            headers=headers,
            body={"name": "Não deve existir"},
        )
        assert status == 403
        assert json.loads(body)["error"]["code"] == "FORBIDDEN_PRODUCT_REQUEST"
        assert TOKEN.encode() not in body
        assert "Access-Control-Allow-Origin" not in response_headers
        listed_status, _listed_headers, listed_body = request(runtime, "GET", "/app-api/v1/workspaces")
        assert listed_status == 200
        assert json.loads(listed_body) == {"items": []}
    finally:
        runtime.close()


def test_same_origin_mutation_is_forwarded_and_token_stays_server_side(tmp_path):
    runtime = build_product_runtime(tmp_path / "allowed.db", frontend_build(tmp_path), token=TOKEN)
    try:
        runtime.start()
        status, headers, body = request(
            runtime,
            "POST",
            "/app-api/v1/workspaces",
            headers=browser_mutation_headers(runtime),
            body={"name": "Perícia Árvore"},
        )
        assert status == 201
        created = json.loads(body)
        assert created["name"] == "Perícia Árvore"
        assert TOKEN.encode() not in body
        assert "Access-Control-Allow-Origin" not in headers
        assert TOKEN not in repr(runtime)
    finally:
        runtime.close()


def test_case_analysis_bridge_saves_and_reopens_canonical_snapshot(tmp_path):
    payload = json.loads((Path(__file__).parent / "fixtures/case-analysis-snapshot-v1.json").read_text(encoding="utf-8"))
    runtime = build_product_runtime(
        tmp_path / "analysis.db",
        frontend_build(tmp_path),
        token=TOKEN,
        private_root=tmp_path / "private",
    )
    try:
        runtime.start()
        workspace_status, _, workspace_body = request(
            runtime,
            "POST",
            "/app-api/v1/workspaces",
            headers=browser_mutation_headers(runtime),
            body={"name": "Análise sintética"},
        )
        workspace_id = json.loads(workspace_body)["workspace_id"]
        payload["workspace_id"] = workspace_id
        payload["judicial_context_workspace_id"] = workspace_id
        imported = []
        for index in range(3):
            content = f"%PDF-1.7\nbridge-synthetic-{index}\n%%EOF\n".encode()
            status, _, body = request(
                runtime,
                "POST",
                f"/app-api/v1/workspaces/{workspace_id}/materials",
                headers={
                    **browser_mutation_headers(runtime),
                    "Content-Type": "application/pdf",
                    "X-Document-Filename": f"synthetic-{index}.pdf",
                },
                raw_body=content,
            )
            assert status == 201, body
            imported.append(json.loads(body))
        source_by_id = {}
        for document, material in zip(payload["documents"], imported, strict=True):
            document["storage_content_id"] = material["content_id"]
            document["source_sha256"] = material["checksum_sha256"]
            source_by_id[document["document_id"]] = material["checksum_sha256"]
        for collection in (
            "claims",
            "counterarguments",
            "decisions",
            "pericial_objects",
            "questions",
            "events",
            "technical_document_references",
            "gaps",
            "conflicts",
        ):
            for item in payload[collection]:
                for provenance in item["provenance"]:
                    provenance["workspace_id"] = workspace_id
                    provenance["source_document_sha256"] = source_by_id[provenance["source_document_id"]]
        context = payload["judicial_context"]
        for owner in [context, *context["entities"], *context["participants"], *context["representation_links"], *context["access_relations"]]:
            for source in owner["provenance"]:
                source["source_sha256"] = source_by_id[source["source_document_id"]]
        saved_status, _, saved_body = request(
            runtime,
            "POST",
            f"/app-api/v1/workspaces/{workspace_id}/case-analysis",
            headers=browser_mutation_headers(runtime),
            body={},
        )
        get_status, _, get_body = request(runtime, "GET", f"/app-api/v1/workspaces/{workspace_id}/case-analysis")
    finally:
        runtime.close()

    assert workspace_status == 201
    assert saved_status == 201
    assert get_status == 200
    assert json.loads(get_body)["snapshot"] == json.loads(saved_body)["snapshot"]
    assert TOKEN.encode() not in saved_body + get_body


def test_case_analysis_bridge_allowlists_only_existing_mutation_commands():
    workspace_id = "11111111-1111-4111-8111-111111111111"
    base = f"/app-api/v1/workspaces/{workspace_id}/case-analysis"

    for action in ("items", "reviews"):
        path = f"{base}/{action}"
        assert _proxy_target(path, "POST") == f"/v1/workspaces/{workspace_id}/case-analysis/{action}"
        assert _proxy_target(path, "PUT") is None
        assert _proxy_target(f"{path}/extra", "POST") is None


def test_existing_frontend_stage_commands_reach_domain_state_through_real_bridge(tmp_path):
    runtime = build_product_runtime(
        tmp_path / "stage-commands.db",
        frontend_build(tmp_path),
        token=TOKEN,
        private_root=tmp_path / "private",
    )

    def json_request(method, target, body=None):
        status, _headers, raw = request(
            runtime,
            method,
            target,
            headers=browser_mutation_headers(runtime),
            body=body,
        )
        return status, json.loads(raw) if raw else None

    runtime.start()
    try:
        status, workspace = json_request(
            "POST", "/app-api/v1/workspaces", {"name": "Fluxo de comandos sintético"}
        )
        assert status == 201, workspace
        workspace_id = workspace["workspace_id"]
        root = f"/app-api/v1/workspaces/{workspace_id}"
        status, _, raw = request(
            runtime,
            "POST",
            f"{root}/materials",
            headers={
                **browser_mutation_headers(runtime),
                "Content-Type": "application/pdf",
                "X-Document-Filename": "fonte-sintetica.pdf",
            },
            raw_body=b"%PDF-1.7\nsynthetic ProductBridge stage source\n%%EOF\n",
        )
        assert status == 201, raw

        status, analysis = json_request("POST", f"{root}/case-analysis", {})
        assert status == 201, analysis
        document_id = analysis["snapshot"]["documents"][0]["document_id"]
        case_items = (
            ("PERICIAL_OBJECT", "Objeto técnico sintético."),
            ("PERICIAL_QUESTION", "Qual condição foi observada?"),
        )
        question_id = None
        for item_kind, text in case_items:
            status, analysis = json_request(
                "POST",
                f"{root}/case-analysis/items",
                {
                    "expected_revision": analysis["revision"],
                    "item_kind": item_kind,
                    "text": text,
                    "source_document_id": document_id,
                    "page_or_span": "p. 1",
                    "technical_subjects": ["tema sintético"],
                    "values": {},
                },
            )
            assert status == 200, analysis
            collection = {
                "PERICIAL_OBJECT": "pericial_objects",
                "PERICIAL_QUESTION": "questions",
            }[item_kind]
            item_id = analysis["snapshot"][collection][-1]["item_id"]
            if item_kind == "PERICIAL_QUESTION":
                question_id = item_id
            status, analysis = json_request(
                "POST",
                f"{root}/case-analysis/reviews",
                {
                    "expected_revision": analysis["revision"],
                    "target_item_id": item_id,
                    "action": "CONFIRM",
                    "corrected_value": None,
                    "reviewer": "PROFESSIONAL-001",
                    "reason": "Revisão humana sintética.",
                },
            )
            assert status == 200, analysis

        status, planning = json_request(
            "POST", f"{root}/pericial-planning", {"title": "Plano sintético"}
        )
        assert status == 201, planning
        planned_item = planning["snapshot"]["inspection_requirements"][0]
        status, planning = json_request(
            "POST",
            f"{root}/pericial-planning/decisions",
            {
                "expected_revision": planning["revision"],
                "target_item_id": planned_item["item_id"],
                "action": "APPROVE",
                "reviewer": "PROFESSIONAL-001",
                "reason": "Plano sintético aprovado.",
                "decided_value": None,
            },
        )
        assert status == 200, planning
        status, inspection = json_request(
            "POST",
            f"{root}/inspection-session",
            {
                "responsible_professional": "PROFESSIONAL-001",
                "location_context": "Local sintético",
                "participant_references": [],
            },
        )
        assert status == 201, inspection

        status, technical = json_request("POST", f"{root}/technical-snapshot", {})
        assert status == 201, technical
        status, technical = json_request(
            "POST",
            f"{root}/technical-snapshot/evidence-proposals",
            {
                "source_kind": "CASE_QUESTION",
                "source_id": question_id,
                "proposition": "O quesito integra a cadeia técnica sintética.",
                "why_relevant": "Autoridade processual sintética.",
                "expected_revision": technical["revision"],
            },
        )
        assert status == 200, technical
        evidence_id = technical["snapshot"]["evidence_items"][-1]["evidence_id"]
        status, technical = json_request(
            "POST",
            f"{root}/technical-snapshot/evidence-reviews",
            {
                "evidence_id": evidence_id,
                "action": "APPROVE",
                "professional_id": "PROFESSIONAL-001",
                "reason": "Evidência sintética conferida.",
                "expected_revision": technical["revision"],
            },
        )
        assert status == 200, technical
        status, technical = json_request(
            "POST",
            f"{root}/technical-snapshot/method-selections",
            {
                "evidence_id": evidence_id,
                "method_identity": "Método sintético",
                "procedure": "Conferência da fonte vinculada.",
                "output": "Fonte confirmada.",
                "professional_id": "PROFESSIONAL-001",
                "expected_revision": technical["revision"],
            },
        )
        assert status == 200, technical
        method_id = technical["snapshot"]["method_applications"][-1][
            "method_application_id"
        ]
        status, technical = json_request(
            "POST",
            f"{root}/technical-snapshot/finding-proposals",
            {
                "method_application_id": method_id,
                "technical_proposition": "A fonte sintética foi vinculada.",
                "scope": "Teste de reachability.",
                "limitation": "Somente dados sintéticos.",
                "uncertainty": "Fixture controlada.",
                "uncertainty_impact": "Não afeta o teste.",
                "contrary_evidence_ids": [],
                "expected_revision": technical["revision"],
            },
        )
        assert status == 200, technical
        proposal_id = technical["snapshot"]["finding_proposals"][-1]["proposal_id"]
        status, technical = json_request(
            "POST",
            f"{root}/technical-snapshot/finding-reviews",
            {
                "proposal_id": proposal_id,
                "action": "APPROVE",
                "professional_id": "PROFESSIONAL-001",
                "reason": "Achado sintético aprovado.",
                "modified_proposition": None,
                "resolve_conflicts": False,
                "expected_revision": technical["revision"],
            },
        )
        assert status == 200, technical
        assert technical["snapshot"]["coverage"]["effective_findings"] == 1

        status, budget = json_request(
            "POST",
            f"{root}/budget-snapshot",
            {"process_id": None, "appointment_id": None},
        )
        assert status == 201, budget
        budget_commands = (
            (
                "items",
                {
                    "category": "PROFESSIONAL_HOURS",
                    "description": "Horas sintéticas",
                    "quantity": "2.00",
                    "unit_amount": "100.00",
                },
            ),
            (
                "effort-estimates",
                {
                    "professional_id": "PROFESSIONAL-001",
                    "estimated_hours": "2.00",
                    "hourly_amount": "100.00",
                },
            ),
            (
                "travel-estimates",
                {
                    "distance_km": "10.00",
                    "amount_per_km": "2.00",
                    "description": "Deslocamento sintético",
                },
            ),
            (
                "third-party-estimates",
                {
                    "provider_description": "Laboratório sintético",
                    "amount": "50.00",
                    "currency": "BRL",
                },
            ),
        )
        for action, values in budget_commands:
            status, budget = json_request(
                "POST",
                f"{root}/budget-snapshot/{action}",
                {"expected_revision": budget["revision"], **values},
            )
            assert status == 200, (action, budget)

        status, device = json_request("GET", f"{root}/offline-device")
        assert status == 200, device
        status, revoked = json_request(
            "POST", f"{root}/offline-device/revoke", {"confirm": True}
        )
        assert status == 200 and revoked == {"revoked": True}
        status, replacement = json_request(
            "POST",
            f"{root}/offline-device/replace",
            {"expected_device_id": device["device_id"], "confirm": True},
        )
        assert status == 200, replacement
        assert replacement["device_id"] != device["device_id"]
    finally:
        runtime.close()


def test_pericial_planning_bridge_allowlist_is_exact():
    workspace_id = "11111111-1111-4111-8111-111111111111"

    assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/pericial-planning", "GET") == f"/v1/workspaces/{workspace_id}/pericial-planning"
    assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/pericial-planning", "PUT") == f"/v1/workspaces/{workspace_id}/pericial-planning"
    assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/pericial-planning", "POST") == f"/v1/workspaces/{workspace_id}/pericial-planning"
    assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/pericial-planning/decisions", "POST") == f"/v1/workspaces/{workspace_id}/pericial-planning/decisions"
    assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/pericial-planning/decisions", "GET") is None
    assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/pericial-planning/successor", "POST") == f"/v1/workspaces/{workspace_id}/pericial-planning/successor"
    assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/pericial-planning/successor", "GET") is None
    assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/pericial-planning/other", "POST") is None
    assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/pericial-planning", "DELETE") is None
    for resource in ("technical-snapshot", "construction-defect-analysis"):
        assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/{resource}/successor", "POST") == f"/v1/workspaces/{workspace_id}/{resource}/successor"
        assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/{resource}/successor", "GET") is None
    for action in ("successor", "reuse"):
        assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/inspection-session/{action}", "POST") == f"/v1/workspaces/{workspace_id}/inspection-session/{action}"
        assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/inspection-session/{action}", "GET") is None
    assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/inspection-session/reuse-candidates", "GET") == f"/v1/workspaces/{workspace_id}/inspection-session/reuse-candidates"
    assert _proxy_target(f"/app-api/v1/workspaces/{workspace_id}/inspection-session/reuse-candidates", "POST") is None


def test_inspection_session_bridge_allowlist_is_exact():
    workspace_id = "11111111-1111-4111-8111-111111111111"
    path = f"/app-api/v1/workspaces/{workspace_id}/inspection-session"
    assert _proxy_target(path, "GET") == f"/v1/workspaces/{workspace_id}/inspection-session"
    assert _proxy_target(path, "PUT") == f"/v1/workspaces/{workspace_id}/inspection-session"
    assert _proxy_target(path, "POST") == f"/v1/workspaces/{workspace_id}/inspection-session"
    assert _proxy_target(path + "/findings", "GET") is None
    photo_path = f"/app-api/v1/workspaces/{workspace_id}/inspection-photos"
    assert _proxy_target(photo_path, "POST") == f"/v1/workspaces/{workspace_id}/inspection-photos"
    assert _proxy_target(photo_path, "GET") is None
    offline_path = f"/app-api/v1/workspaces/{workspace_id}/offline-inspection"
    assert _proxy_target(offline_path, "POST") == f"/v1/workspaces/{workspace_id}/offline-inspection"
    assert _proxy_target(offline_path, "PUT") == f"/v1/workspaces/{workspace_id}/offline-inspection"
    assert _proxy_target(offline_path, "GET") == f"/v1/workspaces/{workspace_id}/offline-inspection"
    sync_path = f"/app-api/v1/workspaces/{workspace_id}/offline-sync"
    assert _proxy_target(sync_path, "POST") == f"/v1/workspaces/{workspace_id}/offline-sync"
    assert _proxy_target(sync_path, "PUT") is None
    assert _proxy_target(f"{offline_path}/OFFLINE-PACKAGE-001", "GET") == f"/v1/workspaces/{workspace_id}/offline-inspection/OFFLINE-PACKAGE-001"
    revoke_path = f"/app-api/v1/workspaces/{workspace_id}/offline-device/revoke"
    assert _proxy_target(revoke_path, "POST") == f"/v1/workspaces/{workspace_id}/offline-device/revoke"
    device_path = f"/app-api/v1/workspaces/{workspace_id}/offline-device"
    replace_path = f"{device_path}/replace"
    assert _proxy_target(device_path, "GET") == f"/v1/workspaces/{workspace_id}/offline-device"
    assert _proxy_target(replace_path, "POST") == f"/v1/workspaces/{workspace_id}/offline-device/replace"
    assert _proxy_target(device_path, "POST") is None
    assert _proxy_target(replace_path, "PUT") is None


def test_technical_snapshot_bridge_allowlist_is_exact():
    workspace_id = "11111111-1111-4111-8111-111111111111"
    path = f"/app-api/v1/workspaces/{workspace_id}/technical-snapshot"
    assert _proxy_target(path, "GET") == f"/v1/workspaces/{workspace_id}/technical-snapshot"
    assert _proxy_target(path, "PUT") == f"/v1/workspaces/{workspace_id}/technical-snapshot"
    assert _proxy_target(path, "POST") == f"/v1/workspaces/{workspace_id}/technical-snapshot"
    assert _proxy_target(path + "/auto-final-answer", "POST") is None
    assert _proxy_target(path, "DELETE") is None
    for action in (
        "evidence-proposals",
        "evidence-reviews",
        "method-selections",
        "finding-proposals",
        "finding-reviews",
    ):
        command = f"{path}/{action}"
        assert _proxy_target(command, "POST") == f"/v1/workspaces/{workspace_id}/technical-snapshot/{action}"
        assert _proxy_target(command, "PUT") is None
        assert _proxy_target(f"{command}/extra", "POST") is None


def test_construction_defect_bridge_allowlist_is_purpose_specific():
    workspace_id = "11111111-1111-4111-8111-111111111111"
    path = f"/app-api/v1/workspaces/{workspace_id}/construction-defect-analysis"
    reviews = f"{path}/pathology-reviews"
    assert _proxy_target(path, "GET") == f"/v1/workspaces/{workspace_id}/construction-defect-analysis"
    assert _proxy_target(path, "POST") == f"/v1/workspaces/{workspace_id}/construction-defect-analysis"
    assert _proxy_target(reviews, "POST") == f"/v1/workspaces/{workspace_id}/construction-defect-analysis/pathology-reviews"
    assert _proxy_target(path, "PUT") is None
    assert _proxy_target(reviews, "PUT") is None
    assert _proxy_target(f"{path}/execute", "POST") is None


@pytest.mark.parametrize(
    "duplicate_headers",
    (
        "Host: attacker.invalid\r\n",
        "Origin: http://attacker.invalid\r\n",
        "Content-Length: 2\r\n",
    ),
)
def test_duplicate_security_headers_fail_closed(tmp_path, duplicate_headers):
    runtime = build_product_runtime(tmp_path / "duplicates.db", frontend_build(tmp_path), token=TOKEN)
    runtime.start()
    try:
        payload = (
            "POST /app-api/v1/workspaces HTTP/1.1\r\n"
            f"Host: {runtime.address[0]}:{runtime.address[1]}\r\n"
            f"Origin: {runtime.origin}\r\n"
            "Sec-Fetch-Site: same-origin\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 2\r\n"
            f"{duplicate_headers}"
            "\r\n{}"
        ).encode("ascii")
        response = raw_request(runtime, payload)
    finally:
        runtime.close()

    assert response.split(b"\r\n", 1)[0].endswith(b" 400 Bad Request")
    assert TOKEN.encode() not in response


def test_absolute_form_and_truncated_body_fail_closed(tmp_path):
    runtime = build_product_runtime(tmp_path / "framing.db", frontend_build(tmp_path), token=TOKEN)
    runtime.start()
    host = f"{runtime.address[0]}:{runtime.address[1]}"
    try:
        absolute = raw_request(
            runtime,
            (f"GET http://{host}/ HTTP/1.1\r\nHost: {host}\r\n\r\n").encode("ascii"),
        )
        truncated = raw_request(
            runtime,
            (
                f"POST /app-api/v1/workspaces HTTP/1.1\r\nHost: {host}\r\nOrigin: {runtime.origin}\r\nSec-Fetch-Site: same-origin\r\nContent-Type: application/json\r\nContent-Length: 10\r\n\r\n{{}}"
            ).encode("ascii"),
        )
    finally:
        runtime.close()

    assert absolute.split(b"\r\n", 1)[0].endswith(b" 400 Bad Request")
    assert truncated.split(b"\r\n", 1)[0].endswith(b" 400 Bad Request")


def test_upstream_failure_is_sanitized_and_token_never_reaches_public_bytes(tmp_path):
    root = frontend_build(tmp_path)
    assert all(TOKEN.encode() not in path.read_bytes() for path in root.rglob("*.*"))
    bridge = ProductBridgeServer(
        frontend_root=root,
        upstream_address=("127.0.0.1", 9),
        token=TOKEN,
        recovery_mutation_supported=True,
    )
    bridge.start()
    try:
        status, _headers, body = request(bridge, "GET", "/app-api/v1/workspaces")
        missing_status, _missing_headers, missing_body = request(bridge, "GET", "/assets/missing.js")
    finally:
        bridge.close()

    assert status == 503
    assert json.loads(body)["error"]["code"] == "LOCAL_API_UNAVAILABLE"
    assert missing_status == 404
    assert TOKEN.encode() not in body + missing_body


@pytest.mark.parametrize(
    ("method", "target"),
    (
        (
            "GET",
            "/app-api/v1/workspaces/11111111-1111-4111-8111-111111111111/artifacts/LAUDO/X/revisions",
        ),
        ("DELETE", "/app-api/v1/workspaces"),
        ("POST", "/app-api/v1/other"),
        ("GET", "/../scripts/backend_contract/application/models.py"),
        ("GET", "/assets/../index.html"),
        ("GET", "/%2e%2e/scripts/backend_contract/application/models.py"),
        ("GET", "/..\\scripts\\backend_contract\\application\\models.py"),
    ),
)
def test_bridge_exposes_only_the_workspace_slice(tmp_path, method, target):
    runtime = build_product_runtime(tmp_path / "allowlist.db", frontend_build(tmp_path), token=TOKEN)
    try:
        runtime.start()
        status, _headers, body = request(
            runtime,
            method,
            target,
            headers=browser_mutation_headers(runtime),
            body={"name": "x"} if method == "POST" else None,
        )
        assert status in {400, 404, 405}
        assert TOKEN.encode() not in body
    finally:
        runtime.close()


def test_missing_frontend_build_fails_before_runtime_is_exposed(tmp_path):
    with pytest.raises(ValueError, match="frontend"):
        build_product_runtime(tmp_path / "missing.db", tmp_path / "missing", token=TOKEN)


def test_close_is_idempotent_after_start(tmp_path):
    runtime = build_product_runtime(tmp_path / "close.db", frontend_build(tmp_path), token=TOKEN)
    runtime.start()
    runtime.close()
    runtime.close()


def _product_shutdown_completed(runtime) -> bool:
    bridge = runtime._bridge
    server = bridge._server
    bridge_thread = bridge._thread
    request_workers_dead = not live_request_workers(server)
    return (
        runtime._closed
        and bridge_thread is not None
        and not bridge_thread.is_alive()
        and server.socket.fileno() == -1
        and request_workers_dead
    )


def _wait_for_product_shutdown(runtime, closing, *, deadline_seconds: float) -> bool:
    deadline = time.monotonic() + deadline_seconds
    while closing.is_alive() and time.monotonic() < deadline:
        Event().wait(0.01)
    return not closing.is_alive() and _product_shutdown_completed(runtime)


@pytest.mark.parametrize("slow_part", ("body", "header"))
def test_slow_drip_cannot_hold_product_runtime_shutdown(tmp_path, slow_part):
    runtime = build_product_runtime(
        tmp_path / "slow-drip.db",
        frontend_build(tmp_path),
        token=TOKEN,
        config=ProductBridgeConfig(request_timeout_seconds=0.1),
    )
    # The guard is derived from the server's existing 5 s serve-thread join
    # bound plus the configured 0.1 s request deadline and a bounded
    # scheduling margin; it is not a product timeout or a retry.
    shutdown_deadline = 5.0 + runtime._bridge._config.request_timeout_seconds + 1.0
    drip_interval = 0.04
    runtime.start()
    client = socket.create_connection(runtime.address, timeout=5)
    if slow_part == "body":
        # Each drip waits at least `drip_interval`, so during the guard alone
        # the dripper sends at most `drip_byte_budget` bytes. It also drips
        # while the worker start is awaited below (about 0.5 s) and the prefix
        # already carries one body byte; declaring twice the budget covers
        # both, so the body stays incomplete for the whole guard and only the
        # request deadline, not the client finishing, can release the worker
        # (#301).
        drip_byte_budget = math.ceil(shutdown_deadline / drip_interval)
        declared_body_bytes = 2 * drip_byte_budget
        assert declared_body_bytes <= runtime._bridge._config.max_body_bytes
        request_prefix = (
            b"POST /app-api/v1/workspaces HTTP/1.1\r\n"
            + f"Host: {runtime.address[0]}:{runtime.address[1]}\r\n".encode("ascii")
            + f"Origin: {runtime.origin}\r\n".encode("ascii")
            + b"Sec-Fetch-Site: same-origin\r\n"
            + b"Content-Type: application/json\r\n"
            + f"Content-Length: {declared_body_bytes}\r\n\r\n{{".encode("ascii")
        )
    else:
        request_prefix = b"GET / HTTP/1.1\r\n" + f"Host: {runtime.address[0]}:{runtime.address[1]}\r\n".encode("ascii") + b"X-Slow-Header:"
    client.sendall(request_prefix)
    stop_drip = Event()

    def drip_body():
        while not stop_drip.wait(drip_interval):
            try:
                client.sendall(b" ")
            except OSError:
                return

    dripper = Thread(target=drip_body)
    dripper.start()
    for _ in range(50):
        if live_request_workers(runtime._bridge._server):
            break
        Event().wait(0.01)
    else:
        pytest.fail("product request worker did not start")

    closing = Thread(target=runtime.close, daemon=True)
    closing.start()
    try:
        assert _wait_for_product_shutdown(runtime, closing, deadline_seconds=shutdown_deadline)
    finally:
        stop_drip.set()
        client.close()
        dripper.join(timeout=5)
        closing.join(timeout=5)


def test_thread_start_failure_closes_product_bridge_listener(tmp_path):
    root = frontend_build(tmp_path)
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import socket\n"
            "from scripts.backend_contract.product_bridge import server as module\n"
            "from scripts.backend_contract.product_bridge.server import "
            "ProductBridgeServer, ProductBridgeServerStartError\n"
            f"server = ProductBridgeServer(frontend_root={str(root)!r}, "
            f"upstream_address=('127.0.0.1', 9), token={TOKEN!r}, "
            "recovery_mutation_supported=True)\n"
            "address = server.address\n"
            "def fail_start(_self):\n"
            "    raise RuntimeError('private thread failure')\n"
            "module.Thread.start = fail_start\n"
            "try:\n"
            "    server.start()\n"
            "except ProductBridgeServerStartError as exc:\n"
            "    assert 'private' not in str(exc)\n"
            "else:\n"
            "    raise AssertionError('startup should fail')\n"
            "server.close()\n"
            "probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "probe.bind(address)\n"
            "probe.close()\n",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=2,
    )
    assert probe.returncode == 0, probe.stderr


def test_serve_loop_failure_before_ready_fails_closed(tmp_path):
    bridge = ProductBridgeServer(
        frontend_root=frontend_build(tmp_path),
        upstream_address=("127.0.0.1", 9),
        token=TOKEN,
        recovery_mutation_supported=True,
    )

    def stop_before_ready():
        bridge._serve_stopped.set()

    bridge._serve = stop_before_ready
    with pytest.raises(ProductBridgeServerStartError):
        bridge.start()
    bridge.close()


def test_partial_product_runtime_startup_closes_owned_local_api(tmp_path):
    runtime = build_product_runtime(tmp_path / "partial.db", frontend_build(tmp_path), token=TOKEN)

    def fail_bridge_start():
        raise ProductBridgeServerStartError("bridge indisponível")

    runtime._bridge.start = fail_bridge_start
    with pytest.raises(ProductBridgeServerStartError):
        runtime.start()
    assert runtime._local_api._closed is True
    assert runtime._bridge._closed is True


def test_unsupported_method_uses_sanitized_bridge_response(tmp_path):
    runtime = build_product_runtime(tmp_path / "unsupported.db", frontend_build(tmp_path), token=TOKEN)
    runtime.start()
    try:
        status, headers, body = request(runtime, "CONNECT", "/")
    finally:
        runtime.close()

    assert status == 405
    assert "Server" not in headers
    assert "Date" not in headers
    assert headers["Content-Security-Policy"].startswith("default-src 'self'")
    assert json.loads(body)["error"]["code"] == "METHOD_NOT_ALLOWED"

def test_oversized_body_is_refused_honestly_instead_of_resetting_the_connection(tmp_path):
    """Recusar sem drenar fecha o socket com bytes pendentes e o RST do Windows
    APAGA a resposta 400 já escrita. O usuário vê "serviço indisponível" — mentira:
    o serviço está no ar e recusou por tamanho."""
    runtime = build_product_runtime(
        tmp_path / "case.db",
        frontend_build(tmp_path),
        private_root=tmp_path / "private",
        token=TOKEN,
    )
    runtime.start()
    try:
        excedente = b'{"name":"' + b"x" * 40_000_000 + b'"}'
        status, _headers, _body = request(
            runtime,
            "POST",
            "/app-api/v1/workspaces",
            raw_body=excedente,
            headers={**browser_mutation_headers(runtime), "Content-Type": "application/json"},
        )
    finally:
        runtime.close()

    assert status == 400


def test_long_running_local_operations_extend_bridge_upstream_timeout(tmp_path):
    bridge = ProductBridge(
        frontend_root=frontend_build(tmp_path),
        public_origin="http://127.0.0.1:8765",
        upstream_address=("127.0.0.1", 8766),
        token=TOKEN,
        max_body_bytes=1_048_576,
        max_document_body_bytes=134_217_728,
        request_timeout_seconds=30.0,
        recovery_mutation_supported=True,
    )
    ws = "11111111-1111-4111-8111-111111111111"
    session = "22222222-2222-4222-8222-222222222222"
    assert bridge._upstream_timeout_for("POST", f"/v1/workspaces/{ws}/backup") == 180.0
    assert bridge._upstream_timeout_for("POST", f"/v1/workspaces/{ws}/delivery-snapshot/render") == 180.0
    assert bridge._upstream_timeout_for("POST", "/v1/recovery/verify") == 180.0
    assert bridge._upstream_timeout_for("POST", "/v1/recovery/staging") == 180.0
    assert bridge._upstream_timeout_for("POST", f"/v1/recovery/sessions/{session}/promote") == 180.0
    assert bridge._upstream_timeout_for("GET", f"/v1/workspaces/{ws}/materials") == 30.0
    assert bridge._upstream_timeout_for("POST", "/v1/workspaces") == 30.0
