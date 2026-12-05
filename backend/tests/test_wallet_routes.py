from fastapi import status
from sqlalchemy.exc import IntegrityError

from app.api.routes_wallets import wallet_error, wallet_integrity_error
from app.services.wallet_cleanup_service import WalletDataProtectedError
from app.services.wallet_labels import WalletLabelTakenError


def test_wallet_error_maps_protected_delete_to_conflict() -> None:
    error = WalletDataProtectedError({"0x" + "a" * 40: ("open_trading_position",)})

    response = wallet_error(error)

    assert response.status_code == status.HTTP_409_CONFLICT
    assert "open_trading_position" in response.detail


def test_wallet_error_maps_a_taken_label_to_conflict() -> None:
    response = wallet_error(WalletLabelTakenError("HL screen #7"))

    assert response.status_code == status.HTTP_409_CONFLICT
    assert "HL screen #7" in response.detail


def test_wallet_integrity_error_names_the_broken_unique_rule() -> None:
    label_conflict = IntegrityError(
        "insert", {}, Exception('duplicate key violates "ux_watched_wallets_label"')
    )
    address_conflict = IntegrityError(
        "insert", {}, Exception('duplicate key violates "watched_wallets_address_key"')
    )

    assert wallet_integrity_error(label_conflict).detail == "Another wallet already has this name."
    assert wallet_integrity_error(address_conflict).detail == "Wallet already exists."
