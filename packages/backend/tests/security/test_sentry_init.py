"""
Sentry start-up regression (2026-12-15): with DEBUG=false the Sentry block ran
for the first time and crashed the container (sentry-sdk 3.x API change).
CI runs with DEBUG defaulting to True, so the block was never exercised —
these tests call the exact production initialiser.
"""

import sentry_sdk

from app.core import sentry_setup


DUMMY_DSN = "https://public@o0.ingest.sentry.io/0"  # never contacted: no event is sent


def test_installed_sentry_sdk_major_is_pinned():
    assert sentry_sdk.VERSION.split(".")[0] == "2", (
        f"sentry-sdk {sentry_sdk.VERSION}: init_sentry() is written for 2.x "
        "(3.x removed transaction_style/profiles_sample_rate/send_default_pii)"
    )


def test_production_initialiser_succeeds_with_installed_sdk():
    try:
        ok = sentry_setup.init_sentry(
            dsn=DUMMY_DSN, environment="test", release="test", before_send=lambda e, h: e
        )
        assert ok is True
        assert sentry_sdk.get_client().is_active()
        assert sentry_sdk.get_client().options["send_default_pii"] is False
        # Frame locals (new_password, code, reset_token...) never leave the server.
        assert sentry_sdk.get_client().options["include_local_variables"] is False
    finally:
        sentry_sdk.get_client().close()
        # Reset to a disabled client. dsn="" is required: a bare init() falls
        # back to the SENTRY_DSN env var (set to a placeholder in some envs).
        sentry_sdk.init(dsn="")


def test_initialiser_never_raises(monkeypatch):
    def boom(**_kwargs):
        raise TypeError("unexpected keyword argument 'transaction_style'")

    monkeypatch.setattr(sentry_sdk, "init", boom)
    assert sentry_setup.init_sentry(
        dsn=DUMMY_DSN, environment="test", release=None, before_send=lambda e, h: e
    ) is False
