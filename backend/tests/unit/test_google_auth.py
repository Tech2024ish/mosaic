from app.services.google_auth_service import (
    create_google_state,
    new_oauth_nonce,
    validate_google_state,
)


def test_google_oauth_state_is_signed_and_validated() -> None:
    nonce = new_oauth_nonce()
    state = create_google_state(nonce)

    assert validate_google_state(state, nonce)
    assert not validate_google_state(f"{state}tampered", nonce)


def test_google_oauth_state_is_bound_to_the_starting_browser() -> None:
    state = create_google_state(new_oauth_nonce())

    # A callback replayed in another browser has no cookie, or a different nonce.
    assert not validate_google_state(state, None)
    assert not validate_google_state(state, new_oauth_nonce())


def test_google_oauth_state_rejects_unrelated_values() -> None:
    nonce = new_oauth_nonce()
    assert not validate_google_state("", nonce)
    assert not validate_google_state("not-a-google-state", nonce)
