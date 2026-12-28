from typing import Any

import pytest

from gmap.adapters.secrets import SecretVault

KEY = "sk-secret-123"


class FakeTable:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}

    def put_item(self, Item: dict[str, Any]) -> None:
        self.items[(Item["pk"], Item["sk"])] = Item

    def get_item(self, Key: dict[str, str], **_: Any) -> dict[str, Any]:
        item = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": item} if item else {}


class FakeKms:
    """Seals a secret to its encryption context, as KMS does."""

    def __init__(self) -> None:
        self.contexts: list[dict[str, str]] = []

    def encrypt(self, KeyId: str, Plaintext: bytes, EncryptionContext: dict[str, str]):
        self.contexts.append(EncryptionContext)
        owner = EncryptionContext["owner"].encode()
        return {"CiphertextBlob": b"sealed:" + owner + b":" + Plaintext[::-1]}

    def decrypt(self, CiphertextBlob: bytes, EncryptionContext: dict[str, str]):
        _, owner, secret = CiphertextBlob.split(b":", 2)
        if owner != EncryptionContext["owner"].encode():
            raise PermissionError("InvalidCiphertextException")
        return {"Plaintext": secret[::-1]}


def vault() -> tuple[SecretVault, FakeTable, FakeKms]:
    table, kms = FakeTable(), FakeKms()
    return SecretVault(table, kms, "key-id"), table, kms


def test_a_saved_key_is_stored_encrypted_and_comes_back_whole():
    v, table, _ = vault()
    v.save("USER#u1", "deepseek", KEY)

    stored = table.items[("USER#u1", "KEY#deepseek")]
    assert KEY.encode() not in stored["ciphertext"]
    assert v.load("USER#u1", "deepseek") == KEY


def test_the_owner_is_part_of_what_is_encrypted():
    v, _, kms = vault()
    v.save("USER#u1", "deepseek", KEY)
    assert kms.contexts == [{"owner": "USER#u1"}]


def test_one_users_key_cannot_be_opened_as_another_users():
    v, table, _ = vault()
    v.save("USER#u1", "deepseek", KEY)
    table.items[("USER#u2", "KEY#deepseek")] = table.items[("USER#u1", "KEY#deepseek")]
    with pytest.raises(PermissionError):
        v.load("USER#u2", "deepseek")


def test_loading_a_key_that_was_never_saved_says_so():
    v, _, _ = vault()
    with pytest.raises(LookupError):
        v.load("USER#u1", "deepseek")


def test_has_tells_whether_a_key_is_saved_without_opening_it():
    v, _, _ = vault()
    assert not v.has("USER#u1", "deepseek")
    v.save("USER#u1", "deepseek", KEY)
    assert v.has("USER#u1", "deepseek")
    assert not v.has("USER#u2", "deepseek")
