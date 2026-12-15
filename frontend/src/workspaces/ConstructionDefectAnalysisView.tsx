import { type FormEvent, useEffect, useMemo, useState } from "react";
import { navigate } from "../app/router";
import { workspacePath } from "../routes/routeCatalog";
import { formatDateTime, stateLabel } from "../ui/labels";
import { useExpertIdentity } from "../data/expertIdentity";
import { TechnicalDetails } from "../ui/TechnicalDetails";

import { CaseAnalysisApiError, derivedFromUnavailable, getCaseAnalysis, isEffectiveItem, unavailableDocumentIds, type AnalysisItem, type CaseAnalysisEnvelope } from "../data/caseAnalysis";
import {
  ConstructionDefectAnalysisApiError,
  effectivePathologyReview,
  getConstructionDefectAnalysis,
  reviewPathology,
  startConstructionDefectAnalysis, startSuccessorConstructionDefectAnalysis,
  type ConstructionDefectAnalysisEnvelope,
  type ObservationContext,
  type ObservationOutcome,
  type PathologyReview,
} from "../data/constructionDefectAnalysis";
import { getInspectionSession, InspectionSessionApiError, type InspectionEnvelope } from "../data/inspectionSession";

type ReadyState = {
  kind: "ready";
  analysis: ConstructionDefectAnalysisEnvelope | null;
  inspection: InspectionEnvelope;
  caseAnalysis: CaseAnalysisEnvelope;
};
type PrerequisitesState = {
  kind: "prerequisites";
  missingCaseAnalysis: boolean;
  missingInspection: boolean;
};
type State = { kind: "loading" } | { kind: "error" } | PrerequisitesState | ReadyState;

function toggle(items: string[], value: string, checked: boolean) {
  return checked ? [...items, value] : items.filter((item) => item !== value);
}

function sameStrings(left: string[], right: string[]) {
  return left.length === right.length && left.every((item, index) => item === right[index]);
}

function hasObservationContext(
  envelope: ConstructionDefectAnalysisEnvelope,
  expected: ObservationContext,
) {
  return envelope.snapshot.observation_contexts.some((item) =>
    item.observation_id === expected.observation_id &&
    item.manifestation === expected.manifestation &&
    item.system === expected.system &&
    item.element === expected.element &&
    item.outcome === expected.outcome &&
    sameStrings(item.methods, expected.methods) &&
    sameStrings(item.measurement_ids, expected.measurement_ids) &&
    sameStrings(item.photo_ids, expected.photo_ids) &&
    sameStrings(item.claim_ids, expected.claim_ids) &&
    sameStrings(item.question_ids, expected.question_ids));
}

function samePathologyReview(left: PathologyReview, right: PathologyReview) {
  return left.review_id === right.review_id &&
    left.pat_id === right.pat_id &&
    left.action === right.action &&
    left.professional_id === right.professional_id &&
    left.reason === right.reason &&
    left.reviewed_at === right.reviewed_at &&
    left.supersedes_review_id === right.supersedes_review_id;
}

function hasExpectedReviewAppend(
  envelope: ConstructionDefectAnalysisEnvelope,
  previousReviews: PathologyReview[],
  expected: Pick<PathologyReview, "pat_id" | "action" | "professional_id" | "reason">,
) {
  const reviews = envelope.snapshot.reviews;
  if (reviews.length <= previousReviews.length) return false;
  if (!previousReviews.every((item, index) => samePathologyReview(item, reviews[index]))) return false;

  const expectedSupersedes = [...previousReviews]
    .reverse()
    .find((item) => item.pat_id === expected.pat_id)?.review_id ?? null;
  const appended = reviews[previousReviews.length];
  return appended.pat_id === expected.pat_id &&
    appended.action === expected.action &&
    appended.professional_id === expected.professional_id &&
    appended.reason === expected.reason &&
    appended.supersedes_review_id === expectedSupersedes;
}

export function ConstructionDefectAnalysisView({ workspaceId }: { workspaceId: string }) {
  const expert = useExpertIdentity();
  const [state, setState] = useState<State>({ kind: "loading" });
  const [busy, setBusy] = useState(false);
  const [reloadVersion, setReloadVersion] = useState(0);
  const [operationError, setOperationError] = useState(false);
  const [observationId, setObservationId] = useState("");
  const [manifestation, setManifestation] = useState("");
  const [methodId, setMethodId] = useState("");
  const [outcome, setOutcome] = useState<ObservationOutcome>("INCONCLUSIVE");
  const [system, setSystem] = useState("");
  const [element, setElement] = useState("");
  const [measurementIds, setMeasurementIds] = useState<string[]>([]);
  const [photoIds, setPhotoIds] = useState<string[]>([]);
  const [claimId, setClaimId] = useState("");
  const [questionId, setQuestionId] = useState("");
  const [reviewPatId, setReviewPatId] = useState("");
  const [reviewAction, setReviewAction] = useState<"APPROVE" | "REJECT">("REJECT");
  const [reviewReason, setReviewReason] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    Promise.all([
      getConstructionDefectAnalysis(workspaceId, controller.signal).catch((error) => {
        if (error instanceof ConstructionDefectAnalysisApiError && error.kind === "not-found") return null;
        throw error;
      }),
      getInspectionSession(workspaceId, controller.signal).catch((error) => {
        if (error instanceof InspectionSessionApiError && error.kind === "not-found") return null;
        throw error;
      }),
      getCaseAnalysis(workspaceId, controller.signal).catch((error) => {
        if (error instanceof CaseAnalysisApiError && error.kind === "not-found") return null;
        throw error;
      }),
    ]).then(
      ([analysis, inspection, caseAnalysis]) => {
        if (controller.signal.aborted) return;
        if (!inspection || !caseAnalysis) {
          setState({
            kind: "prerequisites",
            missingCaseAnalysis: !caseAnalysis,
            missingInspection: !inspection,
          });
          return;
        }
        setState({ kind: "ready", analysis, inspection, caseAnalysis });
        if (analysis?.snapshot.analysis_final.patologias[0]) {
          setReviewPatId(analysis.snapshot.analysis_final.patologias[0].id);
        }
      },
      () => {
        if (!controller.signal.aborted) setState({ kind: "error" });
      },
    );
    return () => controller.abort();
  }, [workspaceId, reloadVersion]);

  const selectedObservation = state.kind === "ready"
    ? state.inspection.snapshot.observations.find((item) => item.observation_id === observationId)
    : undefined;
  const selectedItemId = selectedObservation?.inspection_item_id;
  const availableMeasurements = state.kind === "ready"
    ? state.inspection.snapshot.measurements.filter((item) => item.inspection_item_id === selectedItemId)
    : [];
  const availablePhotos = state.kind === "ready"
    ? state.inspection.snapshot.photos.filter((item) => item.inspection_item_id === selectedItemId)
    : [];
  const methodOptions = useMemo(() => {
    if (state.kind !== "ready") return [];
    return state.inspection.snapshot.methods.filter(
      (item): item is { method_id: string; name?: string } =>
        typeof item === "object" && item !== null && "method_id" in item && typeof item.method_id === "string",
    );
  }, [state]);

  const run = async (
    operation: () => Promise<ConstructionDefectAnalysisEnvelope>,
    confirmsRecoveredCommand: (candidate: ConstructionDefectAnalysisEnvelope) => boolean,
  ) => {
    const previousRevision = state.kind === "ready" ? state.analysis?.revision ?? null : null;
    setBusy(true);
    setOperationError(false);
    try {
      const analysis = await operation();
      setState((current) => current.kind === "ready" ? { ...current, analysis } : current);
      if (analysis.snapshot.analysis_final.patologias[0]) setReviewPatId(analysis.snapshot.analysis_final.patologias[0].id);
    } catch {
      try {
        const recovered = await getConstructionDefectAnalysis(workspaceId);
        if (
          state.kind === "ready" &&
          (previousRevision === null || recovered.revision > previousRevision) &&
          confirmsRecoveredCommand(recovered)
        ) {
          setState({ ...state, analysis: recovered });
          if (recovered.snapshot.analysis_final.patologias[0]) {
            setReviewPatId(recovered.snapshot.analysis_final.patologias[0].id);
          }
          return;
        }
      } catch {
        // The original operation remains failed; the user sees one sanitized error.
      }
      setOperationError(true);
    } finally {
      setBusy(false);
    }
  };

  const start = (event: FormEvent) => {
    event.preventDefault();
    if (!selectedObservation || !methodId || !manifestation.trim()) {
      setOperationError(true);
      return;
    }
    const context: ObservationContext = {
      observation_id: selectedObservation.observation_id,
      manifestation: manifestation.trim(),
      system: system.trim() || null,
      element: element.trim() || null,
      outcome,
      methods: [methodId],
      measurement_ids: measurementIds,
      photo_ids: photoIds,
      claim_ids: claimId ? [claimId] : [],
      question_ids: questionId ? [questionId] : [],
    };
    const stale = state.kind === "ready" && state.analysis?.snapshot.upstream_stale ? state.analysis : null;
    void run(
      () => stale ? startSuccessorConstructionDefectAnalysis(workspaceId, stale.revision, [context]) : startConstructionDefectAnalysis(workspaceId, [context]),
      (candidate) => hasObservationContext(candidate, context),
    );
  };

  const review = (event: FormEvent) => {
    event.preventDefault();
    if (state.kind !== "ready" || !state.analysis || !reviewPatId || !reviewReason.trim()) {
      setOperationError(true);
      return;
    }
    const expectedReview = {
      pat_id: reviewPatId,
      action: reviewAction,
      professional_id: state.inspection.snapshot.responsible_professional,
      reason: reviewReason.trim(),
    };
    const previousReviews = state.analysis.snapshot.reviews;
    void run(
      () => reviewPathology(workspaceId, state.analysis!, expectedReview),
      (candidate) => hasExpectedReviewAppend(candidate, previousReviews, expectedReview),
    );
  };

  if (state.kind === "loading") return <section className="status-state status-state--loading" role="status"><span className="state-rule" aria-hidden="true"/><div><h2>Carregando análise técnica</h2><p>Reconciliando vistoria, fontes e histórico profissional.</p></div></section>;
  if (state.kind === "prerequisites") {
    const missingText = state.missingCaseAnalysis && state.missingInspection
      ? "Conclua primeiro a Análise do caso e registre a Vistoria para gerar propostas de análise técnica."
      : state.missingCaseAnalysis
        ? "Conclua primeiro a Análise do caso para vincular alegações e quesitos à análise técnica."
        : "Registre primeiro a Vistoria em campo para vincular observações, medições e fotografias.";
    return <section className="status-state"><span className="state-mark" aria-hidden="true">○</span><div><h2>Análise técnica ainda não disponível</h2><p>{missingText}</p><div className="status-state__actions">{state.missingCaseAnalysis && <a className="text-action" href={workspacePath(workspaceId, "analise")} onClick={navigate}>Ir para Análise</a>}{state.missingInspection && <a className="text-action" href={workspacePath(workspaceId, "vistoria")} onClick={navigate}>Ir para Vistoria</a>}</div></div></section>;
  }
  if (state.kind === "error") return <section className="status-state status-state--error" role="alert"><span className="state-mark" aria-hidden="true">!</span><div><h2>Não foi possível carregar a análise</h2><p>As autoridades locais necessárias não estão disponíveis ou não passaram pela validação canônica.</p><button className="text-action" type="button" onClick={() => { setState({ kind: "loading" }); setReloadVersion((current) => current + 1); }}>Tentar novamente</button></div></section>;

  const snapshot = state.analysis?.snapshot;
  // Espelha o adapter de vícios: só item efetivo (não rejeitado) e não derivado de peça excluída.
  const caseMap = state.caseAnalysis.snapshot;
  const unavailable = unavailableDocumentIds(caseMap);
  const eligible = (item: AnalysisItem) => isEffectiveItem(caseMap, item.item_id) && !derivedFromUnavailable(item, unavailable);
  const eligibleClaims = caseMap.claims.filter(eligible);
  const eligibleQuestions = caseMap.questions.filter(eligible);
  const blocked = busy || snapshot?.upstream_stale || snapshot?.gate === "BLOQUEADO_PARA_REDACAO";
  return <section className="pathology-workbench" aria-labelledby="pathology-title">
    <header className="planning-overview"><div><h2 id="pathology-title">Análise de manifestações construtivas</h2><p>Registros da vistoria → proposta de análise técnica → sua revisão profissional. Alegação, evidência e conclusão permanecem distintas.</p></div><div className="planning-readiness"><strong>{snapshot ? stateLabel(snapshot.gate) : "Ainda não iniciada"}</strong><span>{snapshot ? `revisão ${state.analysis?.revision}` : "selecione os vínculos observados"}</span></div></header>
    {snapshot?.upstream_stale && <section className="analysis-inventory-warning" role="alert"><strong>Autoridade anterior alterada — análise bloqueada</strong><ul>{snapshot.upstream_stale_reasons.map((reason) => <li key={reason}>{reason}</li>)}</ul></section>}

    {(!snapshot || snapshot.upstream_stale) && <section className="technical-authority"><h3>{snapshot ? "Gerar nova proposta de análise técnica sobre a vistoria atual" : "Gerar proposta de análise técnica"}</h3><p>{snapshot ? "A análise anterior e as suas revisões permanecem no histórico. A nova proposta exige nova revisão profissional. " : ""}Escolha somente registros do mesmo item de vistoria. Nenhuma patologia será aprovada automaticamente.</p><form onSubmit={start} noValidate>
      <label>Observação direta<select value={observationId} onChange={(event) => { setObservationId(event.target.value); setManifestation(""); setMeasurementIds([]); setPhotoIds([]); }}><option value="">Selecione</option>{state.inspection.snapshot.observations.map((item, index) => <option key={item.observation_id} value={item.observation_id}>Observação {index + 1} · {item.raw_observation}</option>)}</select></label>
      <label>Manifestação classificada<input value={manifestation} onChange={(event) => setManifestation(event.target.value)} required/></label><small>Classificação profissional explícita; não é preenchida a partir do texto da observação.</small>
      <label>Resultado observado<select value={outcome} onChange={(event) => setOutcome(event.target.value as ObservationOutcome)}><option value="INCONCLUSIVE">Inconclusivo</option><option value="OBSERVED">Observado</option><option value="NOT_OBSERVED">Não observado</option><option value="CONFORMING">Conforme</option></select></label>
      <label>Método registrado<select value={methodId} onChange={(event) => setMethodId(event.target.value)}><option value="">Selecione</option>{methodOptions.map((item, index) => <option key={item.method_id} value={item.method_id}>Método {index + 1} · {item.name || "Descrição não informada"}</option>)}</select></label>
      <label>Sistema construtivo, se identificado<input value={system} onChange={(event) => setSystem(event.target.value)}/></label><label>Elemento, se identificado<input value={element} onChange={(event) => setElement(event.target.value)}/></label>
      <fieldset><legend>Medições do mesmo item</legend>{availableMeasurements.length ? availableMeasurements.map((item, index) => <label key={item.measurement_id}><input type="checkbox" checked={measurementIds.includes(item.measurement_id)} onChange={(event) => setMeasurementIds(toggle(measurementIds, item.measurement_id, event.target.checked))}/>Medição {index + 1} · {item.quantity}: {item.raw_value} {item.raw_unit}</label>) : <p>Nenhuma medição vinculável.</p>}</fieldset>
      <fieldset><legend>Fotografias do mesmo item</legend>{availablePhotos.length ? availablePhotos.map((item, index) => <label key={item.photo_id}><input type="checkbox" checked={photoIds.includes(item.photo_id)} onChange={(event) => setPhotoIds(toggle(photoIds, item.photo_id, event.target.checked))}/>Fotografia {index + 1} · {item.caption}</label>) : <p>Nenhuma fotografia vinculável.</p>}</fieldset>
      <label>Alegação relacionada<select value={claimId} onChange={(event) => setClaimId(event.target.value)}><option value="">Nenhuma</option>{eligibleClaims.map((item, index) => <option key={item.item_id} value={item.item_id}>Registro {index + 1} · {item.text}</option>)}</select></label>
      <label>Quesito relacionado<select value={questionId} onChange={(event) => setQuestionId(event.target.value)}><option value="">Nenhum</option>{eligibleQuestions.map((item, index) => <option key={item.item_id} value={item.item_id}>Registro {index + 1} · {item.text}</option>)}</select></label>
      <button className="primary-action" disabled={busy}>Gerar proposta de análise técnica</button>
    </form></section>}

    {snapshot && <><ol className="pathology-list" aria-label="Patologias propostas">{snapshot.analysis_final.patologias.map((item) => { const latest = effectivePathologyReview(snapshot, item.id); return <li key={item.id}><article><header><h3>{item.id}</h3><span className={`pathology-status pathology-status--${latest?.action.toLowerCase() ?? "pending"}`}>{latest?.action === "APPROVE" ? "Aprovada pelo profissional" : latest?.action === "REJECT" ? "Rejeitada pelo profissional" : "Aguardando revisão"}</span></header><p>{item.manifestacao ?? "Manifestação sem descrição textual."}</p><p><strong>Conclusão técnica:</strong> {item.conclusao_tecnica ?? "[INFORMAÇÃO NECESSÁRIA: conclusão técnica]"}</p><p className="boundary-note">{item.evidencias?.length ? `${item.evidencias.length} ${item.evidencias.length === 1 ? "registro de campo vinculado" : "registros de campo vinculados"}` : "Nenhum registro de campo vinculado"}</p>{latest && <small>{latest.reason} · {formatDateTime(latest.reviewed_at)}</small>}{latest && <TechnicalDetails><span className="data">{latest.professional_id} · evidências {item.evidencias?.join(", ") || "—"}</span></TechnicalDetails>}</article></li>; })}</ol>
      <section className="technical-authority"><h3>Revisão profissional</h3><p>Cada revisão fica registrada sem apagar as anteriores. O padrão inicial é rejeitar; aprovar exige escolha expressa.</p><form onSubmit={review}><label>Patologia<select value={reviewPatId} onChange={(event) => setReviewPatId(event.target.value)}>{snapshot.analysis_final.patologias.map((item) => <option key={item.id} value={item.id}>{item.id} · {item.manifestacao ?? "sem descrição"}</option>)}</select></label><label>Ação profissional<select value={reviewAction} onChange={(event) => setReviewAction(event.target.value as "APPROVE" | "REJECT")}><option value="REJECT">Rejeitar</option><option value="APPROVE">Aprovar</option></select></label><label>Profissional responsável<input value={state.inspection.snapshot.responsible_professional === expert?.profile_id ? expert.full_name : state.inspection.snapshot.responsible_professional} readOnly/></label><label>Fundamentação da revisão<textarea value={reviewReason} onChange={(event) => setReviewReason(event.target.value)}/></label><button className="authority-action" disabled={blocked}>Registrar revisão</button></form></section>
      <details className="technical-audit"><summary>Auditoria dos vínculos</summary><dl><dt>Análise do caso</dt><dd>{snapshot.source_snapshot.case_analysis_snapshot_id} · revisão {snapshot.source_snapshot.case_analysis_revision}</dd><dt>Planejamento</dt><dd>{snapshot.source_snapshot.planning_snapshot_id} · revisão {snapshot.source_snapshot.planning_revision}</dd><dt>Vistoria</dt><dd>{snapshot.source_snapshot.inspection_session_id} · revisão {snapshot.source_snapshot.inspection_revision}</dd><dt>Análise técnica</dt><dd>{snapshot.snapshot_id} · revisão {state.analysis?.revision}</dd></dl></details>
    </>}
    {operationError && <p role="alert">A operação foi recusada. Confirme os vínculos, a revisão atual e a fundamentação profissional.</p>}
  </section>;
}
