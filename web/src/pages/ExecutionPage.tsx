import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Activity, Clock3, FileCheck2, GitCommit, Radio, ShieldAlert } from "lucide-react";
import { useParams } from "react-router-dom";
import { api, formatTime, idempotencyKey } from "../api";
import { Badge, Empty, ErrorNotice, JsonBlock, StateIcon } from "../components";
import type { ExecutionRun, ExecutionRunDetail, Page } from "../types";

export function ExecutionPage() {
  const { projectId = "" } = useParams();
  const [selectedId, setSelectedId] = useState("");
  const runs = useQuery({
    queryKey: ["execution-runs", projectId],
    queryFn: () => api<Page<ExecutionRun>>(`/projects/${projectId}/execution-runs`),
    refetchInterval: 10_000,
  });
  useEffect(() => {
    if (!selectedId && runs.data?.items[0]) setSelectedId(runs.data.items[0].execution_run_id);
  }, [runs.data, selectedId]);
  const detail = useQuery({
    queryKey: ["execution-run", projectId, selectedId],
    queryFn: () => api<ExecutionRunDetail>(`/projects/${projectId}/execution-runs/${selectedId}`),
    enabled: Boolean(selectedId),
    refetchInterval: 10_000,
  });
  if (runs.error) return <ErrorNotice error={runs.error} />;
  if (!runs.data) return <div className="page-loading">正在加载实际执行记录</div>;
  return <main className="page">
    <header className="page-header"><div><span className="eyebrow">实际执行</span><h1>运行与尝试</h1><p>记录 Manifest 之后、Submission 之前的真实执行事实</p></div></header>
    {!runs.data.items.length ? <Empty>暂无实际执行记录</Empty> : <div className="master-detail">
      <section className="record-list" aria-label="实际执行列表">
        {runs.data.items.map((run) => <button className={run.execution_run_id === selectedId ? "record-row active" : "record-row"} key={run.execution_run_id} onClick={() => setSelectedId(run.execution_run_id)}>
          <StateIcon severity={run.status} /><span><strong>{run.status}</strong><small>{formatTime(run.updated_at)}</small></span><Badge value={`G${run.current_generation}`} />
        </button>)}
      </section>
      <section className="detail-panel">
        {detail.error && <ErrorNotice error={detail.error} />}
        {!detail.data ? <div className="page-loading">正在加载执行详情</div> : <ExecutionDetail projectId={projectId} run={detail.data} />}
      </section>
    </div>}
  </main>;
}

function ExecutionDetail({ projectId, run }: { projectId: string; run: ExecutionRunDetail }) {
  const queryClient = useQueryClient();
  const prepareSubmission = useMutation({
    mutationFn: (attemptId: string) => api(`/projects/${projectId}/execution-runs/${run.execution_run_id}/submission`, {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey() },
      body: JSON.stringify({ attempt_id: attemptId, source_agent: "experiment-guardian-web" }),
    }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["execution-run", projectId, run.execution_run_id] }),
  });
  return <>
    <div className="detail-title"><div><Badge value={run.status} /></div><code>{run.execution_run_id}</code></div>
    <div className="fact-strip compact">
      <div><GitCommit /><span>Manifest</span><strong className="mono">{run.run_manifest_id}</strong></div>
      <div><Activity /><span>Generation</span><strong>{run.current_generation}</strong></div>
    </div>
    <p className="evidence-boundary"><ShieldAlert aria-hidden /> Observer 自动采集仍属于 LOCAL_ATTESTED；服务端只独立验证序列、哈希链、版本关系和持久化结果。</p>
    <h2>执行尝试</h2>
    {!run.attempts.length ? <Empty>尚未创建 Attempt</Empty> : <div className="execution-attempts">
      {run.attempts.map((attempt) => <article key={attempt.attempt_id}>
        <header><strong>Attempt {attempt.attempt_number}</strong><Badge value={attempt.effective_status} />{attempt.heartbeat_stale && <Badge value="HEARTBEAT_STALE" />}</header>
        <dl className="facts"><dt>Generation</dt><dd>{attempt.generation}</dd><dt>开始</dt><dd>{formatTime(attempt.started_at)}</dd><dt>最后心跳</dt><dd>#{attempt.last_heartbeat_sequence} · {formatTime(attempt.last_heartbeat_at)}</dd><dt>最后核对</dt><dd>#{attempt.last_checkpoint_sequence} · {formatTime(attempt.last_checkpoint_at)}</dd><dt>Observer</dt><dd>{attempt.observer_tool ? `${attempt.observer_tool}/${attempt.observer_version}` : "-"}</dd><dt>结束</dt><dd>{formatTime(attempt.ended_at)}</dd></dl>
        {attempt.critical_deviation_detected && <p className="execution-failure">运行期间发现关键偏离，首次记录于 {formatTime(attempt.first_critical_deviation_at)}。后续恢复原值不会清除此记录。</p>}
        {attempt.failure_reason && <p className="execution-failure">{attempt.failure_reason}</p>}
        <details open={attempt.artifacts?.some((item) => !item.cloud_hash_verified)}><summary><FileCheck2 aria-hidden /> 执行材料 <Badge value={`${attempt.artifacts?.length ?? 0}`} /></summary>
          {!attempt.artifacts?.length ? <Empty>尚未采集执行材料</Empty> : <div className="execution-events">{attempt.artifacts.map((artifact) => <div key={artifact.artifact_id}><FileCheck2 aria-hidden /><span><strong>{artifact.artifact_type} · {artifact.filename}</strong><small>{artifact.capture.source_reference} · {artifact.cloud_hash_verified ? `固定版本 ${artifact.version_id}` : "等待云端固定版本验证"}</small></span><code>{artifact.sha256.slice(0, 12)}</code></div>)}</div>}
          {attempt.submission_id ? <p>已创建 Submission 草稿：<code>{attempt.submission_id}</code></p> : canPrepareSubmission(attempt) && <button type="button" disabled={prepareSubmission.isPending} onClick={() => prepareSubmission.mutate(attempt.attempt_id)}>创建 Submission 草稿</button>}
          {prepareSubmission.error && <ErrorNotice error={prepareSubmission.error} />}
        </details>
        {attempt.start_conformance_report && <details open={attempt.start_conformance_status === "CRITICAL_DEVIATION"}><summary>启动一致性 <Badge value={attempt.start_conformance_status ?? "UNKNOWN"} /></summary><JsonBlock value={attempt.start_conformance_report} /></details>}
        {attempt.latest_checkpoint_conformance_report && <details open={attempt.latest_checkpoint_conformance_status === "CRITICAL_DEVIATION"}><summary>运行中一致性 <Badge value={attempt.latest_checkpoint_conformance_status ?? "UNKNOWN"} /></summary><JsonBlock value={attempt.latest_checkpoint_conformance_report} /></details>}
        {attempt.final_conformance_report && <details open={attempt.final_conformance_status === "CRITICAL_DEVIATION"}><summary>结束一致性 <Badge value={attempt.final_conformance_status ?? "UNKNOWN"} /></summary><JsonBlock value={attempt.final_conformance_report} /></details>}
      </article>)}
    </div>}
    <h2>事件链</h2>
    {!run.events.length ? <Empty>暂无事件</Empty> : <div className="execution-events">{run.events.map((event) => <div key={event.event_id}><Radio aria-hidden /><span><strong>#{event.sequence} {event.event_type}</strong><small>{formatTime(event.created_at)} · generation {event.generation}</small></span><code>{event.event_hash.slice(0, 12)}</code></div>)}</div>}
    <details><summary><Clock3 aria-hidden /> Manifest 固化快照</summary><JsonBlock value={run.expected_snapshot} /></details>
  </>;
}

function canPrepareSubmission(attempt: ExecutionRunDetail["attempts"][number]): boolean {
  const terminal = ["SUCCEEDED", "FAILED", "TERMINATED", "LOST"].includes(attempt.status);
  const types = new Set((attempt.artifacts ?? []).filter((item) => item.cloud_hash_verified).map((item) => item.artifact_type));
  return terminal && types.has("CONFIG") && types.has("RESULT") && (attempt.artifacts ?? []).every((item) => item.cloud_hash_verified);
}
