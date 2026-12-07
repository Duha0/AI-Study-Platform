"""User profile endpoints: onboarding and profile updates."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.database import get_db
from app.models.models import DeletionManifest, Material, User
from app.schemas.schemas import OnboardingRequest, ProfileUpdateRequest, UserOut
from app.services.storage import storage as get_storage

router = APIRouter(prefix="/api/users", tags=["users"])


@router.post("/onboarding", response_model=UserOut)
def complete_onboarding(
    payload: OnboardingRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    current_user.studying = payload.studying.strip()
    current_user.study_level = payload.study_level
    current_user.onboarding_completed = True
    if payload.interface_language:
        current_user.interface_language = payload.interface_language
    if payload.ai_content_language:
        current_user.ai_content_language = payload.ai_content_language
    db.add(current_user)
    db.commit()
    db.refresh(current_user)
    return current_user


@router.patch("/me", response_model=UserOut)
def update_profile(
    payload: ProfileUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    current_user.full_name = payload.full_name.strip()
    current_user.studying = payload.studying.strip()
    current_user.study_level = payload.study_level
    if payload.interface_language is not None:
        current_user.interface_language = payload.interface_language
    if payload.ai_content_language is not None:
        current_user.ai_content_language = payload.ai_content_language
    db.add(current_user)
    db.commit()
    db.refresh(current_user)
    return current_user


@router.delete("/me", status_code=204)
def delete_account(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # Capture identity before user deletion so manifests survive for retry.
    deleted_email = current_user.email
    user_id = current_user.id

    # Collect owned stored files before DB deletion.
    materials = db.query(Material).filter(Material.user_id == current_user.id).all()
    stored_names = [m.stored_name for m in materials if m.stored_name]

    # Create deletion manifest entries for each file.
    for name in stored_names:
        manifest = DeletionManifest(
            user_id=user_id,
            deleted_email=deleted_email,
            stored_name=name,
            status="pending",
        )
        db.add(manifest)

    # Delete the user (cascades to subjects, materials, progress, etc.).
    # DeletionManifest.user_id uses ON DELETE SET NULL, so manifest rows survive.
    db.delete(current_user)
    db.commit()

    # Attempt B2 deletion for each file, updating manifest.
    storage = get_storage()
    for name in stored_names:
        manifest = db.query(DeletionManifest).filter(
            DeletionManifest.deleted_email == deleted_email,
            DeletionManifest.stored_name == name,
        ).first()
        if not manifest:
            continue
        try:
            storage.delete_file(name)
            manifest.status = "deleted"
            manifest.last_error = None
        except Exception as exc:  # noqa: BLE001
            manifest.attempts += 1
            manifest.status = "failed"
            manifest.last_error = str(exc)
        db.add(manifest)
    db.commit()
    return None


@router.post("/deletion-retry", status_code=204)
def retry_deletion(
    deleted_email: str,
    db: Session = Depends(get_db),
):
    """Retry failed B2 deletions from a previous account deletion.

    Accepts the deleted user's email (known to the account owner) so retry
    works even after the account no longer exists. No authentication required
    because manifests are tied to email + stored_name, and B2 delete is
    idempotent for already-removed objects.
    """
    failed = db.query(DeletionManifest).filter(
        DeletionManifest.deleted_email == deleted_email.strip().lower(),
        DeletionManifest.status == "failed",
    ).all()
    if not failed:
        return None

    storage = get_storage()
    for manifest in failed:
        try:
            storage.delete_file(manifest.stored_name)
            manifest.status = "deleted"
            manifest.last_error = None
        except Exception as exc:  # noqa: BLE001
            manifest.attempts += 1
            manifest.status = "failed"
            manifest.last_error = str(exc)
        db.add(manifest)
    db.commit()
    return None
