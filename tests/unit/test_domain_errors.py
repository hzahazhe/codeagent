"""Tests for domain errors."""

from repoforge_core.shared.domain.errors import (
    ConflictError,
    DomainError,
    NotFoundError,
    UnauthorizedError,
    ValidationError,
)


def test_domain_error_code() -> None:
    assert DomainError().code == "domain_error"


def test_not_found_error_code() -> None:
    assert NotFoundError().code == "not_found"


def test_validation_error_code() -> None:
    assert ValidationError().code == "validation_error"


def test_conflict_error_code() -> None:
    assert ConflictError().code == "conflict"


def test_unauthorized_error_code() -> None:
    assert UnauthorizedError().code == "unauthorized"


def test_domain_error_with_message() -> None:
    err = DomainError("something went wrong")
    assert str(err) == "something went wrong"


def test_not_found_error_with_message() -> None:
    err = NotFoundError("User not found")
    assert str(err) == "User not found"
