import pytest
from cryptography.fernet import Fernet

from app.config import Settings
from app.db import Database
from app.models import User


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        app_secret="test-secret",
        vault_key=Fernet.generate_key().decode(),
        access_code="letmein",
        data_dir=tmp_path,
        frontend_dist="",
        connectors_enabled=False,
        public_url="http://testserver",
        require_registration=False,  # the existing suites use the access code as a plain owner sign-in
    )


@pytest.fixture
async def db(settings):
    database = Database(settings)
    await database.create_all()
    yield database
    await database.dispose()


@pytest.fixture
async def user_id(db) -> str:
    async with db.sessionmaker() as s:
        user = User(display_name="Test")
        s.add(user)
        await s.commit()
        return user.id
