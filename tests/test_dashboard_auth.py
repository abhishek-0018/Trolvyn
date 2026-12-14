import base64
import hashlib
import io
import time
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from backend.dashboard_auth import DashboardAuth, SESSION

try:
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
except ImportError:
    jwt = None


class DashboardAuthTests(unittest.TestCase):
    def setUp(self):
        self.auth = DashboardAuth(lambda: {
            "site": "https://example.cloudfront.net",
            "issuer": "https://trolvyn.auth.ap-south-1.amazoncognito.com",
            "client_id": "dashboard-client",
        }, "local-test-secret")

    def test_pkce_callback_sets_a_signed_expiring_cookie(self):
        authorize, state_cookie = self.auth.login()
        query = parse_qs(urlsplit(authorize).query)
        self.assertEqual(query["redirect_uri"], ["https://example.cloudfront.net/auth/callback"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["scope"], ["openid email"])
        cookie_header = state_cookie.split(";", 1)[0]
        callback = urlencode({"state": query["state"][0], "code": "example-code"})
        response = MagicMock()
        response.__enter__.return_value = io.BytesIO(b'{"access_token":"example","expires_in":3600}')
        with patch("backend.dashboard_auth.urlopen", return_value=response) as oauth:
            session = self.auth.complete(cookie_header, callback)
        request = oauth.call_args.args[0]
        verifier = parse_qs(request.data.decode())["code_verifier"][0]
        digest = hashlib.sha256(verifier.encode()).digest()
        self.assertEqual(query["code_challenge"], [base64.urlsafe_b64encode(digest).decode().rstrip("=")])
        self.assertIn("Secure; HttpOnly; SameSite=Lax", session)
        self.assertIsNotNone(self.auth.session_expiry(session.split(";", 1)[0]))

    def test_wrong_state_and_missing_cookie_never_exchange_code(self):
        _, state_cookie = self.auth.login()
        with patch("backend.dashboard_auth.urlopen") as oauth:
            self.assertIsNone(self.auth.complete(state_cookie.split(";", 1)[0], "code=abc&state=wrong"))
            self.assertIsNone(self.auth.complete("", "code=abc&state=wrong"))
            oauth.assert_not_called()

    def test_rejects_expired_or_tampered_sessions(self):
        with patch("backend.dashboard_auth.time.time", return_value=1000):
            cookie = self.auth.cookie(SESSION, "valid", 60).split(";", 1)[0]
            self.assertIsNone(self.auth.session_expiry(cookie.replace("valid", "tampered")))
        with patch("backend.dashboard_auth.time.time", return_value=1061):
            self.assertIsNone(self.auth.session_expiry(cookie))

    @unittest.skipUnless(jwt, "Install PyJWT with cryptography for signed Cognito token tests")
    def test_admin_membership_requires_verified_id_token(self):
        issuer = "https://cognito-idp.ap-south-1.amazonaws.com/ap-south-1_fixture"
        self.auth.config.update(token_issuer=issuer, admin_group="trolvyn-admin")
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        signing_keys = MagicMock()
        signing_keys.get_signing_key_from_jwt.return_value.key = private.public_key()
        self.auth.signing_keys = signing_keys
        now = int(time.time())
        claims = {"iss": issuer, "aud": "dashboard-client", "iat": now, "exp": now + 3600,
                  "sub": "test-user", "token_use": "id", "cognito:groups": ["trolvyn-admin"]}
        token = jwt.encode(claims, private, algorithm="RS256")
        self.assertEqual(self.auth.admin_duration(token), 900)
        for update in ({"aud": "other"}, {"iss": "https://example.net"}, {"token_use": "access"},
                       {"cognito:groups": ["operator"]}, {"exp": now - 1}):
            self.assertEqual(self.auth.admin_duration(jwt.encode({**claims, **update}, private, algorithm="RS256")), 0)
        alternate = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.assertEqual(self.auth.admin_duration(jwt.encode(claims, alternate, algorithm="RS256")), 0)

        operator_token = jwt.encode({**claims, "cognito:groups": [], "email": "operator@example.test"}, private,
                                    algorithm="RS256")
        authorize, state_cookie = self.auth.login()
        callback = urlencode({"state": parse_qs(urlsplit(authorize).query)["state"][0], "code": "code"})
        response = MagicMock()
        response.__enter__.return_value = io.BytesIO(
            ('{"access_token":"access","expires_in":3600,"id_token":"' + operator_token + '"}').encode()
        )
        with patch("backend.dashboard_auth.urlopen", return_value=response):
            session = self.auth.complete(state_cookie.split(";", 1)[0], callback).split(";", 1)[0]
        self.assertFalse(self.auth.is_admin(session))
        self.assertEqual(self.auth.session_actor(session)["name"], "operator@example.test")
        self.assertEqual(self.auth.session_actor(session)["sub"], "test-user")
        self.assertIsNone(self.auth.session_actor(session[:-1] + ("a" if session[-1] != "a" else "b")))
