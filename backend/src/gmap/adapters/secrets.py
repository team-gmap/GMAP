from typing import Any


class SecretVault:
    """Model keys and company credentials: KMS-encrypted and bound to their owner.

    `owner` is "USER#<sub>" or "ORG#<company id>". The owner is part of the encryption context,
    so a ciphertext copied into another owner's record cannot be decrypted.
    """

    def __init__(self, table: Any, kms: Any, kms_key_id: str) -> None:
        self._table, self._kms, self._kms_key_id = table, kms, kms_key_id

    def save(self, owner: str, provider: str, secret: str) -> None:
        blob = self._kms.encrypt(
            KeyId=self._kms_key_id,
            Plaintext=secret.encode(),
            EncryptionContext={"owner": owner},
        )["CiphertextBlob"]
        self._table.put_item(Item={"pk": owner, "sk": f"KEY#{provider}", "ciphertext": blob})

    def has(self, owner: str, provider: str) -> bool:
        """Whether a key is saved. Reads no secret and calls no KMS."""
        item = self._table.get_item(
            Key={"pk": owner, "sk": f"KEY#{provider}"}, ProjectionExpression="sk"
        ).get("Item")
        return bool(item)

    def load(self, owner: str, provider: str) -> str:
        """Raises LookupError if none is saved. Call it only inside the step that uses the key."""
        item = self._table.get_item(Key={"pk": owner, "sk": f"KEY#{provider}"}).get("Item")
        if not item:
            raise LookupError(f"no {provider} key saved")
        plain = self._kms.decrypt(
            CiphertextBlob=bytes(item["ciphertext"]), EncryptionContext={"owner": owner}
        )
        return plain["Plaintext"].decode()
