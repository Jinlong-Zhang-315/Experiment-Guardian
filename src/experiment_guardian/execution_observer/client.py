"""observer 使用的窄 REST 客户端。"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import httpx


class ObserverApiError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None, retryable: bool) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class ObserverApiClient:
    def __init__(self, api_url: str, api_token: str, *, timeout: float = 15.0) -> None:
        base = api_url.rstrip("/")
        self.base_url = base if base.endswith("/api/v1") else base + "/api/v1"
        self.api_token = api_token
        self._client = httpx.Client(timeout=timeout)

    def close(self) -> None:
        self._client.close()

    def create_run(
        self, project_id: str, manifest_id: str, *, idempotency_key: UUID
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/projects/{project_id}/execution-runs",
            token=self.api_token,
            payload={"run_manifest_id": manifest_id},
            idempotency_key=idempotency_key,
        )

    def get_run(self, project_id: str, run_id: str) -> dict[str, Any]:
        return self._request(
            "GET", f"/projects/{project_id}/execution-runs/{run_id}", token=self.api_token
        )

    def create_attempt(
        self,
        *,
        project_id: str,
        run_id: str,
        payload: dict[str, Any],
        idempotency_key: UUID,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/projects/{project_id}/execution-runs/{run_id}/attempts",
            token=self.api_token,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def rotate_credential(
        self,
        *,
        project_id: str,
        attempt_id: str,
        payload: dict[str, Any],
        idempotency_key: UUID,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/projects/{project_id}/execution-attempts/{attempt_id}/credentials/rotate",
            token=self.api_token,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def execution_request(
        self,
        *,
        path: str,
        execution_token: str,
        payload: dict[str, Any],
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            path,
            token=execution_token,
            payload=payload,
            idempotency_key=UUID(idempotency_key) if idempotency_key else None,
        )

    def upload_artifact(
        self, *, upload_url: str, required_headers: dict[str, str], content: bytes
    ) -> None:
        try:
            response = self._client.put(upload_url, headers=required_headers, content=content)
        except httpx.RequestError as exc:
            raise ObserverApiError("对象存储暂时不可达", status_code=None, retryable=True) from exc
        if not response.is_success:
            raise ObserverApiError(
                f"Artifact 上传返回 HTTP {response.status_code}",
                status_code=response.status_code,
                retryable=response.status_code in {408, 425, 429, 500, 502, 503, 504},
            )

    def prepare_submission(
        self,
        *,
        project_id: str,
        run_id: str,
        attempt_id: str,
        source_agent: str,
        idempotency_key: UUID,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/projects/{project_id}/execution-runs/{run_id}/submission",
            token=self.api_token,
            payload={"attempt_id": attempt_id, "source_agent": source_agent},
            idempotency_key=idempotency_key,
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        token: str,
        payload: dict[str, Any] | None = None,
        idempotency_key: UUID | None = None,
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {token}"}
        if idempotency_key is not None:
            headers["Idempotency-Key"] = str(idempotency_key)
        try:
            response = self._client.request(
                method, self.base_url + path, headers=headers, json=payload
            )
        except httpx.RequestError as exc:
            raise ObserverApiError(
                "Experiment Guardian 暂时不可达", status_code=None, retryable=True
            ) from exc
        if response.is_success:
            value = response.json()
            if not isinstance(value, dict):
                raise ObserverApiError(
                    "服务端返回结构无效", status_code=response.status_code, retryable=True
                )
            return value
        message = f"Experiment Guardian 返回 HTTP {response.status_code}"
        try:
            body = response.json()
            detail = body.get("error", body.get("detail")) if isinstance(body, dict) else None
            if isinstance(detail, dict) and isinstance(detail.get("message"), str):
                message = detail["message"]
            elif isinstance(detail, str):
                message = detail
        except ValueError:
            pass
        raise ObserverApiError(
            message,
            status_code=response.status_code,
            retryable=response.status_code in {408, 425, 429, 500, 502, 503, 504},
        )
