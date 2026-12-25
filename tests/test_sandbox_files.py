"""Agent files: a PDF is only served to the user it was made for."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.routes import sandbox
from app.routes.agent_actions import get_current_user_payload

FILE_ID = "0a1b2c3d-1111-4222-8333-444455556666"
PDF_URL = f"/api/v1/sandbox/artifacts/{FILE_ID}"


async def _not_in_sandbox(kind_path, item_id):
    raise HTTPException(status_code=404, detail="Artifact not found")


class SandboxFilesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "files" / "user-a").mkdir(parents=True)
        (root / "files" / "user-a" / f"{FILE_ID}.pdf").write_bytes(b"%PDF-a")
        (root / f"{FILE_ID}.png").write_bytes(b"png")
        for patcher in (
            patch.dict(os.environ, {"AGENT_FILES_DIR": str(root)}),
            patch.object(sandbox, "_proxy_binary", _not_in_sandbox),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def client(self, user_id=None):
        app = FastAPI()
        app.include_router(sandbox.router)
        if user_id:
            app.dependency_overrides[get_current_user_payload] = lambda: {"user_id": user_id}
        return TestClient(app)

    def test_owner_downloads_the_pdf(self):
        resp = self.client("user-a").get(PDF_URL)
        self.assertEqual((resp.status_code, resp.content), (200, b"%PDF-a"))
        self.assertEqual(resp.headers["content-type"], "application/pdf")
        self.assertEqual(resp.headers["content-disposition"], 'attachment; filename="aivory-0a1b2c3d.pdf"')

    def test_nobody_else_can(self):
        for other in ("user-b", "../files/user-a", "user-b/../user-a", "."):
            with self.subTest(other):
                self.assertEqual(self.client(other).get(PDF_URL).status_code, 404)

    def test_signed_out_is_refused(self):
        self.assertEqual(self.client().get(PDF_URL).status_code, 401)

    def test_a_file_id_must_be_a_uuid(self):
        self.assertEqual(self.client("user-a").get("/api/v1/sandbox/artifacts/passwd").status_code, 400)

    def test_local_thumbnail_is_served(self):
        resp = self.client("user-b").get(f"/api/v1/sandbox/thumbnails/{FILE_ID}")
        self.assertEqual((resp.status_code, resp.content), (200, b"png"))


if __name__ == "__main__":
    unittest.main()
