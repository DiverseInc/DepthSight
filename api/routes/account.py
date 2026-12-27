import logging
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
import redis.asyncio as redis

from typing import List
from datetime import datetime, timezone
from .. import crud, models, schemas
from ..auth import get_current_user
from ..database import get_db
from ..gamification import grant_achievement
from ..redis_client import get_redis_client
from ..plans import build_quota_rows, plans_config


logger = logging.getLogger(__name__)

account_router = APIRouter(
    prefix="/api/v1/account",
    tags=["Account"],
    dependencies=[Depends(get_current_user)],
)


@account_router.get(
    "/status",
    response_model=schemas.ApiResponseData[schemas.AccountStatusData],
    summary="Get account status, plan and quotas",
)
async def get_account_status(
    current_user: models.User = Depends(get_current_user),
    redis_client: redis.Redis = Depends(get_redis_client),
    db: AsyncSession = Depends(get_db),
):
    """
    Returns information on user's current plan and quota usage.
    """
    user_plan_name = current_user.plan
    plan_config = plans_config.get_plan(user_plan_name)
    if not plan_config:
        raise HTTPException(status_code=404, detail="Plan not found")

    quotas_config = plan_config.get("quotas", {})

    now = datetime.now(timezone.utc)

    async def _usage(quota_key: str, bucket: str) -> int:
        """The units used in one bucket of one quota."""
        used_value_raw = await redis_client.get(
            f"usage:{current_user.id}:{quota_key}:{bucket}"
        )
        return int(used_value_raw) if used_value_raw else 0

    # A quota whose limit is 0 is FORBIDDEN on this tier, so it is not
    # published as a row -- see api/plans.py.
    quota_statuses = [
        schemas.QuotaStatus(**row)
        for row in await build_quota_rows(
            quotas_config, now=now, usage_lookup=_usage
        )
    ]

    referral_config = plans_config.get_referral_bonus_config()

    # Get user bonuses
    bonuses = await crud.get_user_bonuses(db, user_id=current_user.id)
    bonus_infos = [schemas.BonusInfo.model_validate(bonus) for bonus in bonuses]

    account_status_data = schemas.AccountStatusData(
        planName=user_plan_name,
        planExpiresAt=current_user.plan_expires_at,
        quotas=quota_statuses,
        bonuses=bonus_infos,
        referral_program=referral_config,
    )

    return schemas.ApiResponseData[schemas.AccountStatusData](data=account_status_data)


@account_router.get(
    "/paper",
    response_model=schemas.ApiResponseData[List[schemas.PaperWallet]],
    summary="Get paper trading account balances",
)
async def get_paper_wallet(
    db: AsyncSession = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Retrieves the paper trading wallet balances for the current user.

    A READ NEVER CREATES MONEY. If the wallet does not exist it is reported
    as absent; the wallet is created by the explicit
    `POST /api/v1/account/paper/reset`. Creating one here used to give every
    wallet-less account a $10,000 balance, which the risk manager then
    adopted as the day's opening balance -- a $10,000 denominator that made
    the daily-loss gate untrippable.
    """
    wallet_assets = await crud.get_paper_wallet(db, user_id=current_user.id)

    return {"data": wallet_assets}


@account_router.post(
    "/paper/reset",
    response_model=schemas.ApiResponseData[List[schemas.PaperWallet]],
    summary="Reset paper trading account",
)
async def reset_paper_wallet(
    db: AsyncSession = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Resets the paper trading account for the current user to the default initial balance.
    """
    logger.info(f"User '{current_user.username}' resetting paper trading account.")

    updated_wallet = await crud.init_or_reset_paper_wallet(
        db, user_id=current_user.id, reset=True
    )

    # Grant 'reset_paper' achievement
    await grant_achievement(db, current_user.id, "reset_paper")

    await db.commit()

    return {"data": updated_wallet}
