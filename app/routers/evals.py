from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status

from app.config import get_settings
from app.db import tenant_tx
from app.deps import Principal, get_principal, require_user
from app.schemas import EvalRunCreate
from app.services import budget
from app.services.evals import METRIC_REQUIREMENTS, run_eval
from app.services.tenants import get_tenant

router = APIRouter(prefix="/v1/evals", tags=["evals"])

RUN_COLUMNS = (
    "id, name, model, metrics, threshold, evaluator, status, total_cases, summary, error, "
    "created_at, completed_at"
)


@router.post("/runs", status_code=status.HTTP_202_ACCEPTED)
async def create_run(
    body: EvalRunCreate, background: BackgroundTasks, p: Principal = Depends(require_user)
) -> dict:
    s = get_settings()
    if len(body.cases) > s.eval_max_cases:
        raise HTTPException(422, f"At most {s.eval_max_cases} cases per run")
    for metric in body.metrics:
        needs = METRIC_REQUIREMENTS[metric]
        if needs and any(not getattr(c, needs) for c in body.cases):
            raise HTTPException(422, f"Metric '{metric}' needs '{needs}' on every case")

    async with tenant_tx(p.tenant_id) as conn:
        tenant = await get_tenant(conn)
        model = body.model or tenant["allowed_models"][0]
        if model not in tenant["allowed_models"]:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"Model '{model}' is not enabled for this tenant")
        if await budget.used_tokens(conn, p.tenant_id) >= tenant["monthly_token_budget"]:
            raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, "Monthly token budget is used up")
        run_id = await conn.fetchval(
            "INSERT INTO eval_runs (name, model, metrics, threshold, evaluator, total_cases, created_by) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING id",
            body.name, model, list(body.metrics), body.threshold, s.evaluator_name,
            len(body.cases), p.user_id,
        )

    background.add_task(
        run_eval, p, run_id, model, list(body.metrics), body.threshold,
        [c.model_dump() for c in body.cases],
    )
    return {"id": run_id, "status": "queued", "model": model, "evaluator": s.evaluator_name}


@router.get("/runs")
async def list_runs(
    limit: int = Query(50, ge=1, le=200), p: Principal = Depends(get_principal)
) -> list[dict]:
    async with tenant_tx(p.tenant_id) as conn:
        rows = await conn.fetch(
            f"SELECT {RUN_COLUMNS} FROM eval_runs ORDER BY created_at DESC LIMIT $1", limit
        )
    return [dict(r) for r in rows]


@router.get("/runs/{run_id}")
async def get_run(run_id: UUID, p: Principal = Depends(get_principal)) -> dict:
    async with tenant_tx(p.tenant_id) as conn:
        run = await conn.fetchrow(f"SELECT {RUN_COLUMNS} FROM eval_runs WHERE id = $1", run_id)
        if run is None:  # also what another tenant's run id looks like under RLS
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Eval run not found")
        results = await conn.fetch(
            "SELECT case_index, input, actual_output, expected_output, metric, score, threshold, "
            "passed, reason, evaluator FROM eval_results WHERE run_id = $1 "
            "ORDER BY case_index, metric",
            run_id,
        )
    return {**dict(run), "results": [dict(r) for r in results]}


@router.get("/live")
async def live_results(
    limit: int = Query(50, ge=1, le=200), p: Principal = Depends(get_principal)
) -> list[dict]:
    async with tenant_tx(p.tenant_id) as conn:
        rows = await conn.fetch(
            """
            SELECT e.id, e.request_id, r.model_used AS model, e.input, e.actual_output,
                   e.metric, e.score, e.passed, e.reason, e.evaluator, e.created_at
            FROM eval_results e
            JOIN request_logs r ON r.id = e.request_id
            WHERE e.run_id IS NULL
            ORDER BY e.created_at DESC
            LIMIT $1
            """,
            limit,
        )
    return [dict(r) for r in rows]
