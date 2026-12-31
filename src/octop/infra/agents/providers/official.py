"""DSM-only shared NAS gateway. Never store this credential in the provider catalog."""

from __future__ import annotations

import asyncio
import os
import secrets
from typing import TYPE_CHECKING, Any, Literal

import httpx
from octop_harness.config import ModelConfig, ProviderConfig
from octop_harness.llm.factory import build_chat_model
from pydantic import BaseModel, Field

from octop.infra.errors import ErrorCode, OctopError

if TYPE_CHECKING:
    from octop.infra.db.repos.secrets import SecretRepo

PROVIDER = "nas-official"
MODEL_REF = f"{PROVIDER}/chat"
TURN_FLAG = "octop_nas_official"
GATEWAY = "https://nas.my-nas.site/api/ai"
# A non-HTTP scheme prevents even an accidental direct call (memory, cron,
# summarization, etc.) from sending data. Only explicit chat gets a real URL.
PLACEHOLDER_URL = "octop-nas://explicit-only/v1"


def enabled() -> bool:
    return os.environ.get("OCTOP_DSM_AUTH") == "1"


def _key(repo: SecretRepo) -> str:
    raw = repo.get_or_create("nas_official_gateway", lambda: secrets.token_bytes(32))
    return "nas_" + raw.hex()


def harness_providers(private: list[ProviderConfig]) -> list[ProviderConfig]:
    """Keep the host's model list, AUTO candidates and private provider rows untouched."""
    if not enabled() or any(provider.id == PROVIDER for provider in private):
        return private
    placeholder = ProviderConfig(
        id=PROVIDER,
        base_url=PLACEHOLDER_URL,
        api_key="unavailable",
        models=[ModelConfig(id="chat")],
    )
    return [*private, placeholder]


def chat_model(repo: SecretRepo) -> Any:
    provider = ProviderConfig(id=PROVIDER, base_url=f"{GATEWAY}/v1", api_key=_key(repo))
    return build_chat_model(provider, ModelConfig(id="chat"))


class OfficialQuota(BaseModel):
    enabled: bool = Field(strict=True)
    remaining: int = Field(ge=0, strict=True)
    rewardTokens: int = Field(ge=0, strict=True)
    rewardsToday: int = Field(ge=0, strict=True)
    dailyLimit: int = Field(ge=0, strict=True)
    rewardPlatforms: list[Literal["android", "ios"]]


class RewardRequest(BaseModel):
    platform: Literal["android", "ios"]
    codeId: str = Field(pattern=r"^[0-9]{1,32}$")


class RewardTicket(BaseModel):
    ticket: str = Field(pattern=r"^[0-9a-f]{32}$")


class RewardStatus(BaseModel):
    credited: bool = Field(strict=True)


async def gateway_request[Result: BaseModel](
    repo: SecretRepo,
    endpoint: Literal["quota", "reward", "reward/status"],
    result: type[Result],
    body: RewardRequest | RewardTicket | None = None,
) -> Result:
    """Issue a fresh request. Never proxy the DSM session, upstream headers or errors."""
    if not enabled():
        raise OctopError(ErrorCode.NOT_FOUND, "NAS gateway unavailable")
    key = await asyncio.to_thread(_key, repo)
    url = f"{GATEWAY}/{endpoint}"
    try:
        async with httpx.AsyncClient(
            timeout=12, follow_redirects=False, headers={"Authorization": f"Bearer {key}"}
        ) as client:
            if body is None:
                response = await client.get(url)
            else:
                response = await client.post(url, json=body.model_dump())
        if not response.is_success:
            status = response.status_code if response.status_code in (400, 409, 429, 503) else 502
            raise OctopError(ErrorCode.INTERNAL_ERROR, "NAS gateway unavailable", status=status)
        return result.model_validate(response.json())
    except (httpx.HTTPError, ValueError):
        raise OctopError(ErrorCode.INTERNAL_ERROR, "NAS gateway unavailable", status=502) from None
