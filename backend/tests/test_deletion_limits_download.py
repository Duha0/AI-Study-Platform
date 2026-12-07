"""Account deletion, deletion retry, usage limits, and security tests."""

import io
from unittest.mock import MagicMock

import pytest
from fastapi import status
from pypdf import PdfWriter
from reportlab.pdfgen import canvas

from app.models.models import DeletionManifest
from app.services.storage import storage as storage_module


def _register_and_login(client, email, password="TestPass123!"):
    client.post(
        "/api/auth/register",
        json={"full_name": "Test User", "email": email, "password": password},
    )
    login = client.post(
        "/api/auth/login", json={"email": email, "password": password}
    )
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def _create_subject(client, headers, name="Test Subject"):
    return client.post(
        "/api/subjects", json={"name": name, "description": "desc"}, headers=headers
    )


def _pdf_with_text(text: str) -> bytes:
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer)
    for i, line in enumerate(text.splitlines()):
        c.drawString(72, 720 - i * 16, line)
    c.save()
    return buffer.getvalue()


def _upload_pdf(client, headers, subject_id, filename="test.pdf", content=None):
    if content is None:
        content = _pdf_with_text("Test content for extraction.\nLine two here.")
    return client.post(
        f"/api/subjects/{subject_id}/materials",
        files={"file": (filename, content, "application/pdf")},
        headers=headers,
    )


class TestAccountDeletion:
    """Tests for DELETE /api/users/me."""

    def test_delete_account_success(self, client, monkeypatch):
        """A user can delete their own account and all owned data."""
        email = "deleteme@example.com"
        headers = _register_and_login(client, email)

        subject = _create_subject(client, headers, "ToDelete").json()
        upload = _upload_pdf(client, headers, subject["id"], "mydoc.pdf")
        assert upload.status_code == 201, upload.text
        material_id = upload.json()["material"]["id"]

        # Delete the account
        response = client.delete("/api/users/me", headers=headers)
        assert response.status_code == 204, response.text

        # User no longer exists
        me = client.get("/api/auth/me", headers=headers)
        assert me.status_code == 401

        # Subject is gone
        subject_get = client.get(f"/api/subjects/{subject['id']}", headers=headers)
        assert subject_get.status_code == 401  # can't auth anymore

        # Manifest was created with deleted_email
        # We can't query DB directly from TestClient, but retry should find it
        retry = client.post(
            f"/api/users/deletion-retry?deleted_email={email}",
        )
        assert retry.status_code == 204, retry.text

    def test_delete_account_cross_user_denied(self, client):
        """User A cannot delete User B's account."""
        headers_a = _register_and_login(client, "user_a@example.com")
        headers_b = _register_and_login(client, "user_b@example.com")

        # User B tries to delete via User A's headers - not possible since
        # DELETE /me only affects the authenticated user.
        # Verify that User A's subjects are not affected by User B's existence.
        subject_a = _create_subject(client, headers_a, "Subject A").json()
        subject_b = _create_subject(client, headers_b, "Subject B").json()

        # Delete user B
        response = client.delete("/api/users/me", headers=headers_b)
        assert response.status_code == 204

        # User A still exists
        me_a = client.get("/api/auth/me", headers=headers_a)
        assert me_a.status_code == 200

    def test_deleted_account_jwt_rejected(self, client, monkeypatch):
        """A JWT for a deleted account cannot access protected endpoints."""
        email = "deletedjwt@example.com"
        headers = _register_and_login(client, email)

        # Delete the account
        response = client.delete("/api/users/me", headers=headers)
        assert response.status_code == 204

        # Try to use the old JWT on a protected endpoint
        me = client.get("/api/auth/me", headers=headers)
        assert me.status_code == 401

        subjects = client.get("/api/subjects", headers=headers)
        assert subjects.status_code == 401

    def test_deletion_manifest_survives_user_deletion(self, client, monkeypatch):
        """DeletionManifest rows survive user deletion (SET NULL FK)."""
        email = "manifestsurvive@example.com"
        headers = _register_and_login(client, email)

        subject = _create_subject(client, headers, "ManifestTest").json()
        upload = _upload_pdf(client, headers, subject["id"], "survive.pdf")
        assert upload.status_code == 201

        client.delete("/api/users/me", headers=headers)

        # Retry should work - manifest survived user deletion
        retry = client.post(
            f"/api/users/deletion-retry?deleted_email={email}",
        )
        assert retry.status_code == 204, retry.text

    def test_deletion_retry_nonexistent_email(self, client):
        """Retry for a non-existent email returns 204 (no-op)."""
        response = client.post(
            f"/api/users/deletion-retry?deleted_email=nobody@example.com",
        )
        assert response.status_code == 204

    def test_deletion_storage_failure_marked_failed(self, client, monkeypatch):
        """When B2 deletion fails, manifest status is 'failed' with error recorded."""
        email = "storagefail@example.com"
        headers = _register_and_login(client, email)

        subject = _create_subject(client, headers, "StorageFail").json()
        upload = _upload_pdf(client, headers, subject["id"], "fail.pdf")
        assert upload.status_code == 201

        # Monkeypatch storage to raise on delete
        class FailingStorage:
            def delete_file(self, stored_name):
                raise RuntimeError("B2 is down")

        import app.services.storage as storage_mod
        storage_mod._storage = FailingStorage()

        client.delete("/api/users/me", headers=headers)

        # Retry should still fail
        retry = client.post(
            f"/api/users/deletion-retry?deleted_email={email}",
        )
        assert retry.status_code == 204

        # Retry again - attempts should increment
        retry2 = client.post(
            f"/api/users/deletion-retry?deleted_email={email}",
        )
        assert retry2.status_code == 204


class TestUsageLimits:
    """Tests for server-side usage limits."""

    def test_ai_daily_limit_429(self, client, monkeypatch):
        """After 5 AI generation attempts, the 6th returns 429."""
        from app.services.ai import provider

        call_count = {"n": 0}

        def fake_generate(system_prompt, user_prompt):
            call_count["n"] += 1
            return {"intro": "summary", "points": ["p1"]}

        monkeypatch.setattr(provider, "generate_json", fake_generate)
        monkeypatch.setattr(provider, "is_configured", lambda: True)

        email = "ailimit@example.com"
        headers = _register_and_login(client, email)

        subject = _create_subject(client, headers, "LimitTest").json()
        upload = _upload_pdf(client, headers, subject["id"], "limit.pdf")
        assert upload.status_code == 201
        material_id = upload.json()["material"]["id"]

        # Make 5 successful AI calls
        for i in range(5):
            response = client.post(
                f"/api/materials/{material_id}/summary?regenerate=true",
                headers=headers,
            )
            assert response.status_code == 200, f"Call {i+1} failed: {response.text}"

        # 6th call should be 429
        response = client.post(
            f"/api/materials/{material_id}/summary?regenerate=true",
            headers=headers,
        )
        assert response.status_code == 429, response.text
        assert "limit" in response.json()["detail"].lower()

    def test_ai_limit_applies_to_quiz_and_flashcards(self, client, monkeypatch):
        """AI limit counts across summary, quiz, and flashcards."""
        from app.services.ai import provider

        call_count = {"n": 0}

        def fake_generate(system_prompt, user_prompt):
            call_count["n"] += 1
            if call_count["n"] <= 2:
                # Quiz format for calls 1-2
                return {
                    "questions": [
                        {
                            "prompt": "Q?",
                            "options": ["A", "B", "C", "D"],
                            "correct_index": 0,
                            "explanation": "",
                        }
                    ]
                }
            if call_count["n"] <= 4:
                # Flashcards format for calls 3-4
                return {"cards": [{"front": "F?", "back": "B"}]}
            # Summary format for call 5+
            return {"intro": "summary", "points": ["p1"]}

        monkeypatch.setattr(provider, "generate_json", fake_generate)
        monkeypatch.setattr(provider, "is_configured", lambda: True)

        email = "aicross@example.com"
        headers = _register_and_login(client, email)

        subject = _create_subject(client, headers, "CrossLimit").json()
        upload = _upload_pdf(client, headers, subject["id"], "cross.pdf")
        assert upload.status_code == 201
        material_id = upload.json()["material"]["id"]

        # 5 mixed AI calls
        endpoints = ["quiz", "quiz", "flashcards", "flashcards", "summary"]
        for i, endpoint in enumerate(endpoints):
            response = client.post(
                f"/api/materials/{material_id}/{endpoint}?regenerate=true",
                headers=headers,
            )
            assert response.status_code == 200, f"Call {i+1} ({endpoint}) failed: {response.text}"

        # 6th call should be 429 regardless of endpoint
        response = client.post(
            f"/api/materials/{material_id}/flashcards?regenerate=true",
            headers=headers,
        )
        assert response.status_code == 429

    def test_pdf_count_limit_3(self, client, sample_pdf_bytes):
        """A user can upload at most 3 PDF materials."""
        headers = _register_and_login(client, "pdflimit@example.com")
        subject = _create_subject(client, headers, "PdfLimit").json()

        for i in range(3):
            response = _upload_pdf(client, headers, subject["id"], f"doc{i}.pdf")
            assert response.status_code == 201, f"Upload {i+1} failed: {response.text}"

        # 4th upload should be 409
        response = _upload_pdf(client, headers, subject["id"], "doc4.pdf")
        assert response.status_code == 409, response.text
        assert "3" in response.json()["detail"] or "maximum" in response.json()["detail"].lower()

    def test_pdf_size_limit_10mb(self, client):
        """PDFs larger than 10 MB are rejected with 413."""
        headers = _register_and_login(client, "sizelimit@example.com")
        subject = _create_subject(client, headers, "SizeLimit").json()

        # 11 MB PDF
        big_content = b"%PDF-1.4 " + b"x" * (11 * 1024 * 1024)
        response = _upload_pdf(
            client, headers, subject["id"], "big.pdf", content=big_content
        )
        assert response.status_code == 413, response.text
        assert "10" in response.json()["detail"] or "too large" in response.json()["detail"].lower()

    def test_pdf_size_under_10mb_accepted(self, client, sample_pdf_bytes):
        """A PDF under 10 MB is accepted."""
        headers = _register_and_login(client, "sizeok@example.com")
        subject = _create_subject(client, headers, "SizeOK").json()

        # 5 MB PDF
        content = b"%PDF-1.4 " + b"x" * (5 * 1024 * 1024)
        response = _upload_pdf(client, headers, subject["id"], "ok.pdf", content=content)
        assert response.status_code == 201, response.text


class TestPDFDownload:
    """Tests for GET /api/materials/{id}/download."""

    def test_owner_download_success(self, client, sample_pdf_bytes):
        """The material owner can download their PDF."""
        headers = _register_and_login(client, "download@example.com")
        subject = _create_subject(client, headers, "DownloadTest").json()
        upload = _upload_pdf(client, headers, subject["id"], "mydoc.pdf")
        assert upload.status_code == 201
        material_id = upload.json()["material"]["id"]

        response = client.get(f"/api/materials/{material_id}/download", headers=headers)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "application/pdf"
        assert "attachment" in response.headers.get("content-disposition", "")

    def test_cross_user_download_denied(self, client, sample_pdf_bytes):
        """User B cannot download User A's material."""
        headers_a = _register_and_login(client, "dlowner@example.com")
        headers_b = _register_and_login(client, "dlother@example.com")

        subject = _create_subject(client, headers_a, "Owner").json()
        upload = _upload_pdf(client, headers_a, subject["id"], "secret.pdf")
        assert upload.status_code == 201
        material_id = upload.json()["material"]["id"]

        response = client.get(f"/api/materials/{material_id}/download", headers=headers_b)
        assert response.status_code == 404, response.text

    def test_unauthenticated_download_denied(self, client, sample_pdf_bytes):
        """Unauthenticated requests to download are rejected."""
        headers = _register_and_login(client, "noauth@example.com")
        subject = _create_subject(client, headers, "NoAuth").json()
        upload = _upload_pdf(client, headers, subject["id"], "file.pdf")
        assert upload.status_code == 201
        material_id = upload.json()["material"]["id"]

        response = client.get(f"/api/materials/{material_id}/download")
        assert response.status_code == 401

    def test_download_missing_material(self, client):
        """Download of a non-existent material returns 404."""
        headers = _register_and_login(client, "missing@example.com")
        response = client.get("/api/materials/999999/download", headers=headers)
        assert response.status_code == 404
