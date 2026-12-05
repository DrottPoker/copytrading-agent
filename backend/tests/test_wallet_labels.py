from app.schemas.wallet import WalletCreate, WalletUpdate
from app.services.wallet_labels import (
    MAX_WALLET_LABEL_LENGTH,
    unique_wallet_label,
    wallet_label_variants,
)

ADDRESS = "0x84b2b687df7c99702e887849f8d99bfb0fed12f2"


def test_a_free_label_is_kept() -> None:
    assert unique_wallet_label("Hyperdash profitable #51", ADDRESS, set()) == (
        "Hyperdash profitable #51"
    )


def test_a_taken_label_gets_the_address_tail() -> None:
    taken = {"Hyperdash profitable #51"}

    assert unique_wallet_label("Hyperdash profitable #51", ADDRESS, taken) == (
        "Hyperdash profitable #51 (12f2)"
    )


def test_the_address_tail_grows_until_the_label_is_free() -> None:
    taken = {"HL screen #7", "HL screen #7 (12f2)"}

    assert unique_wallet_label("HL screen #7", ADDRESS, taken) == "HL screen #7 (0fed12f2)"


def test_variants_end_with_the_full_address_and_fit_the_label_length() -> None:
    variants = wallet_label_variants("x" * 200, ADDRESS.upper().replace("0X", "0x"))

    assert variants[0] == "x" * MAX_WALLET_LABEL_LENGTH
    assert variants[-1].endswith(f" ({ADDRESS[2:]})")
    assert all(len(variant) <= MAX_WALLET_LABEL_LENGTH for variant in variants)
    assert len(set(variants)) == len(variants)


def test_wallet_payloads_trim_labels_and_drop_blank_ones() -> None:
    assert WalletCreate(address=ADDRESS, label="  Desk  ").label == "Desk"
    assert WalletCreate(address=ADDRESS, label="   ").label is None
    assert WalletUpdate(label=" Desk ").label == "Desk"
    assert WalletUpdate(label="").label is None
