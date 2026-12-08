import io
import json
from datetime import date
from http import HTTPStatus
from io import BufferedReader
from unittest.mock import MagicMock, Mock
from uuid import UUID

import pytest
from django.urls import reverse
from freezegun.api import FrozenDateTimeFactory
from syrupy import SnapshotAssertion
from syrupy.filters import props

from tests.factories.balances import BalanceFactory
from tests.factories.commodities import CommodityFactory
from tests.factories.harvest_seasons import HarvestSeasonCommodityFactory, HarvestSeasonFactory
from tests.factories.users import GadgetFactory, UserFactory
from tests.helpers.clients import APIClient
from tests.helpers.constants import DEFAULT_DATETIME, USER_EMAIL, USER_PHONE
from whimo import brand
from whimo.db.enums import GadgetType, HarvestSeasonStatus, TransactionLocation, TransactionStatus, TransactionType
from whimo.db.enums.transactions import TransactionTraceability
from whimo.db.models import Balance, Transaction
from whimo.transactions.schemas.requests import TransactionProducerCreateRequest

pytestmark = [pytest.mark.django_db]


class TestTransactionsProducerCreate:
    URL = reverse("transactions_producer_create")

    @pytest.mark.parametrize("location", TransactionLocation)
    def test_success(  # noqa: PLR0913 Too many arguments in function definition
        self,
        location: TransactionLocation,
        client: APIClient,
        geo_json_file: BufferedReader,
        mock_default_storage: MagicMock,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "location": location,
            "transaction_latitude": 0,
            "transaction_longitude": 0,
            "farm_latitude": 1,
            "farm_longitude": 1,
            "is_buying_from_farmer": True,
        }

        if location in {TransactionLocation.FILE, TransactionLocation.QR}:
            request_data["location_file"] = geo_json_file
            mock_default_storage.return_value = Mock()

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

        transaction = Transaction.objects.get(pk=response_json["data"]["id"])

        assert transaction.type == TransactionType.PRODUCER
        assert transaction.status == TransactionStatus.ACCEPTED

        assert transaction.commodity_id == UUID(request_data["commodity_id"])  # type: ignore
        assert transaction.volume == request_data["volume"]

        assert transaction.location == request_data["location"]
        assert transaction.farm_latitude == request_data["farm_latitude"]
        assert transaction.farm_longitude == request_data["farm_longitude"]
        assert transaction.transaction_latitude == request_data["transaction_latitude"]
        assert transaction.transaction_longitude == request_data["transaction_longitude"]

        assert transaction.is_buying_from_farmer
        assert not transaction.is_automatic
        assert transaction.expires_at is None

        assert transaction.buyer_id == user.id
        assert transaction.seller_id is None
        assert transaction.created_by_id == user.id

        balance = Balance.objects.get(user=user, commodity=commodity)
        assert balance.volume == request_data["volume"]

    def test_location_file_upload_error_records_nothing(
        self,
        client: APIClient,
        geo_json_file: BufferedReader,
        mock_default_storage: MagicMock,
    ) -> None:
        # Arrange
        user = UserFactory.create()
        commodity = CommodityFactory.create()

        initial_volume = 100
        balance = BalanceFactory.create(user=user, commodity=commodity, volume=initial_volume)
        mock_default_storage.save.side_effect = ConnectionError("storage unreachable")

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "location": TransactionLocation.QR,
            "location_file": geo_json_file,
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")

        # Assert
        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR, response.json()
        mock_default_storage.save.assert_called_once()
        assert not Transaction.objects.filter(created_by=user).exists()

        balance.refresh_from_db()
        assert balance.volume == initial_volume

    @pytest.mark.parametrize("location", [TransactionLocation.FILE, TransactionLocation.QR])
    def test_location_file_larger_than_django_memory_default(
        self, location: TransactionLocation, client: APIClient, mock_default_storage: MagicMock
    ) -> None:
        # Arrange: a 3 MB GeoJSON, above Django's 2.5 MB in-memory default
        user = UserFactory.create()
        commodity = CommodityFactory.create()

        feature = {"type": "Feature", "properties": {}, "geometry": {"type": "Point", "coordinates": [11.5, 3.5]}}
        features = [feature] * (3 * 1024 * 1024 // len(json.dumps(feature)) + 1)
        content = json.dumps({"type": "FeatureCollection", "features": features}).encode()
        assert len(content) > 3 * 1024 * 1024
        location_file = io.BytesIO(content)
        location_file.name = "large.geojson"

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "location": location,
            "location_file": location_file,
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")

        # Assert
        assert response.status_code == HTTPStatus.OK, response.json()
        mock_default_storage.save.assert_called_once()

    def test_recording_an_old_harvest(self, client: APIClient) -> None:
        # Arrange
        user = UserFactory.create()
        commodity = CommodityFactory.create(with_harvest_season=False)
        past_season = HarvestSeasonFactory.create(
            start_date=date(2024, 9, 1),
            end_date=date(2025, 9, 1),
            status=HarvestSeasonStatus.PAST,
        )
        active_season = HarvestSeasonFactory.create(start_date=date(2025, 9, 1), end_date=date(2026, 9, 1))
        HarvestSeasonCommodityFactory.create(harvest_season=past_season, commodity=commodity)
        HarvestSeasonCommodityFactory.create(harvest_season=active_season, commodity=commodity)

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
            "harvest_season_id": str(past_season.id),
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json

        transaction = Transaction.objects.get(pk=response_json["data"]["id"])
        assert transaction.harvest_season_id == past_season.id

        balance = Balance.objects.get(user=user, commodity=commodity)
        assert balance.harvest_season_id == past_season.id

    def test_defaults_to_the_active_season(self, client: APIClient) -> None:
        # Arrange
        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {"commodity_id": str(commodity.id), "volume": 1, "is_buying_from_farmer": True}

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json

        transaction = Transaction.objects.get(pk=response_json["data"]["id"])
        assert transaction.harvest_season_id == commodity.harvest_seasons.get().id

    def test_harvest_season_not_covering_the_commodity(self, client: APIClient) -> None:
        # Arrange
        user = UserFactory.create()
        commodity = CommodityFactory.create()
        foreign_season = HarvestSeasonFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
            "harvest_season_id": str(foreign_season.id),
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json["code"] == "harvest_seasons.commodity_not_in_season"
        assert response_json["errors"]["commodity_id"] == str(commodity.id)
        assert not Transaction.objects.filter(created_by_id=user.id).exists()

    def test_harvest_season_does_not_exist(self, client: APIClient) -> None:
        # Arrange
        user = UserFactory.create()
        commodity = CommodityFactory.create()
        harvest_season_id = "12345678-1234-1234-1234-123456789012"

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
            "harvest_season_id": harvest_season_id,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.NOT_FOUND, response_json
        assert response_json["errors"]["harvest_season"] == [harvest_season_id]
        assert not Transaction.objects.filter(created_by_id=user.id).exists()

    def test_commodity_without_an_active_season(self, client: APIClient) -> None:
        # Arrange
        user = UserFactory.create()
        past_season = HarvestSeasonFactory.create(status=HarvestSeasonStatus.PAST)
        commodity = CommodityFactory.create(with_harvest_season=past_season)

        request_data = {"commodity_id": str(commodity.id), "volume": 1, "is_buying_from_farmer": True}

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.CONFLICT, response_json
        assert response_json["code"] == "harvest_seasons.active_not_configured"
        assert not Transaction.objects.filter(created_by_id=user.id).exists()

    def test_commodity_archived(self, client: APIClient) -> None:
        # Arrange
        user = UserFactory.create()
        commodity = CommodityFactory.create(is_archived=True)

        request_data = {"commodity_id": str(commodity.id), "volume": 1, "is_buying_from_farmer": True}

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json["code"] == "commodities.archived"
        assert response_json["errors"]["commodity_id"] == str(commodity.id)
        assert not Transaction.objects.filter(created_by_id=user.id).exists()

    def test_full_traceability_cicc_qr(
        self,
        client: APIClient,
        cicc_geo_json_file: BufferedReader,
        mock_default_storage: MagicMock,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "location": TransactionLocation.QR,
            "qr_source": "cicc",
            "location_file": cicc_geo_json_file,
            "is_buying_from_farmer": True,
        }
        mock_default_storage.return_value = Mock()

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

        transaction = Transaction.objects.get(pk=response_json["data"]["id"])

        assert transaction.traceability == TransactionTraceability.FULL
        assert transaction.location == TransactionLocation.QR

    @pytest.mark.parametrize("location", [TransactionLocation.QR, TransactionLocation.GPS, TransactionLocation.FILE])
    def test_conditional_traceability(  # noqa: PLR0913 Too many arguments in function definition
        self,
        location: TransactionLocation,
        client: APIClient,
        geo_json_file: BufferedReader,
        mock_default_storage: MagicMock,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "location": location,
            "latitude": 0,
            "longitude": 0,
            "is_buying_from_farmer": True,
        }

        if location in {TransactionLocation.FILE, TransactionLocation.QR}:
            request_data["location_file"] = geo_json_file
            mock_default_storage.return_value = Mock()

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

        transaction = Transaction.objects.get(pk=response_json["data"]["id"])

        assert transaction.traceability == TransactionTraceability.CONDITIONAL

    def test_map_point_partial_traceability(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)
        client.login(UserFactory.create())
        request_data = {
            "commodity_id": str(CommodityFactory.create().id),
            "volume": 1,
            "location": TransactionLocation.MANUAL,
            "farm_latitude": 1,
            "farm_longitude": 1,
            "is_buying_from_farmer": True,
        }

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")

        # Assert
        assert response.status_code == HTTPStatus.OK, response.json()
        transaction = Transaction.objects.get(pk=response.json()["data"]["id"])
        assert transaction.traceability == TransactionTraceability.PARTIAL

    @pytest.mark.parametrize("missing", ["NIPr_CICC", "GLN_Parcelle", "Lien_GS1_Parcelle", "geometry"])
    def test_cicc_qr_incomplete(self, missing: str, client: APIClient, cicc_geo_json_file: BufferedReader) -> None:
        # Arrange
        data = json.load(cicc_geo_json_file)
        feature = data["features"][0]
        if missing == "geometry":
            feature["geometry"]["coordinates"] = [feature["geometry"]["coordinates"][0][:3]]
        else:
            del feature["properties"][missing]
        client.login(UserFactory.create())
        request_data = {
            "commodity_id": str(CommodityFactory.create().id),
            "volume": 1,
            "location": TransactionLocation.QR,
            "qr_source": "cicc",
            "location_file": io.BytesIO(json.dumps(data).encode()),
            "is_buying_from_farmer": True,
        }

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert "CICC" in response.json()["message"]
        assert not Transaction.objects.exists()

    def test_cicc_geojson_recognised_without_qr_source(
        self, client: APIClient, cicc_geo_json_file: BufferedReader, mock_default_storage: MagicMock
    ) -> None:
        # Arrange: the iOS app sends the CICC GeoJSON as a plain QR location
        mock_default_storage.return_value = Mock()
        client.login(UserFactory.create())
        request_data = {
            "commodity_id": str(CommodityFactory.create().id),
            "volume": 1,
            "location": TransactionLocation.QR,
            "location_file": cicc_geo_json_file,
            "is_buying_from_farmer": True,
        }

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")

        # Assert
        assert response.status_code == HTTPStatus.OK, response.json()
        transaction = Transaction.objects.get(pk=response.json()["data"]["id"])
        assert transaction.traceability == TransactionTraceability.FULL

    def test_cicc_keys_without_source_mark_stay_generic_qr(
        self, client: APIClient, cicc_geo_json_file: BufferedReader, mock_default_storage: MagicMock
    ) -> None:
        # Arrange
        data = json.load(cicc_geo_json_file)
        del data["features"][0]["properties"]["Source"]
        mock_default_storage.return_value = Mock()
        client.login(UserFactory.create())
        request_data = {
            "commodity_id": str(CommodityFactory.create().id),
            "volume": 1,
            "location": TransactionLocation.QR,
            "location_file": io.BytesIO(json.dumps(data).encode()),
            "is_buying_from_farmer": True,
        }

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")

        # Assert
        assert response.status_code == HTTPStatus.OK, response.json()
        transaction = Transaction.objects.get(pk=response.json()["data"]["id"])
        assert transaction.traceability == TransactionTraceability.CONDITIONAL

    def test_cicc_qr_source_needs_qr_location(self, client: APIClient) -> None:
        # Arrange
        client.login(UserFactory.create())
        request_data = {
            "commodity_id": str(CommodityFactory.create().id),
            "volume": 1,
            "location": TransactionLocation.GPS,
            "qr_source": "cicc",
            "farm_latitude": 1,
            "farm_longitude": 1,
            "is_buying_from_farmer": True,
        }

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST

    def test_partial_traceability(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

        transaction = Transaction.objects.get(pk=response_json["data"]["id"])

        assert transaction.traceability == TransactionTraceability.PARTIAL

    def test_incomplete_traceability(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": False,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

        transaction = Transaction.objects.get(pk=response_json["data"]["id"])

        assert transaction.traceability == TransactionTraceability.INCOMPLETE

    def test_no_location(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

        transaction = Transaction.objects.get(pk=response_json["data"]["id"])

        assert transaction.location is None
        assert transaction.transaction_latitude is None
        assert transaction.transaction_longitude is None

    def test_balance_already_exists(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        initial_volume = 100
        balance = BalanceFactory.create(user=user, commodity=commodity, volume=initial_volume)

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

        balance.refresh_from_db()
        assert balance.volume == initial_volume + request_data["volume"]  # type: ignore

    def test_create_recipient_and_send_invite_email(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
        mock_create_username: MagicMock,
        mock_invite_email: MagicMock,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
            "recipient": json.dumps({"email": USER_EMAIL}),
        }

        mock_create_username.return_value = "John Doe"

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="json")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

        transaction = Transaction.objects.get(pk=response_json["data"]["id"])

        assert transaction.buyer_id == user.id

        mock_invite_email.assert_called_once_with(
            recipients=[USER_EMAIL],
            subject=f"Welcome to {brand.NAME}!",
            message=f"You have been invited to {brand.NAME}!",
        )

    def test_find_recipient_with_email(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
        mock_invite_email: MagicMock,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        GadgetFactory.create(type=GadgetType.EMAIL, identifier=USER_EMAIL)

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
            "recipient": json.dumps({"email": USER_EMAIL}),
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="json")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

        transaction = Transaction.objects.get(pk=response_json["data"]["id"])

        assert transaction.buyer_id == user.id

        mock_invite_email.assert_not_called()

    def test_create_recipient_and_send_invite_phone(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
        mock_create_username: MagicMock,
        mock_invite_sms: MagicMock,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
            "recipient": json.dumps({"phone": USER_PHONE}),
        }

        mock_create_username.return_value = "John Doe"

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="json")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

        transaction = Transaction.objects.get(pk=response_json["data"]["id"])

        assert transaction.buyer_id == user.id

        mock_invite_sms.assert_called_once_with(
            recipient=USER_PHONE.lstrip("+"),
            message=f"You have been invited to {brand.NAME}!",
        )

    def test_find_recipient_with_phone(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
        mock_invite_sms: MagicMock,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
            "recipient": json.dumps({"phone": USER_PHONE}),
        }

        sanitized_request = TransactionProducerCreateRequest(**request_data)  # type: ignore

        GadgetFactory.create(type=GadgetType.PHONE, identifier=sanitized_request.recipient.phone)  # type: ignore

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="json")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

        transaction = Transaction.objects.get(pk=response_json["data"]["id"])

        assert transaction.buyer_id == user.id

        mock_invite_sms.assert_not_called()

    def test_no_location_type(
        self,
        client: APIClient,
        geo_json_file: BufferedReader,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "latitude": 0,
            "longitude": 0,
            "location_file": geo_json_file,
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json == snapshot

    def test_qr_file_invalid_syntax(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        bad_file = io.BytesIO(b"not-json")

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "location": TransactionLocation.QR,
            "location_file": bad_file.read(),
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json == snapshot

    def test_farm_latitude_without_longitude(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "farm_latitude": 0,
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json == snapshot

    def test_farm_longitude_without_latitude(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "farm_longitude": 0,
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json == snapshot

    def test_invalid_latitude_boundary(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "transaction_latitude": 91,  # Invalid latitude
            "transaction_longitude": 0,
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json == snapshot

    def test_invalid_longitude_boundary(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "transaction_latitude": 0,
            "transaction_longitude": 181,  # Invalid longitude
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json == snapshot

    def test_recipient_invalid_multiple_fields(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "recipient": json.dumps({"email": "test@example.com", "phone": "1234567890"}),
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="json")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json == snapshot

    def test_latitude_boundary_minus_90(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "transaction_latitude": -90,  # Valid boundary
            "transaction_longitude": 0,
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

    def test_latitude_boundary_90(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "transaction_latitude": 90,  # Valid boundary
            "transaction_longitude": 0,
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

    def test_longitude_boundary_minus_180(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "transaction_latitude": 0,
            "transaction_longitude": -180,  # Valid boundary
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

    def test_longitude_boundary_180(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "transaction_latitude": 0,
            "transaction_longitude": 180,  # Valid boundary
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json
        assert response_json == snapshot(exclude=props("id"))

    def test_recipient_not_implemented_error(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        # This will trigger the NotImplementedError in the recipient validator
        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "recipient": 123,  # Invalid type that's not None or str
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="json")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR, response_json
        assert response_json == snapshot

    def test_latitude_without_longitude(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "location": TransactionLocation.MANUAL,
            "transaction_latitude": 0,
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json == snapshot

    def test_longitude_without_latitude(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "location": TransactionLocation.MANUAL,
            "transaction_longitude": 0,
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json == snapshot

    def test_commodity_does_not_exist(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)
        user = UserFactory.create()
        request_data = {
            "commodity_id": "12345678-1234-1234-1234-123456789012",
            "volume": 1,
            "is_buying_from_farmer": True,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.NOT_FOUND, response_json
        assert response_json == snapshot

    def test_unauthorized(self, client: APIClient, snapshot: SnapshotAssertion) -> None:
        # Act
        response = client.get(path=self.URL)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.UNAUTHORIZED, response_json
        assert response_json == snapshot

    def test_forbidden(self, client: APIClient, snapshot: SnapshotAssertion) -> None:
        # Arrange
        user = UserFactory.create(with_gadgets=False)
        client.login(user)

        # Act
        response = client.get(path=self.URL)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.FORBIDDEN, response_json
        assert response_json == snapshot

    def test_user_deleted(self, client: APIClient, snapshot: SnapshotAssertion) -> None:
        # Arrange
        user = UserFactory.create(is_deleted=True)
        client.login(user)

        # Act
        response = client.get(path=self.URL)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.UNAUTHORIZED, response_json
        assert response_json == snapshot

    def test_location_file_missing_for_qr(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
            "location": TransactionLocation.QR,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="json")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json == snapshot

    def test_location_file_missing_for_file(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
            "location": TransactionLocation.FILE,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="json")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json == snapshot

    def test_location_file_bare_feature(
        self,
        client: APIClient,
        geo_feature_file: BufferedReader,
        mock_default_storage: MagicMock,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        saved_contents: list[bytes] = []
        mock_default_storage.save.side_effect = lambda _, file: saved_contents.append(file.read())

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
            "location": TransactionLocation.QR,
            "location_file": geo_feature_file,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data, format="multipart")
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.OK, response_json

        stored = json.loads(saved_contents[0].decode())
        assert stored["type"] == "FeatureCollection"
        assert len(stored["features"]) == 1

    def test_location_file_invalid_json(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        invalid_json_file = io.BytesIO(b'{"invalid": "json"')
        invalid_json_file.name = "invalid.json"

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
            "location": TransactionLocation.QR,
            "location_file": invalid_json_file,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json == snapshot

    def test_location_file_invalid_geojson(
        self,
        client: APIClient,
        freezer: FrozenDateTimeFactory,
        snapshot: SnapshotAssertion,
    ) -> None:
        # Arrange
        freezer.move_to(DEFAULT_DATETIME)

        user = UserFactory.create()
        commodity = CommodityFactory.create()

        invalid_geojson_file = io.BytesIO(b'{"valid": "json", "but": "not_geojson"}')
        invalid_geojson_file.name = "invalid_geojson.json"

        request_data = {
            "commodity_id": str(commodity.id),
            "volume": 1,
            "is_buying_from_farmer": True,
            "location": TransactionLocation.QR,
            "location_file": invalid_geojson_file,
        }

        client.login(user)

        # Act
        response = client.post(path=self.URL, data=request_data)
        response_json = response.json()

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST, response_json
        assert response_json == snapshot
