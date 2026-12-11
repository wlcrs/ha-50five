"""GraphQL API client for 50five charging stations using gql with strong typing."""

from __future__ import annotations

import asyncio
import base64
import binascii
import calendar
import json
import logging
import math
import ssl
import uuid
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

import aiohttp
from gql import Client, gql
from gql.graphql_request import GraphQLRequest
from gql.transport.aiohttp import (
    AIOHTTPTransport,
    TransportClosed,
    TransportConnectionFailed,
    close_files,
)
from gql.transport.exceptions import (
    TransportError,
    TransportQueryError,
    TransportServerError,
)
from graphql import get_operation_ast, print_ast
from pydantic import BaseModel

from .const import DEFAULT_BASE_URL, DEFAULT_VAT_MULTIPLIER, VAT_MULTIPLIERS
from .exceptions import (
    FiftyFiveApiError,
    FiftyFiveAuthError,
    FiftyFiveConnectionError,
    FiftyFiveError,
)
from .models import (
    ActiveTransaction,
    ChargeCard,
    ChargeStation,
    CompletedTransaction,
    GetChargeStationByIdResponse,
    GetCustomerByIdResponse,
    GetCustomerChargeCardsResponse,
    GetCustomerChargeStationsResponse,
    GetReimbursementTariffRangeResponse,
    GetTransactionResponse,
    TransactionCollection,
    GetTransactionsResponse,
    HardResetResponse,
    LmsActiveTransactionResponse,
    LoginMutationResponse,
    ResetParametersCacheResponse,
    SoftResetResponse,
    StartTransactionResponse,
    StopTransactionResponse,
    TariffRange,
    UnlockConnectorResponse,
    UpdateHccTariffResponse,
)
from .redact import censor

_LOGGER = logging.getLogger(__name__)
_ResponseT = TypeVar("_ResponseT", bound=BaseModel)


def _create_ssl_context() -> ssl.SSLContext:
    """Create SSL context configured for 50five API compatibility."""
    context = ssl.create_default_context()
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    context.set_ecdh_curve("secp384r1")
    return context


_DEFAULT_SSL_CONTEXT = _create_ssl_context()


def _extract_jwt_claims(token: str) -> dict[str, Any]:
    """Extract claims payload dictionary from JWT token."""
    try:
        parts = token.split(".")
        if len(parts) >= 2:
            payload_b64 = parts[1]
            padded = payload_b64 + "=" * (-len(payload_b64) % 4)
            data = json.loads(base64.urlsafe_b64decode(padded.encode()))
            if isinstance(data, dict):
                return data
    except (ValueError, TypeError, binascii.Error) as err:
        _LOGGER.debug("Failed to extract JWT claims: %s", err)
    return {}


def _extract_customer_id_from_jwt(token: str) -> str | None:
    """Extract customerId from JWT token payload."""
    claims = _extract_jwt_claims(token)
    return claims.get("external_api", {}).get("customerId") or claims.get("id")


def _query_text(document: Any) -> str:
    """Return the raw GraphQL query/mutation text for logging."""
    doc = getattr(document, "document", document)
    try:
        return print_ast(doc)
    except (TypeError, ValueError, AttributeError):
        return str(document)


def _operation_name(document: Any) -> str | None:
    """Return a GraphQL document's operation name, if it has one."""
    doc = getattr(document, "document", document)
    operation = get_operation_ast(doc)
    if operation is None or operation.name is None:
        return None
    return operation.name.value


def _as_utc(dt: datetime) -> datetime:
    """Return a timezone-aware UTC datetime."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _shift_months(dt: datetime, delta_months: int) -> datetime:
    """Shift a datetime by ``delta_months`` calendar months, clamping the day."""
    total_months = dt.year * 12 + (dt.month - 1) + delta_months
    year, zero_based_month = divmod(total_months, 12)
    month = zero_based_month + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def subtract_one_month(dt: datetime) -> datetime:
    """Return ``dt`` shifted back by one calendar month."""
    return _shift_months(dt, -1)


def add_one_month(dt: datetime) -> datetime:
    """Return ``dt`` shifted forward by one calendar month."""
    return _shift_months(dt, 1)


# GraphQL Documents parsed as AST via gql DSL
LOGIN_MUTATION = gql("""
mutation LoginFiftyFive($email: String!, $password: String!) {
  loginFiftyFive(email: $email, password: $password) {
    ...JwtToken
  }
}

fragment JwtToken on JwtToken {
  accessToken: access_token
  expiresIn: expires_in
  tokenType: token_type
}
""")

GET_CUSTOMER_BY_ID_QUERY = gql("""
query GetCustomerById($getCustomerByIdId: ID!) {
  getCustomerById(id: $getCustomerByIdId) {
    id
    providerCategory
  }
}
""")

GET_CUSTOMER_CHARGE_CARDS_QUERY = gql("""
query GetCustomerChargecards($getCustomerByIdId: ID!) {
  getCustomerById(id: $getCustomerByIdId) {
    id
    cards {
      ...Card
    }
  }
}

fragment Card on Card {
  id
  externalId
  internalId
  contractId
  roaming
  state
  type
  roamingHomeChargingEnabled
  roamingHubStatus
  cardProvider {
    name
  }
  customer {
    id
  }
  transactionCustomer {
    id
  }
}
""")

GET_CUSTOMER_CHARGE_STATIONS_QUERY = gql("""
query GetCustomerChargeStations {
  getCustomerChargeStations {
    ...ChargeStation
  }
}

fragment ChargeStation on ChargeStation {
    id
    commId
    name
    channels {
      id
      evseId
      channelNo
      globalStatus
      lastStatusChangeDate
    }
    location {
      countryDetails {
        code
        currency {
          code
        }
      }
    }
    manufacturerType {
      model
      vendor
    }
    subscriptions {
      id
      startDate
      endDate
      product {
        id
        name
      }
    }
    chargeGroup {
      tariffVat {
        energy
      }
      anonymousTariffVat {
        energy
        flat
        time
      }
    }
        accessOptions {
            authorizationMode
            accessType
            publishedOnMap
        }
        homeChargingCompensation {
            hccEnabled
            hccTariff
        }
}
""")

GET_CHARGE_STATION_DETAILS_QUERY = gql("""
query GetChargeStationDetails($getChargeStationByIdId: ID!) {
  getChargeStationById(id: $getChargeStationByIdId) {
    ...ChargeStationDetails
  }
}

fragment ChargeStationDetails on ChargeStation {
  id
  name
  location {
    address
    postalCode
    city
    countryDetails {
      localName
    }
  }
}
""")

GET_CHARGE_STATION_TRANSACTIONS_QUERY = gql("""
query GetChargingHistory($getTransactionsFilters: TransactionFilter, $sort: TransactionSort) {
  getTransactions(filters: $getTransactionsFilters, sort: $sort) {
    hasNext
    items {
      id
      status
      globalStatus
      type
      startDate
      lastUpdateDate
      totalDuration
      totalEnergy
      totalIdleTime
      homeCharging
      cardSnapshot {
        externalId
        internalId
        contractId
        type
      }
      locationSnapshot {
        chargeStationName
        evse {
          id
        }
      }
      transactionPrices {
        totalCost
        type
        vatPercentage
        currency {
          code
        }
      }
    }
  }
}
""")

LMS_ACTIVE_TRANSACTION_QUERY = gql("""
query LmsActiveTransaction {
  lmsActiveTransaction {
    ...ActiveTransaction
  }
}

fragment ActiveTransaction on Transaction {
    transactionId
    updateDate
    address
    zipCode
    city
    energyDelivered
    startDate
    countryCode
    currency
    totalAmount
    vat
    durationCharging
    priceElements {
      type
      price
    }
    tariffId
    channelId
    channelVisibleId
    evseId
    loyaltyCardIdentifier
}
""")

GET_TRANSACTION_BY_ID_QUERY = gql("""
query GetTransactionById($id: ID!) {
  getTransaction(id: $id) {
    id
    status
    globalStatus
    type
    startDate
    lastUpdateDate
    totalDuration
    totalEnergy
    totalIdleTime
    homeCharging
    cardSnapshot {
      externalId
      internalId
      contractId
      type
    }
    locationSnapshot {
      chargeStationName
      evse {
        id
      }
    }
    transactionPrices {
      totalCost
      type
      vatPercentage
      currency {
        code
      }
    }
  }
}
""")

START_TRANSACTION_MUTATION = gql("""
mutation StartTransaction($chargeStationId: ID!, $channelId: ID!, $card: String) {
  startTransaction(
    chargeStationId: $chargeStationId
    channelId: $channelId
    card: $card
  )
}
""")

STOP_TRANSACTION_MUTATION = gql("""
mutation StopTransaction($chargeStationId: ID!, $channelId: ID!) {
  stopTransaction(chargeStationId: $chargeStationId, channelId: $channelId)
}
""")

UNLOCK_CONNECTOR_MUTATION = gql("""
mutation UnlockConnector($chargeStationId: ID!, $channelId: ID!) {
  unlockConnector(chargeStationId: $chargeStationId, channelId: $channelId)
}
""")

SOFT_RESET_MUTATION = gql("""
mutation SoftReset($chargeStationId: ID!) {
  softReset(chargeStationId: $chargeStationId)
}
""")

HARD_RESET_MUTATION = gql("""
mutation HardReset($chargeStationId: ID!) {
  hardReset(chargeStationId: $chargeStationId)
}
""")

RESET_CACHE_MUTATION = gql("""
mutation resetChargeStationParametersCache($chargeStationId: ID!) {
  resetChargeStationParametersCache(chargeStationId: $chargeStationId)
}
""")

UPDATE_HCC_TARIFF_MUTATION = gql("""
mutation UpdateHccTariff(
  $tariff: Float!
  $chargeStationId: ID!
  $customerId: ID
) {
  updateHccTariff(
    tariff: $tariff
    chargeStationId: $chargeStationId
    customerId: $customerId
  )
}
""")

GET_CHARGE_STATION_HCC_QUERY = gql("""
query GetChargeStationHcc($chargeStationId: ID!) {
  getChargeStationById(id: $chargeStationId) {
    id
    homeChargingCompensation {
      hccTariff
    }
  }
}
""")

GET_REIMBURSEMENT_TARIFF_RANGE_QUERY = gql("""
query ReimbursementTariffRange {
  reimbursementTariffRange {
    min
    max
  }
}
""")


class HomeAssistantAIOHTTPTransport(AIOHTTPTransport):
    """AIOHTTPTransport that uses Home Assistant's shared ClientSession safely without closing it."""

    def __init__(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: int | None = None,
        shared_session: aiohttp.ClientSession | None = None,
        ssl: ssl.SSLContext | bool = True,
    ) -> None:
        """Initialize transport."""
        super().__init__(url=url, headers=headers, ssl=ssl, timeout=timeout)
        self._shared_session = shared_session
        self._connect_count = 0

    async def connect(self) -> None:
        """Connect by attaching the shared session without reopening."""
        if self._shared_session is not None:
            self._connect_count += 1
            self.session = self._shared_session
        else:
            await super().connect()

    async def close(self) -> None:
        """Close by detaching without closing the shared Home Assistant session."""
        if self._shared_session is not None:
            self._connect_count = max(0, self._connect_count - 1)
            if self._connect_count == 0:
                self.session = None
        else:
            await super().close()

    async def execute(
        self,
        request: Any,
        *,
        extra_args: dict[str, Any] | None = None,
        upload_files: bool = False,
    ) -> Any:
        """Execute a request with transport headers on the shared session."""
        if self._shared_session is None:
            return await super().execute(
                request,
                extra_args=extra_args,
                upload_files=upload_files,
            )

        if self.session is None:
            raise TransportClosed("Transport is not connected")

        request_args = self._prepare_request(request, extra_args, upload_files)
        request_args["headers"] = self.headers
        if self.timeout is not None and "timeout" not in request_args:
            request_args["timeout"] = aiohttp.ClientTimeout(total=self.timeout)

        try:
            async with self.session.post(
                self.url, ssl=self.ssl, **request_args
            ) as response:
                return await self._prepare_result(response)
        except TransportError:
            raise
        except Exception as err:
            raise TransportConnectionFailed(str(err)) from err
        finally:
            if upload_files:
                close_files(list(self.files.values()))

    def _prepare_request(
        self,
        request: Any,
        extra_args: dict[str, Any] | None = None,
        upload_files: bool = False,
    ) -> dict[str, Any]:
        """Serialize named operations and empty variables like Apollo HttpLink."""
        request_args = super()._prepare_request(request, extra_args, upload_files)
        payload = request_args.get("json")
        if isinstance(request, GraphQLRequest) and isinstance(payload, dict):
            operation_name = request.operation_name or _operation_name(
                request.document
            )
            if operation_name:
                payload["operationName"] = operation_name
            payload.setdefault("variables", request.variable_values or {})
        return request_args


class FiftyFiveApiClient:
    """Strongly typed GraphQL API client for 50five using gql."""

    def __init__(
        self,
        username: str,
        password: str,
        session: aiohttp.ClientSession | None = None,
        device_id: str | None = None,
        customer_id: str | None = None,
        access_token: str | None = None,
        token_expires_at: datetime | str | None = None,
        on_token_refreshed: (
            Callable[[str, str, str | None], Coroutine[Any, Any, None] | None] | None
        ) = None,
        base_url: str = DEFAULT_BASE_URL,
    ) -> None:
        """Initialize the API client."""
        self.base_url = base_url.rstrip("/") if base_url else DEFAULT_BASE_URL
        self.username = username
        self.password = password
        self.session = session
        self.device_id = device_id or str(uuid.uuid4())
        self.customer_id = customer_id
        self._access_token: str | None = access_token
        self._token_expires_at: datetime | None = None
        self._on_token_refreshed = on_token_refreshed

        if isinstance(token_expires_at, str):
            try:
                self._token_expires_at = datetime.fromisoformat(token_expires_at)
            except ValueError:
                pass
        elif isinstance(token_expires_at, datetime):
            self._token_expires_at = token_expires_at

        # If token was supplied but no explicit expires_at, parse claims
        if self._access_token and self._token_expires_at is None:
            claims = _extract_jwt_claims(self._access_token)
            exp = claims.get("exp")
            if exp:
                self._token_expires_at = datetime.fromtimestamp(exp, tz=UTC)
            if not self.customer_id:
                self.customer_id = claims.get("external_api", {}).get(
                    "customerId"
                ) or claims.get("id")

        self._vat_multiplier: float | None = None
        self.provider_category: str | None = None
        self._auth_lock = asyncio.Lock()
        self._ssl_context = _DEFAULT_SSL_CONTEXT
        self._client: Client | None = None
        self._rebuild_client()

    @property
    def access_token(self) -> str | None:
        """Return current access token."""
        return self._access_token

    @property
    def token_expires_at(self) -> datetime | None:
        """Return token expiration timestamp."""
        return self._token_expires_at

    @property
    def is_authenticated(self) -> bool:
        """Return if client currently has an active, non-expired access token."""
        return bool(self._access_token and not self.is_token_expired())

    def is_token_expired(self, buffer_seconds: int = 60) -> bool:
        """Check if access token is expired or close to expiring."""
        if not self._access_token:
            return True
        if self._token_expires_at is not None:
            now = datetime.now(UTC)
            return now + timedelta(seconds=buffer_seconds) >= self._token_expires_at

        claims = _extract_jwt_claims(self._access_token)
        exp = claims.get("exp")
        if exp:
            self._token_expires_at = datetime.fromtimestamp(exp, tz=UTC)
            now = datetime.now(UTC)
            return now + timedelta(seconds=buffer_seconds) >= self._token_expires_at

        return False

    def _get_headers(self, *, authenticated: bool = True) -> dict[str, str]:
        """Construct mobile app emulation headers."""
        headers = {
            "User-Agent": "okhttp/4.9.2",
            "accept": "*/*",
            "content-type": "application/json",
            "apollographql-client-name": "com.plugz.app50five",
            "apollographql-client-version": "1.0.0",
            "plugz-application-id": self.device_id,
        }
        if authenticated and self._access_token:
            headers["authorization"] = f"Bearer {self._access_token}"
        return headers

    def _rebuild_client(self) -> None:
        """Reconstruct the gql client with updated headers."""
        transport = HomeAssistantAIOHTTPTransport(
            url=self.base_url,
            headers=self._get_headers(),
            timeout=30,
            shared_session=self.session,
            ssl=self._ssl_context,
        )
        self._client = Client(transport=transport, fetch_schema_from_transport=False)

    async def authenticate(
        self, *, force: bool = False, failed_token: str | None = None
    ) -> bool:
        """Authenticate with the GraphQL API and acquire JWT access token."""
        async with self._auth_lock:
            # Check if another concurrent task refreshed the token while we waited
            if (
                self._access_token
                and not self.is_token_expired()
                and (
                    not force
                    or (failed_token is not None and self._access_token != failed_token)
                )
            ):
                return True
            if force:
                self._access_token = None
                self._token_expires_at = None

            _LOGGER.debug(
                "Authenticating user %s against %s (device_id: %s)",
                self.username,
                self.base_url,
                self.device_id,
            )

            login_headers = self._get_headers(authenticated=False)

            login_transport = HomeAssistantAIOHTTPTransport(
                url=self.base_url,
                headers=login_headers,
                timeout=20,
                shared_session=self.session,
                ssl=self._ssl_context,
            )
            login_client = Client(
                transport=login_transport, fetch_schema_from_transport=False
            )

            login_variables = {"email": self.username, "password": self.password}
            if _LOGGER.isEnabledFor(logging.DEBUG):
                _LOGGER.debug(
                    "GraphQL request:\n%s\nVariables: %s",
                    _query_text(LOGIN_MUTATION),
                    censor(login_variables),
                )

            try:
                raw_result = await login_client.execute_async(
                    GraphQLRequest(
                        LOGIN_MUTATION,
                        variable_values=login_variables,
                        operation_name=_operation_name(LOGIN_MUTATION),
                    )
                )
                result = LoginMutationResponse.model_validate(raw_result)
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    _LOGGER.debug(
                        "GraphQL response: %s",
                        censor(raw_result, response_model=LoginMutationResponse),
                    )
                login_result = result.login_fifty_five
                if not login_result:
                    raise FiftyFiveAuthError("Invalid username or password")

                if not login_result.access_token:
                    raise FiftyFiveAuthError("Login response missing access token")

                self._access_token = login_result.access_token
                claims = _extract_jwt_claims(self._access_token)
                exp = claims.get("exp")
                if exp:
                    self._token_expires_at = datetime.fromtimestamp(exp, tz=UTC)
                elif login_result.expires_in:
                    self._token_expires_at = datetime.now(UTC) + timedelta(
                        seconds=login_result.expires_in
                    )
                else:
                    self._token_expires_at = datetime.now(UTC) + timedelta(hours=24)

                if not self.customer_id:
                    self.customer_id = claims.get("external_api", {}).get(
                        "customerId"
                    ) or claims.get("id")

                self._vat_multiplier = None
                self._rebuild_client()
                _LOGGER.info("Successfully authenticated with 50five GraphQL API")

                if self._on_token_refreshed:
                    try:
                        res = self._on_token_refreshed(
                            self._access_token,
                            self._token_expires_at.isoformat(),
                            self.customer_id,
                        )
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception as cb_err:  # noqa: BLE001
                        _LOGGER.debug(
                            "Error invoking token refresh callback: %s", cb_err
                        )

                return True

            except (FiftyFiveAuthError, FiftyFiveConnectionError):
                raise
            except (TransportServerError, TransportError) as err:
                err_str = str(err).lower()
                if any(
                    k in err_str
                    for k in (
                        "unauthenticated",
                        "unauthorized",
                        "invalid credentials",
                        "invalid username",
                        "invalid password",
                        "401",
                        "400",
                    )
                ):
                    raise FiftyFiveAuthError(f"Authentication failed: {err}") from err

                _LOGGER.error("Authentication transport error: %s", err)
                raise FiftyFiveConnectionError(
                    f"Cannot connect to 50five endpoint: {err}"
                ) from err
            except (aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.error("Authentication connection error: %s", err)
                raise FiftyFiveConnectionError(
                    f"Cannot connect to 50five endpoint: {err}"
                ) from err
            except Exception as err:
                err_str = str(err).lower()
                if any(
                    k in err_str
                    for k in (
                        "unauthenticated",
                        "unauthorized",
                        "invalid credentials",
                        "invalid username",
                        "invalid password",
                        "401",
                    )
                ):
                    raise FiftyFiveAuthError(f"Authentication failed: {err}") from err
                _LOGGER.exception("Authentication request error")
                raise FiftyFiveApiError(f"Authentication failed: {err}") from err

    async def get_vat_multiplier(self) -> float:
        """Retrieve VAT multiplier based on customer providerCategory (matching mobile app)."""
        if self._vat_multiplier is not None:
            return self._vat_multiplier

        if not self.customer_id and self._access_token:
            self.customer_id = _extract_customer_id_from_jwt(self._access_token)

        if self.customer_id:
            try:
                response = await self._execute_query(
                    GET_CUSTOMER_BY_ID_QUERY,
                    {"getCustomerByIdId": str(self.customer_id)},
                    response_model=GetCustomerByIdResponse,
                )
                customer = response.get_customer_by_id
                category = (
                    customer.provider_category.strip()
                    if customer and customer.provider_category
                    else None
                )
                self.provider_category = category
                if category:
                    self._vat_multiplier = VAT_MULTIPLIERS.get(
                        category, DEFAULT_VAT_MULTIPLIER
                    )
                    _LOGGER.debug(
                        "Resolved customer providerCategory %s to VAT multiplier %s",
                        category,
                        self._vat_multiplier,
                    )
                    return self._vat_multiplier
                self._vat_multiplier = DEFAULT_VAT_MULTIPLIER
                return self._vat_multiplier
            except FiftyFiveError as err:
                _LOGGER.warning(
                    "Could not fetch customer providerCategory for VAT calculation: %s",
                    err,
                )
                return DEFAULT_VAT_MULTIPLIER
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Unexpected error fetching customer providerCategory: %s", err
                )
                return DEFAULT_VAT_MULTIPLIER

        self._vat_multiplier = DEFAULT_VAT_MULTIPLIER
        return self._vat_multiplier

    async def _execute_query(
        self,
        document: Any,
        variables: dict[str, Any] | None = None,
        _retry_count: int = 0,
        *,
        response_model: type[_ResponseT],
    ) -> _ResponseT:
        """Execute a GraphQL query/mutation with automatic proactive token refresh."""
        if not self._access_token or self.is_token_expired():
            _LOGGER.debug("Access token missing or expired, acquiring fresh token...")
            if not await self.authenticate():
                raise FiftyFiveAuthError("Authentication failed")

        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "GraphQL request:\n%s\nVariables: %s",
                _query_text(document),
                censor(variables or {}),
            )

        used_token = self._access_token
        try:
            raw_result = await self._client.execute_async(
                GraphQLRequest(
                    document,
                    variable_values=variables or {},
                    operation_name=_operation_name(document),
                )
            )
            result = response_model.model_validate(raw_result)
            if _LOGGER.isEnabledFor(logging.DEBUG):
                _LOGGER.debug(
                    "GraphQL response: %s",
                    censor(raw_result, response_model=response_model),
                )
            return result
        except (TransportServerError, TransportError, Exception) as err:
            err_str = str(err).lower()
            if (
                "401" in err_str
                or "unauthenticated" in err_str
                or "unauthorized" in err_str
            ) and _retry_count < 1:
                _LOGGER.warning(
                    "Access token rejected by backend, re-authenticating and retrying..."
                )
                if await self.authenticate(force=True, failed_token=used_token):
                    return await self._execute_query(
                        document,
                        variables,
                        _retry_count + 1,
                        response_model=response_model,
                    )
                raise FiftyFiveAuthError(
                    "Re-authentication failed after token expiry"
                ) from err

            if isinstance(err, TransportQueryError):
                raise FiftyFiveApiError(f"GraphQL execution error: {err}") from err

            if isinstance(err, (aiohttp.ClientConnectorError, TransportError)):
                raise FiftyFiveConnectionError(
                    f"Cannot connect to 50five API: {err}"
                ) from err

            raise FiftyFiveApiError(f"GraphQL execution error: {err}") from err

    async def get_customer_charge_stations(self) -> list[ChargeStation]:
        """Retrieve customer charge stations."""
        response = await self._execute_query(
            GET_CUSTOMER_CHARGE_STATIONS_QUERY,
            response_model=GetCustomerChargeStationsResponse,
        )
        return response.get_customer_charge_stations or []

    async def get_charge_station_details(
        self, charge_station_id: str
    ) -> ChargeStation | None:
        """Retrieve detailed charge station information."""
        variables = {
            "getChargeStationByIdId": str(charge_station_id),
        }
        response = await self._execute_query(
            GET_CHARGE_STATION_DETAILS_QUERY,
            variables,
            response_model=GetChargeStationByIdResponse,
        )
        return response.get_charge_station_by_id

    async def get_charge_station_transactions_page(
        self,
        charge_station_id: str,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        items_per_page: int = 1,
        page: int = 1,
    ) -> TransactionCollection:
        """Retrieve a page of completed transactions for a specific charge station."""
        now = datetime.now(UTC)
        if date_from is not None and date_to is not None:
            effective_from = _as_utc(date_from)
            effective_to = _as_utc(date_to)
        elif date_from is not None:
            effective_from = _as_utc(date_from)
            one_month_later = add_one_month(effective_from)
            effective_to = (
                min(now, one_month_later)
                if effective_from <= now
                else one_month_later
            )
        elif date_to is not None:
            effective_to = _as_utc(date_to)
            effective_from = subtract_one_month(effective_to)
        else:
            effective_to = now
            effective_from = subtract_one_month(effective_to)

        if effective_from > effective_to:
            raise ValueError("date_from must not be after date_to")

        variables = {
            "getTransactionsFilters": {
                "dateFrom": effective_from.isoformat(),
                "dateTo": effective_to.isoformat(),
                "itemsPerPage": max(1, items_per_page),
                "page": max(1, page),
                "chargeStation": {
                    "id": str(charge_station_id),
                },
            },
            "sort": {"startDate": "desc"},
        }
        response = await self._execute_query(
            GET_CHARGE_STATION_TRANSACTIONS_QUERY,
            variables,
            response_model=GetTransactionsResponse,
        )
        return response.get_transactions or TransactionCollection(
            items=[], has_next=False
        )

    async def get_charge_station_transactions(
        self,
        charge_station_id: str,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        items_per_page: int = 1,
        page: int = 1,
    ) -> list[CompletedTransaction]:
        """Retrieve completed transactions for a specific charge station."""
        collection = await self.get_charge_station_transactions_page(
            charge_station_id,
            date_from=date_from,
            date_to=date_to,
            items_per_page=items_per_page,
            page=page,
        )
        return collection.items if collection.items else []

    async def get_active_transaction(self) -> ActiveTransaction | None:
        """Retrieve active charging session telemetry as strongly typed model."""
        response = await self._execute_query(
            LMS_ACTIVE_TRANSACTION_QUERY,
            response_model=LmsActiveTransactionResponse,
        )
        return response.lms_active_transaction

    async def get_transaction(
        self, transaction_id: str
    ) -> CompletedTransaction | None:
        """Retrieve a single LMS transaction by ID (including card snapshot)."""
        response = await self._execute_query(
            GET_TRANSACTION_BY_ID_QUERY,
            {"id": str(transaction_id)},
            response_model=GetTransactionResponse,
        )
        return response.get_transaction

    async def get_charge_cards(self) -> list[ChargeCard]:
        """Retrieve customer charge cards."""
        if not self.customer_id and self._access_token:
            self.customer_id = _extract_customer_id_from_jwt(self._access_token)

        if not self.customer_id:
            _LOGGER.warning("No customer ID available to fetch charge cards")
            return []

        response = await self._execute_query(
            GET_CUSTOMER_CHARGE_CARDS_QUERY,
            {"getCustomerByIdId": str(self.customer_id)},
            response_model=GetCustomerChargeCardsResponse,
        )
        customer = response.get_customer_by_id
        return customer.cards or [] if customer else []

    async def get_tokens(self) -> list[ChargeCard]:
        """Retrieve customer charge cards / tokens (alias for get_charge_cards)."""
        return await self.get_charge_cards()

    async def start_charging(
        self,
        charge_station_id: str,
        channel_id: str,
        card: str | None = None,
    ) -> bool:
        """Start a charging transaction on a specific channel."""
        variables = {
            "chargeStationId": str(charge_station_id),
            "channelId": str(channel_id),
        }
        if card:
            variables["card"] = str(card)

        response = await self._execute_query(
            START_TRANSACTION_MUTATION,
            variables,
            response_model=StartTransactionResponse,
        )
        return response.start_transaction is not False

    async def stop_charging(self, charge_station_id: str, channel_id: str) -> bool:
        """Stop a charging transaction on a specific channel."""
        variables = {
            "chargeStationId": str(charge_station_id),
            "channelId": str(channel_id),
        }
        response = await self._execute_query(
            STOP_TRANSACTION_MUTATION,
            variables,
            response_model=StopTransactionResponse,
        )
        return response.stop_transaction is not False

    async def unlock_connector(self, charge_station_id: str, channel_id: str) -> bool:
        """Unlock the connector on a charging station channel."""
        variables = {
            "chargeStationId": str(charge_station_id),
            "channelId": str(channel_id),
        }
        response = await self._execute_query(
            UNLOCK_CONNECTOR_MUTATION,
            variables,
            response_model=UnlockConnectorResponse,
        )
        return response.unlock_connector is not False

    async def soft_reset(self, charge_station_id: str) -> bool:
        """Perform a soft reset on the charging station."""
        response = await self._execute_query(
            SOFT_RESET_MUTATION,
            {"chargeStationId": str(charge_station_id)},
            response_model=SoftResetResponse,
        )
        return response.soft_reset is not False

    async def hard_reset(self, charge_station_id: str) -> bool:
        """Perform a hard reset on the charging station."""
        response = await self._execute_query(
            HARD_RESET_MUTATION,
            {"chargeStationId": str(charge_station_id)},
            response_model=HardResetResponse,
        )
        return response.hard_reset is not False

    async def reset_parameters_cache(self, charge_station_id: str) -> bool:
        """Reset the cached parameters for the charging station."""
        response = await self._execute_query(
            RESET_CACHE_MUTATION,
            {"chargeStationId": str(charge_station_id)},
            response_model=ResetParametersCacheResponse,
        )
        return response.reset_charge_station_parameters_cache is not False

    async def get_reimbursement_tariff_range(self) -> TariffRange | None:
        """Return the backend's allowed range for HCC reimbursement tariffs."""
        response = await self._execute_query(
            GET_REIMBURSEMENT_TARIFF_RANGE_QUERY,
            response_model=GetReimbursementTariffRangeResponse,
        )
        return response.reimbursement_tariff_range

    async def update_hcc_tariff(
        self, charge_station_id: str, tariff: float
    ) -> bool:
        """Update an HCC tariff and verify the value stored by the backend."""
        if not self.customer_id and self._access_token:
            self.customer_id = _extract_customer_id_from_jwt(self._access_token)

        variables: dict[str, Any] = {
            "tariff": float(tariff),
            "chargeStationId": str(charge_station_id),
        }
        if self.customer_id:
            variables["customerId"] = str(self.customer_id)

        response = await self._execute_query(
            UPDATE_HCC_TARIFF_MUTATION,
            variables,
            response_model=UpdateHccTariffResponse,
        )
        if response.update_hcc_tariff is not True:
            raise FiftyFiveApiError("50five rejected the HCC tariff update")

        readback = await self._execute_query(
            GET_CHARGE_STATION_HCC_QUERY,
            {"chargeStationId": str(charge_station_id)},
            response_model=GetChargeStationByIdResponse,
        )
        station = readback.get_charge_station_by_id
        registered_tariff = (
            station.hcc.hcc_tariff if station and station.hcc else None
        )
        if registered_tariff is None or not math.isclose(
            registered_tariff, tariff, rel_tol=0.0, abs_tol=1e-6
        ):
            raise FiftyFiveApiError(
                f"HCC tariff read-back did not match requested value {tariff}"
            )

        return True
