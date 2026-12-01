from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Database: the API uses the restricted app role; migrations use the owner.
    database_url: str = "postgresql://tenantgate_app:app_password@localhost:5433/tenantgate"
    database_admin_url: str = "postgresql://postgres:postgres@localhost:5433/tenantgate"
    app_db_password: str = "app_password"

    redis_url: str = "redis://localhost:6380/0"

    # Auth
    jwt_secret: str = "change-me-to-a-long-random-string"
    jwt_algorithm: str = "HS256"
    jwt_ttl_minutes: int = 60
    jwt_issuer: str = "tenantgate"
    platform_admin_key: str = "dev-platform-admin-key"

    # LLM
    mock_llm: bool = True
    mock_fail_models: str = ""  # comma-separated
    llm_timeout_seconds: float = 30.0
    # Tokens reserved for the answer when a request does not set max_tokens.
    budget_reserve_completion_tokens: int = 256

    # Caching
    embedding_model: str = "hash"
    embedding_dim: int = 384
    semantic_cache_threshold: float = 0.92
    exact_cache_ttl_seconds: int = 3600

    # Evals
    eval_judge_model: str = ""
    eval_max_cases: int = 100

    @property
    def mock_fail_model_list(self) -> list[str]:
        return [m.strip() for m in self.mock_fail_models.split(",") if m.strip()]

    @property
    def evaluator_name(self) -> str:
        return "deepeval" if self.eval_judge_model else "heuristic"


@lru_cache
def get_settings() -> Settings:
    return Settings()
