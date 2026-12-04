"""Map service-layer errors to HTTP responses with one error envelope: {"detail": ...} (I6, A12)."""

from contextlib import contextmanager

from fastapi import HTTPException, status

from app import db
from app.services.user_management_service import ServiceError


@contextmanager
def service_errors():
    try:
        yield
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except db.DatabaseConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Conflict: {exc.code}") from exc
    except db.DatabaseUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database unavailable") from exc
