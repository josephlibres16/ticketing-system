import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.db import get_db
from app.main import create_app
from tests.conftest import make_eml


@pytest.fixture
def client(engine, db):
    app = create_app()
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override():
        with Session() as s:
            yield s

    app.dependency_overrides[get_db] = override
    return TestClient(app)


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"


def test_dev_ingest(client):
    r = client.post("/dev/ingest", files={"file": ("a.eml", make_eml(subject="vpn network error access"), "message/rfc822")})
    assert r.status_code == 200
    body = r.json()
    assert body["action"] == "created" and body["department"] == "IT"
    r2 = client.post("/dev/ingest", files={"file": ("a.eml", make_eml(subject="vpn network error access"), "message/rfc822")})
    assert r2.json()["action"] == "duplicate"
