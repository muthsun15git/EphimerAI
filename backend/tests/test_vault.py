import pytest
from cryptography.fernet import Fernet

from app.security.vault import Vault, VaultError


async def test_put_get_roundtrip_and_info_hides_secret(db, settings, user_id):
    vault = Vault(settings.vault_key)
    async with db.sessionmaker() as s:
        await vault.put(s, user_id, "provider", "openai", {"api_key": "sk-123"}, {"label": "OpenAI"})
        assert await vault.get(s, user_id, "provider", "openai") == {"api_key": "sk-123"}

        infos = await vault.info(s, user_id)
        assert [(i.kind, i.name, i.meta) for i in infos] == [("provider", "openai", {"label": "OpenAI"})]

        await vault.put(s, user_id, "provider", "openai", {"api_key": "sk-456"})
        assert (await vault.get(s, user_id, "provider", "openai"))["api_key"] == "sk-456"
        assert (await vault.info(s, user_id))[0].meta == {"label": "OpenAI"}

        assert await vault.delete(s, user_id, "provider", "openai")
        assert await vault.get(s, user_id, "provider", "openai") is None


async def test_rotation_keeps_secrets_readable(db, settings, user_id):
    old = Vault(settings.vault_key)
    async with db.sessionmaker() as s:
        await old.put(s, user_id, "oauth", "google", {"refresh_token": "r1"})

        new_key = Fernet.generate_key().decode()
        rotated = Vault(f"{new_key},{settings.vault_key}")
        assert await rotated.rotate(s) == 1

        assert await Vault(new_key).get(s, user_id, "oauth", "google") == {"refresh_token": "r1"}


def test_wrong_key_and_missing_key():
    token = Vault(Fernet.generate_key().decode()).encrypt({"a": 1})
    with pytest.raises(VaultError):
        Vault(Fernet.generate_key().decode()).decrypt(token)
    with pytest.raises(VaultError):
        Vault("")
    with pytest.raises(VaultError):
        Vault("not-a-key")
