"""Application operations for workspace-owned Case Analysis snapshots."""

from dataclasses import dataclass, replace
import json
from pathlib import Path

from jsonschema import Draft202012Validator, ValidationError
from referencing import Registry, Resource

from ..case_analysis import (
    CASE_ANALYSIS_ARTIFACT_ID,
    CASE_ANALYSIS_ARTIFACT_KIND,
    CaseAnalysisSnapshot,
    HumanReviewDecision,
    AnalysisStatus,
    CaseAnalysisCoverage,
    CaseClaim,
    CaseDocument,
    CounterArgument,
    CoverageStatus,
    DocumentConflict,
    EvidenceGap,
    JudicialDecision,
    PericialObject,
    PericialQuestion,
    ProceduralEvent,
    SourceProvenance,
    TechnicalDocumentReference,
    case_analysis_from_mapping,
    case_analysis_to_mapping,
)
from ..judicial_domain import (
    EntityKind, JudicialEntity, NormalizedProceduralRole, ParticipantStatus,
    ProcessParticipant, ProcessPole, ProceduralContext, ProceduralRole,
    RepresentationLink, SourceProvenance as JudicialSourceProvenance,
)
from .models import thaw_payload
from .ports import ArtifactRevisionNotFound, RepositoryConflict, RepositoryIntegrityError


_SCHEMA_PATH = Path(__file__).resolve().parents[3] / "schemas" / "case-analysis-snapshot-v1.schema.json"
_SCHEMA = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
_JDM_SCHEMA = json.loads((_SCHEMA_PATH.parent / "judicial-domain-model-v1.schema.json").read_text(encoding="utf-8"))
_REGISTRY = Registry().with_resource(_JDM_SCHEMA["$id"], Resource.from_contents(_JDM_SCHEMA))
_VALIDATOR = Draft202012Validator(_SCHEMA, registry=_REGISTRY)


def _effective_availability(sources) -> dict[str, bool]:
    """Disponibilidade vigente por identidade logica, lida do inventario atual."""
    current: dict[str, bool] = {}
    for source in sources:
        inventory = getattr(source, "pje_inventory", None)
        if inventory is None:
            continue
        for row in inventory["documents"]:
            current[_logical_document_id(source.content_id, row["document_id"])] = row["available"]
    return current


def _logical_document_id(storage_content_id, local_document_id):
    """Identidade autoritativa de um documento logico do PJe.

    `DOC-PJE-NNN` e um ordinal LOCAL ao indice de um export: dois exports
    distintos usam os mesmos rotulos. Qualificar pela posicao da fonte na
    colecao seria pior ainda -- essa posicao muda quando uma fonte e
    acrescentada ou quando a listagem e reordenada, e decisoes profissionais e
    proveniencia ficam penduradas nessa identidade.

    A identidade e, portanto, `(fonte fisica, identificador local)`. Ela nao
    depende de ordem, de quantas fontes existem, nem de quando foram lidas.
    """
    if local_document_id is None:
        return None
    # O dominio judicial exige identificador canonico
    # (`^[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+$`), entao a fonte entra como o hex do
    # UUID em maiusculas -- sem separadores estranhos e sem minusculas.
    from uuid import UUID

    return f"{local_document_id}-{UUID(str(storage_content_id)).hex.upper()}"


def validated_case_analysis_from_mapping(value: object) -> CaseAnalysisSnapshot:
    try:
        _VALIDATOR.validate(value)
        return case_analysis_from_mapping(value)
    except (ValidationError, TypeError, ValueError) as exc:
        raise ValueError("invalid Case Analysis payload") from exc


@dataclass(frozen=True, slots=True)
class SaveCaseAnalysis:
    revisions: object
    get_latest_revision: object
    clock: object
    ids: object
    list_documents: object | None
    authority_guard: object

    def execute(self, workspace_id, snapshot: CaseAnalysisSnapshot, expected_revision: int | None, *, allow_review_transition: bool = False, allow_item_append: bool = False, allow_inventory_confirmation: bool = False):
        if type(snapshot) is not CaseAnalysisSnapshot or str(workspace_id) != snapshot.workspace_id:
            raise ValueError("Case Analysis workspace identity mismatch")
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 1):
            raise ValueError("expected revision is invalid")
        if expected_revision is None and (snapshot.human_reviews or snapshot.material_items or snapshot.document_inventory):
            raise ValueError("initial Case Analysis must be the canonical authority-free bootstrap")
        if not callable(self.authority_guard):
            raise RepositoryIntegrityError("Case Analysis authority guard is unavailable")
        with self.authority_guard():
            return self._execute_guarded(workspace_id, snapshot, expected_revision, allow_review_transition, allow_item_append, allow_inventory_confirmation)

    def _execute_guarded(self, workspace_id, snapshot: CaseAnalysisSnapshot, expected_revision: int | None, allow_review_transition: bool, allow_item_append: bool, allow_inventory_confirmation: bool):
        if self.list_documents is None:
            raise RepositoryIntegrityError("Case Analysis source inventory is unavailable")
        authoritative = {
            str(document.content_id): document.checksum_sha256
            for document in self.list_documents.execute(workspace_id)
        }
        storage_ids = [document.storage_content_id for document in snapshot.documents]
        if snapshot.source_inventory_stale or set(storage_ids) != set(authoritative) or any(
            authoritative.get(document.storage_content_id) != document.source_sha256
            for document in snapshot.documents
        ):
            raise RepositoryIntegrityError("Case Analysis source inventory mismatch")
        if expected_revision is not None:
            record = self.get_latest_revision.execute(workspace_id, CASE_ANALYSIS_ARTIFACT_KIND, CASE_ANALYSIS_ARTIFACT_ID)
            if record.revision != expected_revision:
                raise RepositoryConflict("expected Case Analysis revision is not latest")
            predecessor = validated_case_analysis_from_mapping(thaw_payload(record.payload))
            immutable_identity = (
                "snapshot_id", "workspace_id", "source_revision", "participant_refs",
                "judicial_context_workspace_id", "judicial_context",
            )
            if any(getattr(predecessor, name) != getattr(snapshot, name) for name in immutable_identity):
                raise ValueError("Case Analysis canonical identity and JDM provenance are immutable")
            if predecessor.documents != snapshot.documents:
                raise ValueError("Case Analysis source extraction is immutable")
            if snapshot.document_inventory != predecessor.document_inventory and not allow_inventory_confirmation:
                raise ValueError("document inventory requires the dedicated confirmation command")
            if allow_item_append:
                prior = {item.item_id: item for item in predecessor.material_items}
                current = {item.item_id: item for item in snapshot.material_items}
                if not prior.keys() <= current.keys() or any(current[item_id] != item for item_id, item in prior.items()):
                    raise ValueError("Case Analysis material history is append-only")
            elif predecessor.material_items != snapshot.material_items:
                raise ValueError("Case Analysis material mutation requires a dedicated command")
            if not allow_review_transition and predecessor.human_reviews != snapshot.human_reviews:
                raise ValueError("Case Analysis reviews require the dedicated review command")
            if snapshot.human_reviews[:len(predecessor.human_reviews)] != predecessor.human_reviews:
                raise ValueError("Case Analysis human review history is append-only")
        created_at = self.clock.now()
        if created_at.tzinfo is None or created_at.utcoffset() is None:
            raise ValueError("Case Analysis clock requires timezone")
        # A leitura valida o schema publicado; a escrita tem de validar o MESMO
        # schema. Sem isso, um texto acima do limite era gravado com sucesso e
        # toda leitura seguinte falhava -- revisao append-only, analise perdida.
        payload = case_analysis_to_mapping(snapshot)
        try:
            _VALIDATOR.validate(payload)
        except ValidationError as exc:
            raise ValueError("Case Analysis payload violates its published schema") from exc
        return self.revisions.append_if_latest(
            workspace_id=workspace_id,
            artifact_kind=CASE_ANALYSIS_ARTIFACT_KIND,
            artifact_id=CASE_ANALYSIS_ARTIFACT_ID,
            revision_id=str(self.ids.new_uuid()),
            created_at=created_at.isoformat(),
            payload=payload,
            expected_revision=expected_revision,
        )


@dataclass(frozen=True, slots=True)
class ReviewCaseAnalysisItem:
    get_analysis: object
    save_analysis: object
    clock: object
    ids: object

    def execute(self, workspace_id, *, target_item_id: str, action: str, corrected_value: str | None, reviewer: str, reason: str, expected_revision: int):
        if action not in {"CONFIRM", "CORRECT", "REJECT"}:
            raise ValueError("Case Analysis review action is invalid")
        record, snapshot, availability = self.get_analysis.execute_for_command(workspace_id)
        if record.revision != expected_revision or snapshot.stale_document_ids or snapshot.source_inventory_stale:
            raise RepositoryConflict("Case Analysis review source or revision is stale")
        item = next((candidate for candidate in snapshot.material_items if candidate.item_id == target_item_id), None)
        if item is None:
            raise ValueError("Case Analysis review target is invalid")
        if action == "CORRECT":
            if type(corrected_value) is not str or not corrected_value.strip() or corrected_value == item.text:
                raise ValueError("Case Analysis correction requires a distinct value")
            effective = corrected_value.strip()
        elif corrected_value is not None:
            raise ValueError("only Case Analysis correction may carry a corrected value")
        else:
            effective = item.text
        if type(reviewer) is not str or not reviewer.strip() or type(reason) is not str or not reason.strip():
            raise ValueError("Case Analysis reviewer and reason are required")
        now = self.clock.now()
        history = [review for review in snapshot.human_reviews if review.target_item_id == target_item_id]
        decision = HumanReviewDecision(
            review_id=f"CASE-REVIEW-{self.ids.new_uuid().hex.upper()}", target_item_id=target_item_id,
            original_extraction=item.text, decision=action, corrected_value=effective, reviewer=reviewer.strip(),
            revision=len(history) + 1, timestamp=now.isoformat(), reason=reason.strip(),
        )
        reviewed = replace(snapshot, human_reviews=(*snapshot.human_reviews, decision))
        saved = self.save_analysis.execute(workspace_id, reviewed, expected_revision, allow_review_transition=True)
        # Grava-se o persistido, mas devolve-se o read-model: devolver a base de escrita
        # faria a interface mostrar a peca excluida de volta como disponivel e a
        # cobertura como completa, ate a proxima leitura.
        return saved, reviewed.project_effective_availability(availability)


@dataclass(frozen=True, slots=True)
class StartCaseAnalysis:
    list_documents: object
    save_analysis: object
    ids: object

    def execute(self, workspace_id):
        stored = tuple(self.list_documents.execute(workspace_id))
        if not stored:
            raise ValueError("Case Analysis requires at least one stored document")
        source_revision = 1
        # Cada export PJe abre em varios documentos logicos sobre a SUA autoridade
        # fisica, e um workspace pode ter mais de um (autos em dois volumes sao
        # rotina). Os demais materiais continuam sendo fontes por direito proprio.
        # Descartar qualquer um dos dois grupos seria perda silenciosa.
        pje_sources = [item for item in stored if getattr(item, "pje_inventory", None) is not None]
        composed: list[CaseDocument] = []
        for source in pje_sources:
            for row in source.pje_inventory["documents"]:
                composed.append(CaseDocument(
                    document_id=_logical_document_id(source.content_id, row["document_id"]),
                    storage_content_id=str(source.content_id),
                    source_sha256=source.checksum_sha256, sequence=len(composed) + 1,
                    document_role="CASE_SOURCE", raw_type=row["raw_type"],
                    normalized_type=row["normalized_type"], timestamp=None,
                    participant_refs=(), page_count_or_span=(
                        f"p. {row['page_start']}" + (f"-{row['page_end']}" if row["page_end"] != row["page_start"] else "")
                        + f" | PJe {row['id_pje']}"
                    ), content_available=row["available"], analysis_revision=1 if row["available"] else 0,
                ))
        pje_content_ids = {item.content_id for item in pje_sources}
        for item in stored:
            if item.content_id in pje_content_ids:
                continue
            # Uma fonte cujo export PJe foi reconhecido mas nao pode ser
            # decomposto NAO foi entendida. Conta-la como analisada produziria
            # COMPLETE sobre um conjunto que sabidamente tem resto nao
            # processado -- terminar o processamento nao prova completude.
            # Nem export PJe bloqueado nem importacao interrompida podem declarar-se
            # analisados: antes, um import respondido como 500 deixava a fonte gravada
            # e a cobertura fechava COMPLETE sobre ela.
            # Nem ler um PDF ilegivel como "nao e PJe" pode fechar cobertura: a
            # conversao para PdfIlegivel tira o 500, mas o documento segue sem leitura.
            understood = not (
                getattr(item, "pje_blocked", False)
                or getattr(item, "import_incomplete", False)
                or getattr(item, "content_unread", False)
            )
            composed.append(CaseDocument(
                document_id=f"DOC-{len(composed) + 1:03d}", storage_content_id=str(item.content_id),
                source_sha256=item.checksum_sha256, sequence=len(composed) + 1,
                document_role="CASE_SOURCE",
                raw_type=getattr(item, "original_filename", "Documento"),
                normalized_type="UNCLASSIFIED", timestamp=None, participant_refs=(),
                page_count_or_span="Documento completo", content_available=True,
                analysis_revision=1 if understood else 0,
            ))
        documents = tuple(composed)
        if not documents:
            raise ValueError("PJe inventory requires logical documents")
        first = documents[0]
        context_id = f"CONTEXT-{self.ids.new_uuid().hex.upper()}"
        entities, participants, representation_links = [], [], []
        # Um documento que o perito marcou indisponivel permanece inventariado,
        # mas nao pode alimentar o contexto efetivo: deixar suas linhas de parte
        # entrarem aqui reintroduziria, sob a identidade de outro documento,
        # exatamente o conteudo que a exclusao mandou deixar de fora.
        by_document = {item.document_id: item for item in documents}

        curated_participants = None
        revisions = getattr(self.save_analysis, "revisions", None)
        if revisions is not None:
            try:
                from ..process_participants import (
                    PROCESS_PARTICIPANTS_ID,
                    PROCESS_PARTICIPANTS_KIND,
                    ParticipantPole,
                    ParticipantReviewState,
                    participants_register_from_mapping,
                )
                register_record = revisions.latest(
                    workspace_id,
                    PROCESS_PARTICIPANTS_KIND,
                    PROCESS_PARTICIPANTS_ID,
                )
                if register_record is not None:
                    register = participants_register_from_mapping(register_record.payload)
                    confirmed = tuple(
                        item for item in register.participants
                        if item.review_state is ParticipantReviewState.CONFIRMED
                    )
                    if confirmed:
                        curated_participants = confirmed
            except (ArtifactRevisionNotFound, ValueError, KeyError, TypeError):
                curated_participants = None

        if curated_participants is not None:
            for index, item in enumerate(curated_participants, 1):
                origin_doc = first
                page_num = 1
                occurrence_text = item.name
                if item.sources:
                    src = item.sources[0]
                    if src.logical_document_id:
                        origin_doc = by_document.get(
                            _logical_document_id(src.content_id, src.logical_document_id),
                            first,
                        )
                    page_num = src.page
                    occurrence_text = src.excerpt or item.name
                source = JudicialSourceProvenance(
                    "PJE" if pje_sources else "LOCAL_CASE_DOCUMENT",
                    origin_doc.document_id,
                    origin_doc.source_sha256,
                    page_num,
                    occurrence_text,
                    f"OCCURRENCE-CURATED-PARTY-{index:03d}",
                )
                entity_id, participant_id = f"ENTITY-CURATED-PARTY-{index:03d}", f"PARTICIPANT-CURATED-{index:03d}"
                entities.append(JudicialEntity(entity_id, item.name, item.entity_kind, (source,)))
                pole = (
                    ProcessPole.ACTIVE if item.pole is ParticipantPole.ACTIVE
                    else ProcessPole.PASSIVE if item.pole is ParticipantPole.PASSIVE
                    else ProcessPole.THIRD_PARTY
                )
                participants.append(
                    ProcessParticipant(
                        participant_id,
                        entity_id,
                        context_id,
                        pole,
                        ProceduralRole(item.role_label, item.normalized_role),
                        True,
                        ParticipantStatus.ACTIVE,
                        (source,),
                    )
                )
                for rep_index, rep in enumerate(item.representatives, 1):
                    representative_id = f"ENTITY-CURATED-REP-{index:03d}-{rep_index:02d}"
                    entities.append(JudicialEntity(representative_id, rep.name, EntityKind.NATURAL_PERSON, (source,)))
                    representation_links.append(
                        RepresentationLink(
                            f"REPRESENTATION-CURATED-{index:03d}-{rep_index:02d}",
                            representative_id,
                            (participant_id,),
                            rep.role_label,
                            (source,),
                        )
                    )
        else:
            party_rows = []
            excluded = set()
            for source in pje_sources:
                for row in source.pje_inventory["documents"]:
                    if not row["available"]:
                        excluded.add(_logical_document_id(source.content_id, row["document_id"]))
                for row in source.pje_inventory.get("party_rows", ()):
                    party_rows.append({
                        **row,
                        "document_id": _logical_document_id(source.content_id, row.get("document_id")),
                    })

            for index, row in enumerate(party_rows, 1):
                if row.get("document_id") in excluded:
                    continue
                # A proveniencia nomeia o documento logico que realmente contem a
                # pagina; atribuir tudo ao primeiro documento tornava o triplo
                # (documento, sha, pagina) internamente inconsistente.
                origin = by_document.get(row.get("document_id"), first)
                source = JudicialSourceProvenance(
                    "PJE", origin.document_id, origin.source_sha256, row["page"], row["occurrence"],
                    f"OCCURRENCE-PJE-PARTY-{index:03d}",
                )
                entity_id, participant_id = f"ENTITY-PJE-PARTY-{index:03d}", f"PARTICIPANT-PJE-{index:03d}"
                entities.append(JudicialEntity(entity_id, row["name"], EntityKind.UNKNOWN, (source,)))
                pole = ProcessPole.ACTIVE if row["pole"] == "ACTIVE" else ProcessPole.PASSIVE
                role = NormalizedProceduralRole.CLAIMANT if pole is ProcessPole.ACTIVE else NormalizedProceduralRole.DEFENDANT
                participants.append(ProcessParticipant(participant_id, entity_id, context_id, pole, ProceduralRole(row["role"], role), True, ParticipantStatus.ACTIVE, (source,)))
                if row.get("representative_name"):
                    representative_id = f"ENTITY-PJE-REPRESENTATIVE-{index:03d}"
                    entities.append(JudicialEntity(representative_id, row["representative_name"], EntityKind.UNKNOWN, (source,)))
                    representation_links.append(RepresentationLink(f"REPRESENTATION-PJE-{index:03d}", representative_id, (participant_id,), row["representative_role"], (source,)))
        context = ProceduralContext(
            context_id=context_id,
            instance_label=(pje_sources[0].pje_inventory.get("instance_label") or "NÃO CLASSIFICADA") if pje_sources else "NÃO CLASSIFICADA",
            snapshot_id=f"JDM-SNAPSHOT-{self.ids.new_uuid().hex.upper()}", entities=tuple(entities), participants=tuple(participants),
            representation_links=tuple(representation_links), access_relations=(), provenance=(JudicialSourceProvenance(
                source_system="PJE" if pje_sources else "LOCAL_CASE_DOCUMENT", source_document_id=first.document_id,
                source_sha256=first.source_sha256, page=1, occurrence="Índice documental",
                occurrence_id=f"OCCURRENCE-{self.ids.new_uuid().hex.upper()}",
            ),),
        )
        unavailable = sum(not item.content_available for item in documents)
        analyzed = sum(item.content_available and item.analysis_revision > 0 for item in documents)
        failed = sum(item.content_available and item.analysis_revision == 0 for item in documents)
        # Mesma formula canonica de CaseAnalysisCoverage: COMPLETE exige que TODO
        # documento indexado tenha sido analisado. Um resto conhecido e nao
        # processado aparece como `failed` e impede o fecho.
        coverage_status = (
            CoverageStatus.UNAVAILABLE if analyzed == 0
            else CoverageStatus.COMPLETE if analyzed == len(documents)
            else CoverageStatus.PARTIAL
        )
        snapshot = CaseAnalysisSnapshot(
            snapshot_id=f"CASE-ANALYSIS-{self.ids.new_uuid().hex.upper()}", workspace_id=str(workspace_id),
            source_revision=source_revision, participant_refs=tuple(item.participant_id for item in participants), judicial_context_workspace_id=str(workspace_id),
            judicial_context=context, documents=documents, claims=(), counterarguments=(), decisions=(),
            pericial_objects=(), questions=(), events=(), technical_document_references=(), gaps=(), conflicts=(),
            coverage=CaseAnalysisCoverage(coverage_status, len(documents), analyzed, unavailable, failed, source_revision),
            human_reviews=(),
        )
        saved = self.save_analysis.execute(workspace_id, snapshot, None)
        return saved, snapshot


@dataclass(frozen=True, slots=True)
class AddCaseAnalysisItem:
    get_analysis: object
    save_analysis: object
    ids: object

    def execute(self, workspace_id, *, item_kind: str, text: str, source_document_id: str, page_or_span: str, technical_subjects: tuple[str, ...], values: dict, expected_revision: int):
        record, snapshot, availability = self.get_analysis.execute_for_command(workspace_id)
        if record.revision != expected_revision or snapshot.stale_document_ids or snapshot.source_inventory_stale:
            raise RepositoryConflict("Case Analysis item source or revision is stale")
        document = next((item for item in snapshot.documents if item.document_id == source_document_id), None)
        # Um documento que o perito excluiu continua inventariado, mas nao pode
        # ser origem de item novo: seria reintroduzir pela analise o que a
        # decisao profissional tirou dela.
        if document is not None and not availability.get(document.document_id, document.content_available):
            raise ValueError("Case Analysis item source was excluded by the professional")
        if document is None or type(text) is not str or not text.strip() or type(page_or_span) is not str or not page_or_span.strip():
            raise ValueError("Case Analysis item source input is invalid")
        if type(technical_subjects) is not tuple or any(type(item) is not str or not item.strip() for item in technical_subjects) or type(values) is not dict:
            raise ValueError("Case Analysis item structured input is invalid")
        token = self.ids.new_uuid().hex.upper()
        provenance = (SourceProvenance(str(workspace_id), document.document_id, document.source_sha256, page_or_span.strip(), snapshot.source_revision, f"OCCURRENCE-{token}"),)
        item_id_prefix = item_kind.replace("_", "-")
        base = dict(item_id=f"{item_id_prefix}-{token}", text=text.strip(), participant_refs=(), technical_subjects=technical_subjects, provenance=provenance)
        constructors = {
            "CLAIM": lambda: CaseClaim(**base),
            "COUNTERARGUMENT": lambda: CounterArgument(**base, target_claim_ids=tuple(values.get("target_claim_ids", ()))),
            "JUDICIAL_DECISION": lambda: JudicialDecision(**base, addressed_claim_ids=tuple(values.get("addressed_claim_ids", ())), addressed_counterargument_ids=tuple(values.get("addressed_counterargument_ids", ()))),
            "PERICIAL_OBJECT": lambda: PericialObject(**base),
            "PERICIAL_QUESTION": lambda: PericialQuestion(**base),
            "PROCEDURAL_EVENT": lambda: ProceduralEvent(**base, event_raw=values.get("event_raw", text), event_normalized=values.get("event_normalized", "UNCLASSIFIED"), timestamp=values.get("timestamp")),
            "TECHNICAL_DOCUMENT_REFERENCE": lambda: TechnicalDocumentReference(**base, external_reference=values.get("external_reference", False)),
            "EVIDENCE_GAP": lambda: EvidenceGap(**base),
            "PROPOSED_CONFLICT": lambda: DocumentConflict(**base, statement_a_id=values.get("statement_a_id", ""), statement_b_id=values.get("statement_b_id", ""), conflict_dimension=values.get("conflict_dimension", ""), analysis_status=AnalysisStatus.PROPOSED_CONFLICT, human_review_status="PENDING"),
        }
        if item_kind not in constructors:
            raise ValueError("Case Analysis item kind is invalid")
        item = constructors[item_kind]()
        field_by_kind = {
            "CLAIM": "claims", "COUNTERARGUMENT": "counterarguments", "JUDICIAL_DECISION": "decisions",
            "PERICIAL_OBJECT": "pericial_objects", "PERICIAL_QUESTION": "questions", "PROCEDURAL_EVENT": "events",
            "TECHNICAL_DOCUMENT_REFERENCE": "technical_document_references", "EVIDENCE_GAP": "gaps",
            "PROPOSED_CONFLICT": "conflicts",
        }
        field = field_by_kind[item_kind]
        amended = replace(snapshot, **{field: (*getattr(snapshot, field), item)})
        saved = self.save_analysis.execute(workspace_id, amended, expected_revision, allow_item_append=True)
        return saved, amended.project_effective_availability(availability)


@dataclass(frozen=True, slots=True)
class GetCaseAnalysis:
    get_latest_revision: object
    list_documents: object | None

    def execute(self, workspace_id):
        record, projected, _availability = self._resolve(workspace_id, project_availability=True)
        return record, projected

    def execute_for_command(self, workspace_id):
        """Base de MUTACAO: o snapshot persistido, mais a disponibilidade vigente.

        A projecao de disponibilidade e um read-model. Se ela alcancar o caminho
        de escrita, o comando amenda um snapshot que diverge do predecessor
        persistido, e `SaveCaseAnalysis` recusa com "source extraction is
        immutable" -- transformando toda exclusao profissional em paralisia da
        analise. Quem escreve parte do persistido; a disponibilidade vem ao lado,
        para recusar que um item novo cite documento que o perito excluiu.
        """
        return self._resolve(workspace_id, project_availability=False)

    def _resolve(self, workspace_id, *, project_availability: bool):
        record = self.get_latest_revision.execute(
            workspace_id,
            CASE_ANALYSIS_ARTIFACT_KIND,
            CASE_ANALYSIS_ARTIFACT_ID,
        )
        snapshot = validated_case_analysis_from_mapping(thaw_payload(record.payload))
        if snapshot.workspace_id != str(workspace_id):
            raise ValueError("persisted Case Analysis workspace mismatch")
        if self.list_documents is None:
            raise RepositoryIntegrityError("Case Analysis source inventory is unavailable")
        sources = tuple(self.list_documents.execute(workspace_id))
        authoritative = {
            str(document.content_id): document.checksum_sha256
            for document in sources
        }
        current_hashes = {
            document.document_id: authoritative.get(document.storage_content_id)
            for document in snapshot.documents
        }
        reconciled = snapshot.reconcile_sources(current_hashes)
        # A decisao profissional de disponibilidade vive no inventario PJe, que e
        # mutavel; a extracao de fontes do snapshot e imutavel. Sem projetar uma
        # sobre a outra na leitura, uma exclusao decidida depois do bootstrap
        # seria aceita, persistida e completamente inerte.
        availability = _effective_availability(sources)
        if project_availability:
            reconciled = reconciled.project_effective_availability(availability)
        unindexed = set(authoritative) - {document.storage_content_id for document in snapshot.documents}
        return record, replace(
            reconciled,
            source_inventory_stale=bool(unindexed),
            unindexed_source_count=len(unindexed),
        ), availability
