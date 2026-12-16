import re
from datetime import UTC, datetime, timedelta
from typing import TypeVar

import httpx2
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationInfo, field_validator
from pydantic import ValidationError as PydanticValidationError

from whitson_pvt_sdk._trust import InsecureUrlError, SecureUrl
from whitson_pvt_sdk.credentials import StoredLogin, host_name, origin, same_issuer, same_origin
from whitson_pvt_sdk.errors import APIError, ConfigurationError, LoginError, NoResponseError

HTTP_TIMEOUT_SECONDS = 30.0

_Model = TypeVar("_Model", bound=BaseModel)


# Path segments of RFC 3986 characters, none empty, "." or "..", with no percent-encoding.
_RESULT_PATH = r"(?:/(?!\.\.?(?:/|$))[A-Za-z0-9\-._~!$&'()*+,;=:@]+)*"


# Not the generated AuthConfig: the issuer must pass SecureUrl before login trusts the
# deployment, scopes stay str so a scope added on the server does not break login, and
# login_result_url is kept only as the exact origin of the URL the config was fetched from (the
# deployment, which host_trust already held to https, http only on this machine) followed by
# _RESULT_PATH, so a deployment cannot send the browser to another site.
class AuthConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    issuer: SecureUrl
    client_id: str
    audience: str
    scopes: tuple[str, ...]
    connection: str | None = None
    login_result_url: str | None = None

    @field_validator("login_result_url", mode="plain")
    @classmethod
    def _on_the_deployment(cls, value: object, info: ValidationInfo) -> str | None:
        match value, info.context:
            case str() as url, {"url": str(fetched)} if re.fullmatch(
                re.escape(origin(fetched)) + _RESULT_PATH, url
            ):
                return url
            case _:
                return None


class ProviderMetadata(BaseModel):
    model_config = ConfigDict(frozen=True)

    issuer: str
    authorization_endpoint: SecureUrl
    token_endpoint: SecureUrl
    device_authorization_endpoint: SecureUrl | None = None
    revocation_endpoint: SecureUrl | None = None


class TokenResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    token_type: str
    access_token: SecretStr
    refresh_token: SecretStr | None = None
    expires_in: int = Field(gt=0)
    scope: str | None = None

    @field_validator("token_type")
    @classmethod
    def _bearer(cls, value: str) -> str:
        if value.lower() != "bearer":
            raise ValueError("token_type must be Bearer")
        return value

    def expires_at(self) -> datetime:
        return datetime.now(UTC) + timedelta(seconds=self.expires_in)

    def granted(self, requested: tuple[str, ...]) -> tuple[str, ...]:
        if self.scope is None:
            return requested
        issued = self.scope.split()
        return tuple(scope for scope in requested if scope in issued)


class OAuthError(BaseModel):
    model_config = ConfigDict(frozen=True)

    error: str
    error_description: str | None = None

    def describe(self) -> str:
        if self.error_description:
            return f"{self.error}: {self.error_description}"
        return self.error


class DeviceAuthorization(BaseModel):
    model_config = ConfigDict(frozen=True)

    device_code: SecretStr
    user_code: str
    verification_uri: SecureUrl
    verification_uri_complete: SecureUrl | None = None
    expires_in: int = Field(gt=0)
    interval: int = Field(default=5, gt=0)


def oauth_client() -> httpx2.Client:
    # A 3xx must not replace the deployment's /auth/config (issuer, client) with another origin's.
    return httpx2.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=False)


def fetch_auth_config(http: httpx2.Client, base_url: str) -> AuthConfig:
    url = f"{base_url}/external/v2/auth/config"
    response = _send(http, "GET", url)
    if response.status_code == 404:
        raise ConfigurationError(f"Command-line login is not enabled on {base_url}.")
    return _parse_response(AuthConfig, response, url)


def discover(http: httpx2.Client, issuer: str) -> ProviderMetadata:
    url = f"{issuer.rstrip('/')}/.well-known/openid-configuration"
    metadata = _parse_response(ProviderMetadata, _send(http, "GET", url), url)
    if not same_issuer(metadata.issuer, issuer):
        raise LoginError(f"{url} describes the issuer {metadata.issuer}, not {issuer}.")
    if not same_origin(metadata.authorization_endpoint, issuer):
        raise LoginError(
            f"{url} sends the browser to {host_name(metadata.authorization_endpoint)}, "
            f"not to the login server {host_name(issuer)}; refusing to log in."
        )
    return metadata


def post_oauth(
    http: httpx2.Client, url: str, form: dict[str, str], model: type[_Model]
) -> _Model | OAuthError:
    response = _send(http, "POST", url, data=form)
    if response.is_client_error:
        return _parse_oauth_error(response, url)
    return _parse_response(model, response, url)


def _parse_oauth_error(response: httpx2.Response, url: str) -> OAuthError:
    try:
        return OAuthError.model_validate_json(response.content)
    except PydanticValidationError:
        raise APIError(
            f"{url} answered HTTP {response.status_code} without an OAuth error",
            response.status_code,
        ) from None


def revoke_refresh_token(http: httpx2.Client, endpoint: str, login: StoredLogin) -> bool:
    response = _send(
        http,
        "POST",
        endpoint,
        data={
            "token": login.refresh_token.get_secret_value(),
            "token_type_hint": "refresh_token",
            "client_id": login.client_id,
        },
    )
    return response.is_success


def _send(
    http: httpx2.Client, method: str, url: str, *, data: dict[str, str] | None = None
) -> httpx2.Response:
    try:
        return http.request(method, url, data=data, headers={"Accept": "application/json"})
    except httpx2.TransportError as exc:
        raise NoResponseError(f"Could not reach {host_name(url)}: {exc}") from exc


def _parse_response(model: type[_Model], response: httpx2.Response, url: str) -> _Model:
    if not response.is_success:
        raise APIError(f"{url} answered HTTP {response.status_code}", response.status_code)
    try:
        return model.model_validate_json(response.content, context={"url": url})
    except PydanticValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)
        problems = "; ".join(
            f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in errors
        )
        message = f"{url} returned a response this SDK cannot use ({problems})."
        if any(isinstance(error.get("ctx", {}).get("error"), InsecureUrlError) for error in errors):
            raise LoginError(message) from None
        raise APIError(message, response.status_code) from None
