"""Tests for the coordinated_workers.helpers module."""

import pytest

from coordinated_workers.helpers import VALID_CLIENT_MAX_BODY_SIZE_REGEX


@pytest.mark.parametrize(
    "client_max_body_size",
    ["0", "512k", "512K", "1m", "10m", "10M", "1g"],
)
def test_valid_client_max_body_size(client_max_body_size):
    """Valid values for the client_max_body_size directive match the regex."""
    # GIVEN a client_max_body_size value in valid nginx size syntax (or "0")
    # WHEN it is matched against the validation regex
    # THEN it matches
    assert VALID_CLIENT_MAX_BODY_SIZE_REGEX.match(client_max_body_size)


@pytest.mark.parametrize(
    "client_max_body_size",
    ["100", "10MB", "m", "1 m", "", "-1m", "1.5m"],
)
def test_invalid_client_max_body_size(client_max_body_size):
    """Invalid values for the client_max_body_size directive do not match the regex."""
    # GIVEN a client_max_body_size value that nginx would reject or misinterpret
    # WHEN it is matched against the validation regex
    # THEN it does not match
    assert not VALID_CLIENT_MAX_BODY_SIZE_REGEX.match(client_max_body_size)
