r"""Offline regressions for security stage 2. Never starts Telegram.

Run: .venv\Scripts\python.exe -m unittest test_security_stage2 -v
"""
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_temporary = tempfile.TemporaryDirectory(prefix="clonner-stage2-")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///" + (Path(_temporary.name) / "stage2.db").as_posix())
os.environ.setdefault("JWT_SECRET_KEY", "offline-regression-key-not-for-production")

from PIL import Image
import server

ROOT = Path(__file__).parent


class FakeRequest:
    def __init__(self, scheme="http", headers=None):
        self.url = type("U", (), {"scheme": scheme})()
        self.headers = headers or {}


class CookieSecureTests(unittest.TestCase):
    def test_auto_secure_follows_https(self):
        with patch.dict(os.environ, {"COOKIE_SECURE": "", "TRUST_PROXY_HEADERS": "false"}):
            self.assertFalse(server._cookie_secure(FakeRequest("http")))
            self.assertTrue(server._cookie_secure(FakeRequest("https")))
            # Forwarded header is ignored unless the proxy is trusted
            self.assertFalse(server._cookie_secure(FakeRequest("http", {"x-forwarded-proto": "https"})))
        with patch.dict(os.environ, {"COOKIE_SECURE": "", "TRUST_PROXY_HEADERS": "true"}):
            self.assertTrue(server._cookie_secure(FakeRequest("http", {"x-forwarded-proto": "https"})))

    def test_explicit_env_wins(self):
        with patch.dict(os.environ, {"COOKIE_SECURE": "true"}):
            self.assertTrue(server._cookie_secure(FakeRequest("http")))
        with patch.dict(os.environ, {"COOKIE_SECURE": "false"}):
            self.assertFalse(server._cookie_secure(FakeRequest("https")))

    def test_no_hardcoded_insecure_cookie_left(self):
        source = (ROOT / "server.py").read_text(encoding="utf-8")
        self.assertNotIn('os.getenv("COOKIE_SECURE", "false")', source)
        self.assertEqual(source.count("response.set_cookie("), 1)  # only inside _set_auth_cookie


class FrontendTokenTests(unittest.TestCase):
    def test_frontend_never_stores_or_sends_jwt(self):
        offenders = []
        for path in list(ROOT.glob("*.tsx")) + list((ROOT / "services").glob("*.ts")) + list((ROOT / "pages").rglob("*.tsx")) + list((ROOT / "components").rglob("*.tsx")):
            text = path.read_text(encoding="utf-8")
            if re.search(r"setItem\(\s*['\"]auth_token", text) or "Bearer" in text or "getItem('auth_token')" in text:
                offenders.append(path.name)
        self.assertEqual(offenders, [])


class DockerTests(unittest.TestCase):
    def test_ports_bound_to_localhost(self):
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        ports = re.findall(r'^\s*-\s*"([^"]+)"', compose.split("ports:")[1].split("env_file")[0], re.M)
        self.assertTrue(ports)
        self.assertTrue(all(p.startswith("127.0.0.1:") for p in ports), ports)


class DedupScopeTests(unittest.TestCase):
    def setUp(self):
        server.PUBLISHED_IMAGE_HASHES.clear()
        self.image = os.path.join(_temporary.name, "photo.jpg")
        Image.new("RGB", (128, 128), (200, 30, 30)).save(self.image, "JPEG")

    def tearDown(self):
        server.PUBLISHED_IMAGE_HASHES.clear()

    def test_image_duplicate_only_within_same_scope(self):
        server.register_image_hash(self.image, key="k", scope="user-a|@shop")
        self.assertTrue(server.is_visual_duplicate(self.image, scope="user-a|@shop"))
        self.assertFalse(server.is_visual_duplicate(self.image, scope="user-b|@shop"))
        self.assertFalse(server.is_visual_duplicate(self.image, scope="user-a|@other"))

    def test_post_keys_are_scoped_in_batch_send(self):
        source = (ROOT / "server.py").read_text(encoding="utf-8")
        self.assertIn('dedup_scope = f"{current_user.id}|{clean_dest}"', source)
        self.assertIn('msg_key = f"{dedup_scope}|', source)
        self.assertIn('text_hash = f"{dedup_scope}|', source)


if __name__ == "__main__":
    unittest.main()
