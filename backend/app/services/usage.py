"""Per-user daily AI usage tracking and enforcement."""

from datetime import date, datetime, timezone

from sqlalchemy import select, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.database import engine
from app.models.models import AiUsage

AI_DAILY_LIMIT = 5
PDF_USER_LIMIT = 3
MAX_PDF_BYTES = 10 * 1024 * 1024


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


def check_and_increment_ai_usage(db: Session, user_id: int) -> None:
    """Atomically increment the user's daily AI counter; raise if over limit.

    Uses database-level upsert (ON CONFLICT) for PostgreSQL and a retry loop
    for SQLite to ensure concurrent requests cannot exceed the limit.
    """
    today = utc_today()
    is_postgres = engine.dialect.name == "postgresql"

    if is_postgres:
        # PostgreSQL: use ON CONFLICT DO UPDATE for atomic increment
        stmt = pg_insert(AiUsage).values(
            user_id=user_id,
            usage_date=today,
            count=1,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[AiUsage.user_id, AiUsage.usage_date],
            set_={AiUsage.count: AiUsage.count + 1, AiUsage.updated_at: func.now()},
        ).returning(AiUsage.count)
        result = db.execute(stmt).scalar()
        if result is not None and result > AI_DAILY_LIMIT:
            db.rollback()
            from fastapi import HTTPException
            raise HTTPException(status_code=429, detail="Daily AI generation limit reached (5 per day).")
        db.commit()
    else:
        # SQLite/other: retry loop with unique constraint
        max_retries = 3
        for attempt in range(max_retries):
            row = db.scalar(
                select(AiUsage).where(AiUsage.user_id == user_id, AiUsage.usage_date == today)
            )
            if row is None:
                row = AiUsage(user_id=user_id, usage_date=today, count=0)
                db.add(row)
                try:
                    db.flush()
                except Exception:
                    db.rollback()
                    if attempt == max_retries - 1:
                        raise
                    continue
            if row.count >= AI_DAILY_LIMIT:
                db.rollback()
                from fastapi import HTTPException
                raise HTTPException(status_code=429, detail="Daily AI generation limit reached (5 per day).")
            row.count += 1
            db.commit()
            return
        # If we exhausted retries, raise
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail="Could not acquire usage lock, please retry.")
