"""Cognito authorization-code sign-in for the default CloudFront hostname."""

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from functools import cached_property
from http.cookies import CookieError, SimpleCookie
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode
from urllib.request import Request, urlopen


STATE = "__Host-trolvyn-oauth"
SESSION = "__Host-trolvyn-session"

class CognitoMembers:
    def __init__(self, client, pool, admin_group):
        self.client = client
        self.pool = pool
        self.admin_group = admin_group
        self.active = {}

    def enabled(self, username):
        from botocore.exceptions import BotoCoreError, ClientError

        current = time.monotonic()
        cached = self.active.get(username)
        if cached and cached[0] > current:
            return cached[1]
        try:
            enabled = self.client.admin_get_user(UserPoolId=self.pool, Username=username)["Enabled"]
        except (BotoCoreError, ClientError):
            return False
        if len(self.active) >= 256:
            self.active.clear()
        self.active[username] = (current + 15, enabled)
        return enabled

    def list(self):
        admins = {
            user["Username"] for page in self.client.get_paginator("list_users_in_group").paginate(
                UserPoolId=self.pool, GroupName=self.admin_group)
            for user in page["Users"]
        }
        return [
            {"username": user["Username"], "enabled": user["Enabled"],
             "email": next((item["Value"] for item in user.get("Attributes", []) if item["Name"] == "email"), user["Username"]),
             "role": "Admin" if user["Username"] in admins else "Operator"}
            for page in self.client.get_paginator("list_users").paginate(UserPoolId=self.pool)
            for user in page["Users"]
        ]

    def add(self, email):
        if not isinstance(email, str) or len(email.strip()) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email.strip()):
            raise ValueError("Enter a valid email address")
        email = email.strip()
        password = "T9!" + secrets.token_urlsafe(20)
        self.client.admin_create_user(UserPoolId=self.pool, Username=email, MessageAction="SUPPRESS",
                                      TemporaryPassword=password, UserAttributes=[{"Name": "email", "Value": email}])
        return {"email": email, "temporary_password": password}

    def remove(self, username):
        if not isinstance(username, str) or not 1 <= len(username) <= 128:
            raise ValueError("Invalid member")
        for page in self.client.get_paginator("admin_list_groups_for_user").paginate(
                UserPoolId=self.pool, Username=username):
            if any(group["GroupName"] == self.admin_group for group in page["Groups"]):
                raise ValueError("Admin accounts are protected")
        member = self.client.admin_get_user(UserPoolId=self.pool, Username=username)
        self.client.admin_disable_user(UserPoolId=self.pool, Username=member["Username"])
        for item in member.get("UserAttributes", []):
            if item["Name"] == "sub":
                self.active[item["Value"]] = (time.monotonic() + 15, False)


class DashboardAuth:
    def __init__(self, load_config, origin_secret, active_user=None):
        self.load_config = load_config
        self.key = hmac.digest(origin_secret.encode(), b"trolvyn-dashboard-session", "sha256")
        self.active_user = active_user

    @cached_property
    def config(self):
        return self.load_config()

    def signature(self, name, contents):
        return hmac.digest(self.key, f"{name}:{contents}".encode(), "sha256").hex()

    def cookie(self, name, value, seconds):
        contents = f"{int(time.time()) + seconds}.{value}"
        return (f"{name}={contents}.{self.signature(name, contents)}; Path=/; Max-Age={seconds}; "
                "Secure; HttpOnly; SameSite=Lax")

    def read(self, header, name):
        try:
            cookie = SimpleCookie(header or "")
            value = cookie[name].value
            contents, signature = value.rsplit(".", 1)
            expires, payload = contents.split(".", 1)
            if hmac.compare_digest(signature.encode(), self.signature(name, contents).encode()):
                expiry = int(expires)
                if expiry > time.time():
                    return expiry, payload
        except (CookieError, KeyError, ValueError):
            pass
        return None

    def session_expiry(self, header):
        session = self.read(header, SESSION)
        if session and self.active_user:
            actor = self.session_actor(header)
            if not actor or not self.active_user(actor["sub"]):
                return None
        return session[0] if session else None

    def is_admin(self, header):
        session = self.read(header, SESSION)
        return bool(session and session[1].startswith("admin:"))

    def session_actor(self, header):
        session = self.read(header, SESSION)
        if not session:
            return None
        value = session[1].removeprefix("admin:")
        if not value.startswith("identity:"):
            return None
        try:
            actor = json.loads(base64.urlsafe_b64decode(value.removeprefix("identity:")))
            if all(isinstance(actor[key], str) and actor[key] for key in ("sub", "name")):
                return actor
        except (ValueError, KeyError, TypeError):
            pass
        return None

    @cached_property
    def signing_keys(self):
        from jwt import PyJWKClient

        return PyJWKClient(self.config["token_issuer"] + "/.well-known/jwks.json", timeout=3)

    def verified_identity(self, token):
        if not token or not self.config.get("token_issuer"):
            return None
        import jwt

        try:
            signing_key = self.signing_keys.get_signing_key_from_jwt(token)
            claims = jwt.decode(token, signing_key.key, algorithms=["RS256"],
                                audience=self.config["client_id"], issuer=self.config["token_issuer"],
                                options={"require": ["exp", "iat", "sub"]})
            if claims.get("token_use") == "id" and isinstance(claims["sub"], str) and claims["sub"]:
                return claims
        except (jwt.PyJWTError, ValueError, TypeError, TimeoutError, URLError):
            pass
        return None

    def _admin_duration(self, claims):
        groups = claims.get("cognito:groups", []) if claims else []
        group = self.config.get("admin_group")
        return max(0, min(900, int(claims["exp"] - time.time()))) if group and isinstance(groups, list) and group in groups else 0

    def admin_duration(self, token):
        return self._admin_duration(self.verified_identity(token))

    def identity_duration(self, claims):
        return max(0, min(3600, int(claims["exp"] - time.time())))

    def login(self):
        config = self.config
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(verifier.encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
        params = urlencode({
            "response_type": "code", "client_id": config["client_id"], "scope": "openid email",
            "redirect_uri": config["site"] + "/auth/callback", "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256",
        })
        return config["issuer"] + "/oauth2/authorize?" + params, self.cookie(STATE, f"{state}.{verifier}", 300)

    def complete(self, header, query):
        pending = self.read(header, STATE)
        if pending is None:
            return None
        expected, verifier = pending[1].split(".", 1)
        params = parse_qs(query)
        code, state = params.get("code", [""])[0], params.get("state", [""])[0]
        if not code or not hmac.compare_digest(state.encode(), expected.encode()):
            return None
        config = self.config
        body = urlencode({
            "grant_type": "authorization_code", "client_id": config["client_id"], "code": code,
            "redirect_uri": config["site"] + "/auth/callback", "code_verifier": verifier,
        }).encode()
        request = Request(config["issuer"] + "/oauth2/token", body, method="POST",
                          headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urlopen(request, timeout=5) as response:
                result = json.load(response)
            duration = min(3600, int(result["expires_in"]))
            if not result.get("access_token") or duration <= 0:
                return None
        except (URLError, TimeoutError, KeyError, TypeError, ValueError):
            return None
        return self.issue_session(self.verified_identity(result.get("id_token")), duration)

    def issue_session(self, identity, duration):
        admin_duration = self._admin_duration(identity)
        value = secrets.token_urlsafe(24)
        if identity:
            name = next((identity[key] for key in ("email", "cognito:username", "sub")
                         if isinstance(identity.get(key), str) and identity[key]), identity["sub"])
            actor = {"sub": identity["sub"], "name": name, "nonce": value}
            value = "identity:" + base64.urlsafe_b64encode(json.dumps(actor, separators=(",", ":")).encode()).decode()
        return self.cookie(SESSION, "admin:" + value if admin_duration else value,
                           min(duration, admin_duration) if admin_duration else duration)
