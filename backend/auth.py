"""Cognito JWT bearer authentication for the stateless cloud API."""

import re
import jwt
from jwt import PyJWKClient

OWNER_PATTERN = re.compile(r"[A-Za-z0-9._@|-]{1,255}")


class AuthError(Exception):
    """Raised when a request lacks valid authentication credentials."""


class CognitoAuth:
    """Verify Amazon Cognito RS256 ID or access JWTs using JWKS."""

    def __init__(self, region: str, user_pool_id: str, client_id: str, *, jwk_client=None):
        self.issuer = f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}"
        self.client_id = client_id
        self.jwk_client = jwk_client or PyJWKClient(f"{self.issuer}/.well-known/jwks.json")

    def authenticate(self, authorization_header: str | None) -> str:
        if not authorization_header:
            raise AuthError("sign_in_required")
        scheme, _, token = authorization_header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise AuthError("sign_in_required")
        try:
            signing_key = self.jwk_client.get_signing_key_from_jwt(token.strip())
            payload = jwt.decode(
                token.strip(),
                signing_key.key,
                algorithms=["RS256"],
                issuer=self.issuer,
                options={"verify_aud": False, "require": ["exp", "iss", "sub", "token_use"]},
            )
        except Exception as error:
            raise AuthError("sign_in_required") from error

        token_use = payload.get("token_use")
        if token_use == "id":
            if payload.get("aud") != self.client_id:
                raise AuthError("sign_in_required")
        elif token_use == "access":
            if payload.get("client_id") != self.client_id:
                raise AuthError("sign_in_required")
        else:
            raise AuthError("sign_in_required")

        subject = payload.get("sub", "")
        if not isinstance(subject, str) or not OWNER_PATTERN.fullmatch(subject):
            raise AuthError("sign_in_required")
        return subject


class DisabledAuth:
    """No-op verifier when Cognito auth is explicitly disabled."""

    def authenticate(self, authorization_header: str | None) -> str:
        return ""
