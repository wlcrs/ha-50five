"""Tests for 50five GraphQL API client."""

import importlib
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from gql import gql as parse_gql
from gql.transport.aiohttp import TransportClosed, TransportConnectionFailed
from gql.transport.exceptions import (
    TransportQueryError,
    TransportServerError,
)
from pydantic import BaseModel

api_mod = importlib.import_module("custom_components.50five.api")
const = importlib.import_module("custom_components.50five.const")
exceptions = importlib.import_module("custom_components.50five.exceptions")

FiftyFiveApiClient = api_mod.FiftyFiveApiClient
GetChargeStationByIdResponse = api_mod.GetChargeStationByIdResponse
GetCustomerByIdResponse = api_mod.GetCustomerByIdResponse
GetCustomerChargeCardsResponse = api_mod.GetCustomerChargeCardsResponse
GetCustomerChargeStationsResponse = api_mod.GetCustomerChargeStationsResponse
GetReimbursementTariffRangeResponse = api_mod.GetReimbursementTariffRangeResponse
GetTransactionsResponse = api_mod.GetTransactionsResponse
HardResetResponse = api_mod.HardResetResponse
LmsActiveTransactionResponse = api_mod.LmsActiveTransactionResponse
ResetParametersCacheResponse = api_mod.ResetParametersCacheResponse
SoftResetResponse = api_mod.SoftResetResponse
StartTransactionResponse = api_mod.StartTransactionResponse
StopTransactionResponse = api_mod.StopTransactionResponse
UnlockConnectorResponse = api_mod.UnlockConnectorResponse
UpdateHccTariffResponse = api_mod.UpdateHccTariffResponse
HomeAssistantAIOHTTPTransport = api_mod.HomeAssistantAIOHTTPTransport
_extract_customer_id_from_jwt = api_mod._extract_customer_id_from_jwt
_extract_jwt_claims = api_mod._extract_jwt_claims
DEFAULT_VAT_MULTIPLIER = const.DEFAULT_VAT_MULTIPLIER
FiftyFiveError = exceptions.FiftyFiveError
FiftyFiveApiError = exceptions.FiftyFiveApiError
FiftyFiveAuthError = exceptions.FiftyFiveAuthError
FiftyFiveConnectionError = exceptions.FiftyFiveConnectionError

from .const import (
    MOCK_ACCESS_TOKEN,
    MOCK_ACTIVE_TRANSACTION_RESPONSE,
    MOCK_CHARGE_STATION_DETAILS_RESPONSE,
    MOCK_CUSTOMER_CHARGE_CARDS_RESPONSE,
    MOCK_CUSTOMER_CHARGE_STATIONS_RESPONSE,
    MOCK_CUSTOMER_ID,
    MOCK_DEVICE_ID,
    MOCK_LOGIN_RESPONSE,
    MOCK_PASSWORD,
    MOCK_STATION_ID,
    MOCK_USERNAME,
)


class DummyResponse(BaseModel):
    """Minimal typed response for _execute_query error-path tests."""

    result: str | None = None


def test_extract_jwt_claims() -> None:
    """Test JWT claims decoding."""
    claims = _extract_jwt_claims(MOCK_ACCESS_TOKEN)
    assert claims.get("id") == MOCK_CUSTOMER_ID
    assert claims.get("email") == MOCK_USERNAME
    assert claims.get("external_api", {}).get("customerId") == MOCK_CUSTOMER_ID

    # Malformed token returns empty dict
    assert _extract_jwt_claims("not.a.valid.jwt") == {}
    assert _extract_customer_id_from_jwt(MOCK_ACCESS_TOKEN) == MOCK_CUSTOMER_ID
    assert _extract_customer_id_from_jwt("invalid") is None


def test_api_client_initialization_and_token_expiry() -> None:
    """Test client initialization and token expiration check."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        device_id=MOCK_DEVICE_ID,
        access_token=MOCK_ACCESS_TOKEN,
    )
    assert client.access_token == MOCK_ACCESS_TOKEN
    assert client.customer_id == MOCK_CUSTOMER_ID
    assert client.is_authenticated is True
    assert client.is_token_expired() is False

    # Expired token in the past
    client_expired = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token="eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjEwMDAwMDAwMDB9.sig",
    )
    assert client_expired.is_token_expired() is True
    assert client_expired.is_authenticated is False

    # ISO string token_expires_at
    client_iso = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token="some_token",
        token_expires_at="2035-01-01T00:00:00+00:00",
    )
    assert client_iso.is_token_expired() is False

    # Datetime object token_expires_at
    client_dt = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token="some_token",
        token_expires_at=datetime(2035, 1, 1, tzinfo=UTC),
    )
    assert client_dt.is_token_expired() is False

    # Empty access token
    client_no_token = FiftyFiveApiClient(username=MOCK_USERNAME, password=MOCK_PASSWORD)
    assert client_no_token.is_token_expired() is True


def test_api_client_headers() -> None:
    """Test mobile app headers."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        device_id=MOCK_DEVICE_ID,
        access_token="test_token",
    )
    headers = client._get_headers()
    assert headers["User-Agent"] == "okhttp/4.9.2"
    assert headers["accept"] == "*/*"
    assert headers["content-type"] == "application/json"
    assert headers["apollographql-client-name"] == "com.plugz.app50five"
    assert headers["plugz-application-id"] == MOCK_DEVICE_ID
    assert "authorization" not in client._get_headers(authenticated=False)
    client._access_token = None
    assert "authorization" not in client._get_headers()
    assert headers["authorization"] == "Bearer test_token"


def test_app_graphql_operation_names() -> None:
    """Test that overlapping GraphQL operations use the mobile app's names."""
    assert "mutation LoginFiftyFive" in api_mod._query_text(api_mod.LOGIN_MUTATION)
    assert "loginFiftyFive(email:" in api_mod._query_text(api_mod.LOGIN_MUTATION)
    assert "query GetCustomerChargeStations" in api_mod._query_text(
        api_mod.GET_CUSTOMER_CHARGE_STATIONS_QUERY
    )
    tx_query_text = api_mod._query_text(api_mod.GET_CHARGE_STATION_TRANSACTIONS_QUERY)
    assert "query GetChargingHistory" in tx_query_text
    assert "getTransactions(" in tx_query_text


def test_transport_serializes_app_request_envelope() -> None:
    """Test Apollo-compatible operationName and variables serialization."""
    transport = HomeAssistantAIOHTTPTransport(url="https://example.com/graphql")
    request = api_mod.GraphQLRequest(api_mod.GET_CUSTOMER_CHARGE_STATIONS_QUERY)

    payload = transport._prepare_request(request)["json"]

    assert payload["operationName"] == "GetCustomerChargeStations"
    assert payload["variables"] == {}


async def test_authenticate_success() -> None:
    """Test successful authentication flow and callback invocation."""
    token_refreshed = AsyncMock()

    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        device_id=MOCK_DEVICE_ID,
        on_token_refreshed=token_refreshed,
    )

    with patch("gql.Client.execute_async", new_callable=AsyncMock) as mock_exec:
        mock_exec.return_value = MOCK_LOGIN_RESPONSE

        assert await client.authenticate() is True
        assert client.access_token == MOCK_ACCESS_TOKEN
        assert client.customer_id == MOCK_CUSTOMER_ID
        assert client.token_expires_at is not None
        token_refreshed.assert_awaited_once()


async def test_authenticate_expiration_fallbacks() -> None:
    """Test token expiration fallback when claims have no exp."""
    # Token without exp in claims
    token_no_exp = "eyJhbGciOiJIUzI1NiJ9.eyJpZCI6ImN1c3RfbW9jayJ9.sig"
    client = FiftyFiveApiClient(username=MOCK_USERNAME, password=MOCK_PASSWORD)

    # 1. Fallback to expiresIn
    with patch("gql.Client.execute_async", new_callable=AsyncMock) as mock_exec:
        mock_exec.return_value = {
            "loginFiftyFive": {"accessToken": token_no_exp, "expiresIn": 3600}
        }
        assert await client.authenticate() is True
        assert client.token_expires_at is not None

    # 2. Fallback to default 24h
    with patch("gql.Client.execute_async", new_callable=AsyncMock) as mock_exec:
        mock_exec.return_value = {
            "loginFiftyFive": {"accessToken": token_no_exp, "expiresIn": None}
        }
        assert await client.authenticate() is True
        assert client.token_expires_at is not None


async def test_authenticate_callback_exception_handling() -> None:
    """Test authenticate still succeeds if callback raises."""

    def bad_callback(token, expires, cust_id):
        raise RuntimeError("Callback crash")

    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        on_token_refreshed=bad_callback,
    )

    with patch("gql.Client.execute_async", new_callable=AsyncMock) as mock_exec:
        mock_exec.return_value = MOCK_LOGIN_RESPONSE
        assert await client.authenticate() is True


async def test_authenticate_failures() -> None:
    """Test authentication failure scenarios."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
    )

    # 1. Invalid response payload
    with patch("gql.Client.execute_async", new_callable=AsyncMock) as mock_exec:
        mock_exec.return_value = {"loginFiftyFive": None}
        with pytest.raises(FiftyFiveAuthError):
            await client.authenticate()

    # 2. Login response missing access token
    with patch("gql.Client.execute_async", new_callable=AsyncMock) as mock_exec:
        mock_exec.return_value = {"loginFiftyFive": {"accessToken": ""}}
        with pytest.raises(FiftyFiveAuthError):
            await client.authenticate()

    # 3. 401 Unauthorized transport error
    with patch("gql.Client.execute_async", new_callable=AsyncMock) as mock_exec:
        mock_exec.side_effect = TransportServerError("401 Unauthorized")
        with pytest.raises(FiftyFiveAuthError):
            await client.authenticate()

    # 4. Connection failed
    with patch("gql.Client.execute_async", new_callable=AsyncMock) as mock_exec:
        mock_exec.side_effect = TransportConnectionFailed("Host unreachable")
        with pytest.raises(FiftyFiveConnectionError):
            await client.authenticate()

    # 5. Generic exception with auth keyword
    with patch("gql.Client.execute_async", new_callable=AsyncMock) as mock_exec:
        mock_exec.side_effect = Exception("invalid password provided")
        with pytest.raises(FiftyFiveAuthError):
            await client.authenticate()


async def test_get_vat_multiplier() -> None:
    """Test VAT multiplier calculation for different customer providerCategories."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token=MOCK_ACCESS_TOKEN,
        customer_id=MOCK_CUSTOMER_ID,
    )

    # Belgium category: BE -> 1.06
    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = GetCustomerByIdResponse.model_validate(
            {"getCustomerById": {"id": MOCK_CUSTOMER_ID, "providerCategory": "BE"}}
        )
        vat = await client.get_vat_multiplier()
        assert vat == 1.06
        assert client.provider_category == "BE"

    # Cached value returns immediately
    assert await client.get_vat_multiplier() == 1.06

    # Reset cache and test fallback on query error
    client._vat_multiplier = None
    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.side_effect = FiftyFiveError("Query error")
        vat_fallback = await client.get_vat_multiplier()
        assert vat_fallback == DEFAULT_VAT_MULTIPLIER

    # Unexpected exception fallback
    client._vat_multiplier = None
    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.side_effect = TypeError("Unexpected error")
        assert await client.get_vat_multiplier() == DEFAULT_VAT_MULTIPLIER


async def test_execute_query_reauth_on_401() -> None:
    """Test _execute_query automatically re-authenticates and retries on 401."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token=MOCK_ACCESS_TOKEN,
        token_expires_at=datetime.now(UTC) + timedelta(hours=1),
    )

    async def _mock_authenticate(**_kwargs: Any):
        client._access_token = "refreshed_token"
        client._token_expires_at = datetime.now(UTC) + timedelta(hours=1)
        return True

    with (
        patch.object(
            client, "authenticate", side_effect=_mock_authenticate
        ) as mock_auth,
        patch("gql.Client.execute_async", new_callable=AsyncMock) as mock_exec,
    ):
        # First call fails with 401, second succeeds after auth
        mock_exec.side_effect = [
            TransportServerError("401 Unauthorized"),
            {"result": "success"},
        ]

        _DUMMY_DOC = parse_gql("{ __typename }")
        res = await client._execute_query(
            _DUMMY_DOC, response_model=DummyResponse
        )
        assert res.result == "success"
        assert mock_auth.call_count == 1


async def test_execute_query_parses_response_model() -> None:
    """Test _execute_query validates and returns the requested response model."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token=MOCK_ACCESS_TOKEN,
        token_expires_at=datetime.now(UTC) + timedelta(hours=1),
    )

    with patch(
        "gql.Client.execute_async",
        new_callable=AsyncMock,
        return_value=MOCK_CUSTOMER_CHARGE_CARDS_RESPONSE,
    ):
        response = await client._execute_query(
            api_mod.GET_CUSTOMER_CHARGE_CARDS_QUERY,
            {"getCustomerByIdId": MOCK_CUSTOMER_ID},
            response_model=GetCustomerChargeCardsResponse,
        )

    assert isinstance(response, GetCustomerChargeCardsResponse)
    assert response.get_customer_by_id is not None
    assert response.get_customer_by_id.cards is not None
    assert response.get_customer_by_id.cards[0].card_provider.name == "50five"


async def test_execute_query_connection_and_api_errors() -> None:
    """Test _execute_query error wrapping."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token=MOCK_ACCESS_TOKEN,
        token_expires_at=datetime.now(UTC) + timedelta(hours=1),
    )

    _DUMMY_DOC = parse_gql("{ __typename }")
    with (
        patch(
            "gql.Client.execute_async",
            side_effect=TransportConnectionFailed("Conn err"),
        ),
        pytest.raises(FiftyFiveConnectionError),
    ):
        await client._execute_query(_DUMMY_DOC, response_model=DummyResponse)

    with (
        patch(
            "gql.Client.execute_async",
            side_effect=TransportQueryError("GraphQL execution error"),
        ),
        pytest.raises(FiftyFiveApiError),
    ):
        await client._execute_query(_DUMMY_DOC, response_model=DummyResponse)

    with (
        patch(
            "gql.Client.execute_async", side_effect=RuntimeError("General API error")
        ),
        pytest.raises(FiftyFiveApiError),
    ):
        await client._execute_query(_DUMMY_DOC, response_model=DummyResponse)


async def test_api_query_methods() -> None:
    """Test all API query methods."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token=MOCK_ACCESS_TOKEN,
        customer_id=MOCK_CUSTOMER_ID,
    )
    client.get_vat_multiplier = AsyncMock(return_value=DEFAULT_VAT_MULTIPLIER)

    # 1. get_customer_charge_stations
    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = GetCustomerChargeStationsResponse.model_validate(
            MOCK_CUSTOMER_CHARGE_STATIONS_RESPONSE
        )
        stations = await client.get_customer_charge_stations()
        assert len(stations) == 2
        assert stations[0].id == MOCK_STATION_ID
        assert stations[0].access_options.authorization_mode == "RFID"
        assert stations[0].hcc.hcc_enabled is True
        assert stations[0].subscriptions is not None
        assert stations[0].subscriptions[0].product is not None
        assert stations[0].subscriptions[0].product.name == "Basic Care"
        assert stations[0].charge_group is not None
        assert stations[0].charge_group.tariff_vat is not None
        assert stations[0].charge_group.tariff_vat.energy == 0.35
        assert mock_query.await_count == 1
        assert mock_query.await_args_list[0].args == (
            api_mod.GET_CUSTOMER_CHARGE_STATIONS_QUERY,
        )

    # 2. get_charge_station_details
    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = GetChargeStationByIdResponse.model_validate(
            MOCK_CHARGE_STATION_DETAILS_RESPONSE
        )
        station = await client.get_charge_station_details(MOCK_STATION_ID)
        assert station is not None
        assert station.id == MOCK_STATION_ID

    # 3. get_active_transaction
    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = LmsActiveTransactionResponse.model_validate(
            MOCK_ACTIVE_TRANSACTION_RESPONSE
        )
        tx = await client.get_active_transaction()
        assert tx is not None
        assert tx.energy_delivered == 12.4

    # 4. get_charge_cards / get_tokens
    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = GetCustomerChargeCardsResponse.model_validate(
            MOCK_CUSTOMER_CHARGE_CARDS_RESPONSE
        )
        cards = await client.get_charge_cards()
        assert len(cards) == 2
        assert cards[0].identifier == "NL-50F-123456-7"
        # get_tokens alias
        tokens = await client.get_tokens()
        assert len(tokens) == 2

    # 5. get_charge_station_transactions
    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = GetTransactionsResponse.model_validate({
            "getTransactions": {
                "hasNext": False,
                "items": [
                    {
                        "id": "tx_test_1",
                        "status": "Billable",
                        "globalStatus": "GlobalStatusBillable",
                        "type": None,
                        "startDate": "2026-10-29T20:00:43+00:00",
                        "lastUpdateDate": "2026-10-30T07:14:07+00:00",
                        "totalDuration": 11.1861,
                        "totalEnergy": 0,
                        "totalIdleTime": 0,
                        "homeCharging": True,
                        "cardSnapshot": {
                            "externalId": "BE*******Z9",
                            "internalId": None,
                            "contractId": "BE**************-2",
                            "type": None,
                        },
                        "transactionPrices": [
                            {
                                "totalCost": 0,
                                "type": "CpoCustomer",
                                "vatPercentage": 0,
                                "currency": {"code": "EUR"},
                            },
                            {
                                "totalCost": 0,
                                "type": "CpoProvider",
                                "vatPercentage": 0,
                                "currency": {"code": "EUR"},
                            },
                        ],
                    }
                ],
            }
        })
        txs = await client.get_charge_station_transactions(MOCK_STATION_ID)
        assert len(txs) == 1
        assert txs[0].id == "tx_test_1"
        assert txs[0].total_duration == 11.1861
        assert txs[0].total_energy == 0
        assert txs[0].type is None
        assert txs[0].card_snapshot is not None
        assert txs[0].card_snapshot.internal_id is None
        assert txs[0].total_cost == 0
        assert txs[0].currency == "EUR"
        query, variables = mock_query.await_args.args
        assert query == api_mod.GET_CHARGE_STATION_TRANSACTIONS_QUERY
        assert mock_query.await_args.kwargs == {
            "response_model": GetTransactionsResponse
        }
        tx_filters = variables["getTransactionsFilters"]
        assert tx_filters["chargeStation"] == {"id": MOCK_STATION_ID}
        assert tx_filters["itemsPerPage"] == 1
        assert tx_filters["page"] == 1
        assert "T" in tx_filters["dateFrom"]
        assert "T" in tx_filters["dateTo"]
        assert datetime.fromisoformat(tx_filters["dateFrom"]).tzinfo is not None
        assert datetime.fromisoformat(tx_filters["dateTo"]).tzinfo is not None
        assert variables["sort"] == {"startDate": "desc"}


async def test_get_charge_cards_edge_cases() -> None:
    """Test get_charge_cards when customer ID missing or response empty."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
    )
    # No customer ID and no token
    cards = await client.get_charge_cards()
    assert cards == []

    # getCustomerById returns None
    client.customer_id = "cust_123"
    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = GetCustomerChargeCardsResponse(
            get_customer_by_id=None
        )
        assert await client.get_charge_cards() == []


async def test_api_mutation_methods() -> None:
    """Test all API action/mutation methods."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token=MOCK_ACCESS_TOKEN,
    )

    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = StartTransactionResponse(start_transaction=True)
        assert await client.start_charging(MOCK_STATION_ID, "1", "CARD-1") is True

    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = StopTransactionResponse(stop_transaction=True)
        assert await client.stop_charging(MOCK_STATION_ID, "1") is True

    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = UnlockConnectorResponse(unlock_connector=True)
        assert await client.unlock_connector(MOCK_STATION_ID, "1") is True

    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = SoftResetResponse(soft_reset=True)
        assert await client.soft_reset(MOCK_STATION_ID) is True

    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = HardResetResponse(hard_reset=True)
        assert await client.hard_reset(MOCK_STATION_ID) is True

    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = ResetParametersCacheResponse(
            reset_charge_station_parameters_cache=True
        )
        assert await client.reset_parameters_cache(MOCK_STATION_ID) is True


async def test_update_hcc_tariff_verifies_backend_readback() -> None:
    """Test HCC updates are verified against the backend value."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token=MOCK_ACCESS_TOKEN,
        customer_id=MOCK_CUSTOMER_ID,
    )

    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.side_effect = [
            UpdateHccTariffResponse(update_hcc_tariff=True),
            GetChargeStationByIdResponse.model_validate({
                "getChargeStationById": {
                    "id": MOCK_STATION_ID,
                    "homeChargingCompensation": {
                        "hccTariff": 0.42,
                    },
                }
            }),
        ]

        assert await client.update_hcc_tariff(MOCK_STATION_ID, 0.42) is True

    mutation, mutation_variables = mock_query.await_args_list[0].args
    readback, readback_variables = mock_query.await_args_list[1].args
    assert mutation == api_mod.UPDATE_HCC_TARIFF_MUTATION
    assert mutation_variables == {
        "tariff": 0.42,
        "chargeStationId": MOCK_STATION_ID,
        "customerId": MOCK_CUSTOMER_ID,
    }
    assert readback == api_mod.GET_CHARGE_STATION_HCC_QUERY
    assert readback_variables == {"chargeStationId": MOCK_STATION_ID}


async def test_get_reimbursement_tariff_range() -> None:
    """Test fetching the net HCC tariff limits from the backend."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token=MOCK_ACCESS_TOKEN,
    )

    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = GetReimbursementTariffRangeResponse.model_validate(
            {"reimbursementTariffRange": {"min": 0.05, "max": 0.75}}
        )
        tariff_range = await client.get_reimbursement_tariff_range()

    assert tariff_range is not None
    assert (tariff_range.min, tariff_range.max) == (0.05, 0.75)
    query = mock_query.await_args.args[0]
    assert query == api_mod.GET_REIMBURSEMENT_TARIFF_RANGE_QUERY
    assert mock_query.await_args.kwargs == {
        "response_model": GetReimbursementTariffRangeResponse
    }


@pytest.mark.parametrize("registered_tariff", [None, 0.41])
async def test_update_hcc_tariff_rejects_incorrect_readback(
    registered_tariff: float | None,
) -> None:
    """Test an unverified HCC tariff update fails."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token=MOCK_ACCESS_TOKEN,
    )

    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.side_effect = [
            UpdateHccTariffResponse(update_hcc_tariff=True),
            GetChargeStationByIdResponse.model_validate({
                "getChargeStationById": {
                    "id": MOCK_STATION_ID,
                    "homeChargingCompensation": {
                        "hccTariff": registered_tariff,
                    },
                }
            }),
        ]

        with pytest.raises(FiftyFiveApiError, match="did not match"):
            await client.update_hcc_tariff(MOCK_STATION_ID, 0.42)


async def test_update_hcc_tariff_rejects_false_mutation() -> None:
    """Test a rejected mutation fails before reading it back."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token=MOCK_ACCESS_TOKEN,
    )

    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = UpdateHccTariffResponse(
            update_hcc_tariff=False
        )

        with pytest.raises(FiftyFiveApiError, match="rejected"):
            await client.update_hcc_tariff(MOCK_STATION_ID, 0.42)

    assert mock_query.await_count == 1


async def test_homeassistant_aiohttp_transport() -> None:
    """Test HomeAssistantAIOHTTPTransport lifecycle with shared session."""
    shared_session = MagicMock()
    transport = HomeAssistantAIOHTTPTransport(
        url="https://example.com/graphql",
        shared_session=shared_session,
    )

    await transport.connect()
    assert transport.session == shared_session

    await transport.close()
    assert transport.session is None
    # Verify shared session was NOT closed
    shared_session.close.assert_not_called()

    # Executing when not connected raises TransportClosed
    with pytest.raises(TransportClosed):
        await transport.execute("request")


async def test_homeassistant_aiohttp_transport_concurrent_refcount() -> None:
    """Test HomeAssistantAIOHTTPTransport keeps session open across concurrent users."""
    shared_session = MagicMock()
    transport = HomeAssistantAIOHTTPTransport(
        url="https://example.com/graphql",
        shared_session=shared_session,
    )

    await transport.connect()
    await transport.connect()
    await transport.close()
    assert transport.session == shared_session

    await transport.close()
    assert transport.session is None


async def test_homeassistant_aiohttp_transport_passes_timeout() -> None:
    """Test HomeAssistantAIOHTTPTransport forwards timeout to shared session.post."""
    import aiohttp
    from gql import gql
    from gql.graphql_request import GraphQLRequest

    response = MagicMock()
    response.status = 200
    response.reason = "OK"
    response.headers = {"Content-Type": "application/json"}
    response.json = AsyncMock(return_value={"data": {"ok": True}})

    post_cm = MagicMock()
    post_cm.__aenter__ = AsyncMock(return_value=response)
    post_cm.__aexit__ = AsyncMock(return_value=None)

    shared_session = MagicMock()
    shared_session.post = MagicMock(return_value=post_cm)

    transport = HomeAssistantAIOHTTPTransport(
        url="https://example.com/graphql",
        timeout=25,
        shared_session=shared_session,
    )
    await transport.connect()
    await transport.execute(GraphQLRequest(gql("query { ok }")))

    _, kwargs = shared_session.post.call_args
    assert isinstance(kwargs["timeout"], aiohttp.ClientTimeout)
    assert kwargs["timeout"].total == 25


async def test_authenticate_skips_relogin_when_token_already_rotated() -> None:
    """Test authenticate(force=True) skips login if another task already rotated token."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token="fresh_token",
        token_expires_at=datetime.now(UTC) + timedelta(hours=1),
    )

    with patch("gql.Client.execute_async", new_callable=AsyncMock) as mock_exec:
        result = await client.authenticate(force=True, failed_token="stale_token")

    assert result is True
    mock_exec.assert_not_awaited()


async def test_authenticate_non_auth_exception_does_not_raise_auth_error() -> None:
    """Test unexpected non-auth exceptions during login do not trigger reauth."""
    client = FiftyFiveApiClient(username=MOCK_USERNAME, password=MOCK_PASSWORD)

    with (
        patch(
            "gql.Client.execute_async",
            new_callable=AsyncMock,
            side_effect=TimeoutError("timed out"),
        ),
        pytest.raises(FiftyFiveConnectionError),
    ):
        await client.authenticate()

    with (
        patch(
            "gql.Client.execute_async",
            new_callable=AsyncMock,
            side_effect=ValueError("unexpected schema"),
        ),
        pytest.raises(FiftyFiveApiError),
    ):
        await client.authenticate()


async def test_get_vat_multiplier_does_not_cache_on_transient_error() -> None:
    """Test transient errors in get_vat_multiplier do not permanently cache NL VAT."""
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        customer_id="cust_12345",
        access_token=MOCK_ACCESS_TOKEN,
        token_expires_at=datetime.now(UTC) + timedelta(hours=1),
    )

    with patch.object(
        client,
        "_execute_query",
        new_callable=AsyncMock,
        side_effect=[
            FiftyFiveConnectionError("temporary outage"),
            GetCustomerByIdResponse.model_validate(
                {"getCustomerById": {"id": "cust_12345", "providerCategory": "BE"}}
            ),
        ],
    ):
        assert await client.get_vat_multiplier() == 1.21
        assert await client.get_vat_multiplier() == 1.06


async def test_get_charge_station_transactions_uses_full_iso_timestamps(
    freezer,
) -> None:
    """Test transaction history queries use full ISO timestamps and 1-month windows."""
    freezer.move_to("2026-11-19T14:35:20+00:00")
    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token=MOCK_ACCESS_TOKEN,
    )

    with patch.object(client, "_execute_query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = GetTransactionsResponse(get_transactions=None)
        txs = await client.get_charge_station_transactions(MOCK_STATION_ID)
        assert txs == []
        _, variables = mock_query.await_args.args
        assert variables == {
            "getTransactionsFilters": {
                "dateFrom": "2026-10-19T14:35:20+00:00",
                "dateTo": "2026-11-19T14:35:20+00:00",
                "itemsPerPage": 1,
                "page": 1,
                "chargeStation": {"id": MOCK_STATION_ID},
            },
            "sort": {"startDate": "desc"},
        }

        # Month-end clamping (March 31 -> February 28 in non-leap year 2026)
        freezer.move_to("2026-03-31T12:00:00+00:00")
        await client.get_charge_station_transactions(MOCK_STATION_ID)
        _, feb_variables = mock_query.await_args.args
        assert (
            feb_variables["getTransactionsFilters"]["dateFrom"]
            == "2026-02-28T12:00:00+00:00"
        )
        assert (
            feb_variables["getTransactionsFilters"]["dateTo"]
            == "2026-03-31T12:00:00+00:00"
        )

        # Explicit date_from and date_to
        freezer.move_to("2026-11-19T14:35:20+00:00")
        explicit_from = datetime(2026, 9, 1, 8, 0, 0, tzinfo=UTC)
        explicit_to = datetime(2026, 9, 15, 18, 30, 0, tzinfo=UTC)
        await client.get_charge_station_transactions(
            MOCK_STATION_ID, date_from=explicit_from, date_to=explicit_to
        )
        _, explicit_variables = mock_query.await_args.args
        assert (
            explicit_variables["getTransactionsFilters"]["dateFrom"]
            == "2026-09-01T08:00:00+00:00"
        )
        assert (
            explicit_variables["getTransactionsFilters"]["dateTo"]
            == "2026-09-15T18:30:00+00:00"
        )

        # date_from alone: clamps to min(now, add_one_month(date_from))
        older_from = datetime(2026, 8, 10, 9, 0, 0, tzinfo=UTC)
        await client.get_charge_station_transactions(
            MOCK_STATION_ID, date_from=older_from
        )
        _, older_from_vars = mock_query.await_args.args
        assert (
            older_from_vars["getTransactionsFilters"]["dateFrom"]
            == "2026-08-10T09:00:00+00:00"
        )
        assert (
            older_from_vars["getTransactionsFilters"]["dateTo"]
            == "2026-09-10T09:00:00+00:00"
        )

        recent_from = datetime(2026, 11, 10, 9, 0, 0, tzinfo=UTC)
        await client.get_charge_station_transactions(
            MOCK_STATION_ID, date_from=recent_from
        )
        _, recent_from_vars = mock_query.await_args.args
        assert (
            recent_from_vars["getTransactionsFilters"]["dateFrom"]
            == "2026-11-10T09:00:00+00:00"
        )
        assert (
            recent_from_vars["getTransactionsFilters"]["dateTo"]
            == "2026-11-19T14:35:20+00:00"
        )

        # date_to alone: computes subtract_one_month(date_to)
        only_to = datetime(2026, 10, 5, 16, 0, 0, tzinfo=UTC)
        await client.get_charge_station_transactions(MOCK_STATION_ID, date_to=only_to)
        _, only_to_vars = mock_query.await_args.args
        assert (
            only_to_vars["getTransactionsFilters"]["dateFrom"]
            == "2026-09-05T16:00:00+00:00"
        )
        assert (
            only_to_vars["getTransactionsFilters"]["dateTo"]
            == "2026-10-05T16:00:00+00:00"
        )

        # Invalid range: date_from > date_to raises ValueError
        with pytest.raises(ValueError, match="date_from must not be after date_to"):
            await client.get_charge_station_transactions(
                MOCK_STATION_ID, date_from=explicit_to, date_to=explicit_from
            )

        mock_query.return_value = GetTransactionsResponse.model_validate(
            {"getTransactions": {"hasNext": True, "items": []}}
        )
        page_col = await client.get_charge_station_transactions_page(
            MOCK_STATION_ID, items_per_page=10, page=2
        )
        assert page_col.has_next is True
        assert page_col.items == []
        _, page_variables = mock_query.await_args.args
        assert page_variables["getTransactionsFilters"]["itemsPerPage"] == 10
        assert page_variables["getTransactionsFilters"]["page"] == 2


async def test_get_transaction_by_id() -> None:
    """Test get_transaction queries getTransaction and validates LmsTransaction."""
    from .const import MOCK_CARD_ID, MOCK_GET_TRANSACTION_RESPONSE

    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token=MOCK_ACCESS_TOKEN,
    )
    mock_gql_client = MagicMock()
    mock_gql_client.execute_async = AsyncMock(
        return_value=MOCK_GET_TRANSACTION_RESPONSE
    )
    client._client = mock_gql_client

    tx = await client.get_transaction("tx_active_1")
    assert tx is not None
    assert tx.id == "tx_active_1"
    assert tx.card_id == MOCK_CARD_ID
    assert MOCK_CARD_ID in tx.card_identifiers
    request = mock_gql_client.execute_async.await_args.args[0]
    assert request.variable_values == {"id": "tx_active_1"}


def test_create_ssl_context_and_client_transport() -> None:
    """Test custom SSL context settings and attachment to client transport."""
    import ssl

    mock_ctx = MagicMock(spec=ssl.SSLContext)
    with patch.object(api_mod.ssl, "create_default_context", return_value=mock_ctx):
        ctx = api_mod._create_ssl_context()

    assert ctx is mock_ctx
    assert mock_ctx.maximum_version == ssl.TLSVersion.TLSv1_2
    mock_ctx.set_ecdh_curve.assert_called_once_with("secp384r1")

    client = FiftyFiveApiClient(
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        access_token=MOCK_ACCESS_TOKEN,
    )
    assert isinstance(client._client.transport.ssl, ssl.SSLContext)
    assert client._client.transport.ssl.maximum_version == ssl.TLSVersion.TLSv1_2


async def test_homeassistant_aiohttp_transport_passes_ssl() -> None:
    """Test HomeAssistantAIOHTTPTransport forwards ssl context to shared session.post."""
    import ssl
    from gql import gql
    from gql.graphql_request import GraphQLRequest

    response = MagicMock()
    response.status = 200
    response.reason = "OK"
    response.headers = {"Content-Type": "application/json"}
    response.json = AsyncMock(return_value={"data": {"ok": True}})

    post_cm = MagicMock()
    post_cm.__aenter__ = AsyncMock(return_value=response)
    post_cm.__aexit__ = AsyncMock(return_value=None)

    shared_session = MagicMock()
    shared_session.post = MagicMock(return_value=post_cm)

    ssl_ctx = api_mod._create_ssl_context()
    transport = HomeAssistantAIOHTTPTransport(
        url="https://example.com/graphql",
        shared_session=shared_session,
        ssl=ssl_ctx,
    )
    await transport.connect()
    await transport.execute(GraphQLRequest(gql("query { ok }")))

    _, kwargs = shared_session.post.call_args
    assert kwargs["ssl"] is ssl_ctx
    assert isinstance(kwargs["ssl"], ssl.SSLContext)
    assert kwargs["ssl"].maximum_version == ssl.TLSVersion.TLSv1_2

