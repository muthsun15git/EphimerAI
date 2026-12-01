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


async def test_update_meta_merges_onto_the_current_row_not_a_stale_copy(db, settings, user_id):
    """Regression: a slow caller (the Test button) loaded a connection, a background sync saved its result in
    between, and the caller's save then wiped that result out because it merged onto its stale in-session copy."""
    vault = Vault(settings.vault_key)
    async with db.sessionmaker() as setup:
        await vault.put(setup, user_id, "connection", "onedrive:x", {"s": 1}, {"label": "X"})

    async with db.sessionmaker() as slow:
        await vault.info(slow, user_id, "connection")  # the slow caller loads the row first...
        async with db.sessionmaker() as background:  # ...while a background job saves its own result
            await vault.update_meta(background, user_id, "connection", "onedrive:x", sync={"state": "done", "added": 2})
        await vault.update_meta(slow, user_id, "connection", "onedrive:x", test={"ok": True})  # ...then the slow one saves

    async with db.sessionmaker() as check:
        meta = (await vault.info(check, user_id, "connection"))[0].meta
    assert meta == {"label": "X", "sync": {"state": "done", "added": 2}, "test": {"ok": True}}


async def test_concurrent_meta_updates_do_not_lose_each_other(db, settings, user_id):
    import asyncio

    vault = Vault(settings.vault_key)
    async with db.sessionmaker() as setup:
        await vault.put(setup, user_id, "connection", "c:1", {}, {})

    async def writer(key: str) -> None:
        async with db.sessionmaker() as s:
            await vault.update_meta(s, user_id, "connection", "c:1", **{key: True})

    await asyncio.gather(*(writer(f"k{i}") for i in range(12)))
    async with db.sessionmaker() as check:
        assert set((await vault.info(check, user_id, "connection"))[0].meta) == {f"k{i}" for i in range(12)}
