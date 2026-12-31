"""Resolve an explicit DSM chat turn without changing the shared model factory."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import cached_property
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from octop_harness.middleware.runtime import runtime_config

from octop.infra.agents.providers import official
from octop.infra.errors import ErrorCode, OctopError

if TYPE_CHECKING:
    from octop.infra.db.repos.secrets import SecretRepo


class OfficialModelMiddleware(AgentMiddleware[Any, Any]):
    """Only the user-selected model can opt in, including a resumed tool approval."""

    def __init__(self, repo: SecretRepo) -> None:
        super().__init__()
        self._repo = repo

    @cached_property
    def _model(self) -> Any:
        return official.chat_model(self._repo)

    @staticmethod
    def _requested(request: ModelRequest[Any]) -> bool:
        cfg = runtime_config(request).get("configurable") or {}
        explicit = cfg.get(official.TURN_FLAG) is True
        placeholder = getattr(request.model, "openai_api_base", None) == official.PLACEHOLDER_URL
        if not explicit and not placeholder:
            return False
        if not (explicit and placeholder and cfg.get("model") == official.MODEL_REF):
            raise OctopError(ErrorCode.FORBIDDEN, "Select a model for this conversation")
        return True

    def wrap_model_call(
        self, request: ModelRequest[Any], handler: Callable[[ModelRequest[Any]], ModelResponse[Any]]
    ) -> ModelResponse[Any]:
        if self._requested(request):
            request = request.override(model=self._model)
        return handler(request)

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        if self._requested(request):
            model = await asyncio.to_thread(lambda: self._model)
            request = request.override(model=model)
        return await handler(request)
