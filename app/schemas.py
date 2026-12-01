from typing import Literal

from pydantic import BaseModel, Field

SLUG_PATTERN = r"^[a-z0-9][a-z0-9-]{1,62}$"


class LoginRequest(BaseModel):
    tenant: str = Field(description="Tenant slug, e.g. 'acme'")
    email: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class TenantCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    slug: str = Field(pattern=SLUG_PATTERN)
    admin_email: str = Field(min_length=3, max_length=320)
    admin_password: str = Field(min_length=8, max_length=128)
    rpm_limit: int = Field(default=60, gt=0)
    monthly_token_budget: int = Field(default=1_000_000, ge=0)
    allowed_models: list[str] = Field(default_factory=lambda: ["gpt-4o-mini"], min_length=1)
    fallback_models: list[str] = Field(default_factory=list)
    eval_sample_rate: float = Field(default=0.2, ge=0, le=1)


class TenantUpdate(BaseModel):
    rpm_limit: int | None = Field(default=None, gt=0)
    monthly_token_budget: int | None = Field(default=None, ge=0)
    allowed_models: list[str] | None = None
    fallback_models: list[str] | None = None
    eval_sample_rate: float | None = Field(default=None, ge=0, le=1)


class UserCreate(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=8, max_length=128)
    role: Literal["admin", "member"] = "member"


class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    """OpenAI-compatible subset, plus a `cache` switch."""

    model: str | None = None
    messages: list[ChatMessage] = Field(min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, gt=0, le=32_000)
    cache: bool = True
    stream: bool = False


class EvalCase(BaseModel):
    input: str = Field(min_length=1)
    expected_output: str | None = None
    context: list[str] | None = None


MetricName = Literal["answer_relevancy", "correctness", "faithfulness"]


class EvalRunCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    model: str | None = None
    metrics: list[MetricName] = Field(default_factory=lambda: ["answer_relevancy"], min_length=1)
    threshold: float = Field(default=0.5, ge=0, le=1)
    cases: list[EvalCase] = Field(min_length=1)
