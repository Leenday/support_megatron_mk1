"""The health check (#83): 200 only when a request can become a ticket now, else 503."""

import pytest
from django.db import DatabaseError
from django.urls import reverse

from megatron.departments import load_departments
from megatron.llm import BackendError, FakeExtractor
from support.models import Department
from support.services import import_departments

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def service(departments_path, monkeypatch):
    import_departments(load_departments(departments_path))
    monkeypatch.setattr("support.services.default_extractor", FakeExtractor)


def test_ok_needs_no_login(client):
    response = client.get(reverse("health"))
    assert response.status_code == 200
    assert response.json() | {"backend": "-"} == {
        "status": "ok",
        "database": "ok",
        "model": "ok",
        "backend": "-",
    }
    assert response["Cache-Control"] == "no-store"


class Unreachable(FakeExtractor):
    def ping(self) -> None:
        raise BackendError("https://api.openai.com/v1: APIConnectionError")


class Hanging(FakeExtractor):
    def ping(self) -> None:
        raise TimeoutError("timed out")  # stands for an HTTP client's own error


@pytest.mark.parametrize(
    ("extractor", "model"),
    [(Unreachable, "https://api.openai.com/v1: APIConnectionError"), (Hanging, "TimeoutError")],
)
def test_model_down_is_503(client, monkeypatch, extractor, model):
    monkeypatch.setattr("support.services.default_extractor", extractor)
    response = client.get(reverse("health"))
    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert response.json()["database"] == "ok"
    assert response.json()["model"] == model


def test_database_down_is_503_and_skips_the_model(client, monkeypatch):
    def broken():
        raise DatabaseError("connection refused")

    monkeypatch.setattr("support.services.departments_config", broken)
    response = client.get(reverse("health"))
    assert response.status_code == 503
    assert response.json()["database"] == "DatabaseError"
    assert response.json()["model"] == "not checked"


def test_no_fallback_department_is_503(client):
    Department.objects.filter(fallback=True).update(active=False)
    response = client.get(reverse("health"))
    assert response.status_code == 503
    assert response.json()["database"] == "invalid departments"
