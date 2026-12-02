"""实际执行 Run/Attempt 的 REST API。"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Query, status

from experiment_guardian.api.dependencies import ApiIdentity, CsrfIdentity, ExecutionApiIdentity
from experiment_guardian.application.container import (
    get_execution_artifact_service,
    get_execution_service,
)
from experiment_guardian.domain.execution import (
    ExecutionArtifactFinalizeRequest,
    ExecutionArtifactFinalizeResult,
    ExecutionArtifactPrepareRequest,
    ExecutionArtifactPrepareResult,
    ExecutionAttemptCreateRequest,
    ExecutionAttemptFinishRequest,
    ExecutionAttemptMutationResult,
    ExecutionAttemptStartRequest,
    ExecutionCheckpointReceipt,
    ExecutionCheckpointRequest,
    ExecutionCredentialReceipt,
    ExecutionCredentialRotateRequest,
    ExecutionHeartbeatReceipt,
    ExecutionHeartbeatRequest,
    ExecutionRunCreateRequest,
    ExecutionRunDetail,
    ExecutionRunPage,
    ExecutionRunView,
    ExecutionSubmissionPrepareRequest,
    ExecutionSubmissionPrepareResult,
)

router = APIRouter(tags=["executions"])


@router.post(
    "/projects/{project_id}/execution-runs",
    response_model=ExecutionRunView,
    status_code=status.HTTP_201_CREATED,
)
async def create_execution_run(
    project_id: UUID,
    request: ExecutionRunCreateRequest,
    identity: CsrfIdentity,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> ExecutionRunView:
    return get_execution_service().create_run(
        project_id=project_id,
        request=request,
        identity=identity,
        idempotency_key=idempotency_key,
    )


@router.get(
    "/projects/{project_id}/execution-runs",
    response_model=ExecutionRunPage,
)
async def list_execution_runs(
    project_id: UUID,
    identity: ApiIdentity,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> ExecutionRunPage:
    return get_execution_service().list_runs(project_id=project_id, identity=identity, limit=limit)


@router.get(
    "/projects/{project_id}/execution-runs/{run_id}",
    response_model=ExecutionRunDetail,
)
async def get_execution_run(
    project_id: UUID,
    run_id: UUID,
    identity: ApiIdentity,
    after_event_sequence: Annotated[int, Query(ge=0)] = 0,
    event_limit: Annotated[int, Query(ge=1, le=100)] = 100,
) -> ExecutionRunDetail:
    return get_execution_service().get_run(
        project_id=project_id,
        run_id=run_id,
        identity=identity,
        after_event_sequence=after_event_sequence,
        event_limit=event_limit,
    )


@router.post(
    "/projects/{project_id}/execution-runs/{run_id}/attempts",
    response_model=ExecutionAttemptMutationResult,
    status_code=status.HTTP_201_CREATED,
)
async def create_execution_attempt(
    project_id: UUID,
    run_id: UUID,
    request: ExecutionAttemptCreateRequest,
    identity: CsrfIdentity,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> ExecutionAttemptMutationResult:
    return get_execution_service().create_attempt(
        project_id=project_id,
        run_id=run_id,
        request=request,
        identity=identity,
        idempotency_key=idempotency_key,
    )


@router.post(
    "/execution-attempts/{attempt_id}/start",
    response_model=ExecutionAttemptMutationResult,
)
async def start_execution_attempt(
    attempt_id: UUID,
    request: ExecutionAttemptStartRequest,
    identity: ExecutionApiIdentity,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> ExecutionAttemptMutationResult:
    return get_execution_service().start_attempt(
        attempt_id=attempt_id,
        request=request,
        identity=identity,
        idempotency_key=idempotency_key,
    )


@router.post(
    "/execution-attempts/{attempt_id}/heartbeat",
    response_model=ExecutionHeartbeatReceipt,
)
async def heartbeat_execution_attempt(
    attempt_id: UUID,
    request: ExecutionHeartbeatRequest,
    identity: ExecutionApiIdentity,
) -> ExecutionHeartbeatReceipt:
    return get_execution_service().heartbeat(
        attempt_id=attempt_id, request=request, identity=identity
    )


@router.post(
    "/execution-attempts/{attempt_id}/checkpoints",
    response_model=ExecutionCheckpointReceipt,
)
async def checkpoint_execution_attempt(
    attempt_id: UUID,
    request: ExecutionCheckpointRequest,
    identity: ExecutionApiIdentity,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> ExecutionCheckpointReceipt:
    return get_execution_service().checkpoint(
        attempt_id=attempt_id,
        request=request,
        identity=identity,
        idempotency_key=idempotency_key,
    )


@router.post(
    "/execution-attempts/{attempt_id}/finish",
    response_model=ExecutionAttemptMutationResult,
)
async def finish_execution_attempt(
    attempt_id: UUID,
    request: ExecutionAttemptFinishRequest,
    identity: ExecutionApiIdentity,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> ExecutionAttemptMutationResult:
    return get_execution_service().finish_attempt(
        attempt_id=attempt_id,
        request=request,
        identity=identity,
        idempotency_key=idempotency_key,
    )


@router.post(
    "/execution-attempts/{attempt_id}/artifacts/prepare",
    response_model=ExecutionArtifactPrepareResult,
)
async def prepare_execution_artifacts(
    attempt_id: UUID,
    request: ExecutionArtifactPrepareRequest,
    identity: ExecutionApiIdentity,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> ExecutionArtifactPrepareResult:
    return get_execution_artifact_service().prepare(
        attempt_id=attempt_id,
        request=request,
        identity=identity,
        idempotency_key=idempotency_key,
    )


@router.post(
    "/execution-attempts/{attempt_id}/artifacts/finalize",
    response_model=ExecutionArtifactFinalizeResult,
)
async def finalize_execution_artifacts(
    attempt_id: UUID,
    request: ExecutionArtifactFinalizeRequest,
    identity: ExecutionApiIdentity,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> ExecutionArtifactFinalizeResult:
    return get_execution_artifact_service().finalize(
        attempt_id=attempt_id,
        request=request,
        identity=identity,
        idempotency_key=idempotency_key,
    )


@router.post(
    "/projects/{project_id}/execution-runs/{run_id}/submission",
    response_model=ExecutionSubmissionPrepareResult,
    status_code=status.HTTP_201_CREATED,
)
async def prepare_execution_submission(
    project_id: UUID,
    run_id: UUID,
    request: ExecutionSubmissionPrepareRequest,
    identity: CsrfIdentity,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> ExecutionSubmissionPrepareResult:
    return get_execution_artifact_service().prepare_submission(
        project_id=project_id,
        run_id=run_id,
        request=request,
        identity=identity,
        idempotency_key=idempotency_key,
    )


@router.post(
    "/projects/{project_id}/execution-attempts/{attempt_id}/credentials/rotate",
    response_model=ExecutionCredentialReceipt,
)
async def rotate_execution_credential(
    project_id: UUID,
    attempt_id: UUID,
    request: ExecutionCredentialRotateRequest,
    identity: CsrfIdentity,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> ExecutionCredentialReceipt:
    return get_execution_service().rotate_credential(
        project_id=project_id,
        attempt_id=attempt_id,
        request=request,
        identity=identity,
        idempotency_key=idempotency_key,
    )
