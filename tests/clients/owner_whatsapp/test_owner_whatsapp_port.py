"""Owner WhatsApp port (#124): the fake records sends idempotently, verifies signatures, parses
its webhook body and serves media; the factory refuses the fake outside development and test."""

from __future__ import annotations

import json

import pytest

from app.clients.owner_whatsapp.base import (
    InboundParseError,
    OwnerWhatsApp,
    OwnerWhatsAppError,
    TemplateButton,
)
from app.clients.owner_whatsapp.factory import build_owner_whatsapp
from app.clients.owner_whatsapp.fake import SIGNATURE_HEADER, FakeOwnerWhatsApp
from app.core.config import Settings
from app.core.constants import AppEnv
from app.core.exceptions import ConfigError
from app.core.owner_whatsapp_constants import InboundKind

pytestmark = pytest.mark.usefixtures("whatsapp_feature_enabled")


def _settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def _body(*messages: dict[str, object]) -> bytes:
    return json.dumps({"messages": list(messages)}).encode()


async def test_templates_and_text_are_recorded_once_per_key() -> None:
    fake = FakeOwnerWhatsApp()
    port: OwnerWhatsApp = fake
    button = TemplateButton(id="opaque-token-1", title="Approve")
    first = await port.send_template(
        "+919820012345", "link_code", ["123456"], [button], language="en", idempotency_key="k1"
    )
    again = await port.send_template(
        "+919820012345", "link_code", ["123456"], [button], language="en", idempotency_key="k1"
    )
    text = await port.send_text_in_window("+919820012345", "hello", idempotency_key="k2")
    assert first == again
    assert text != first
    assert len(fake.sent) == 2
    assert fake.sent[0].template == "link_code"
    assert fake.sent[0].params == ("123456",)
    assert fake.sent[0].buttons == (button,)
    assert fake.sent[1].text == "hello"


async def test_a_failure_is_raised_once_and_nothing_is_recorded() -> None:
    fake = FakeOwnerWhatsApp(fail_next=OwnerWhatsAppError("down", retryable=True))
    with pytest.raises(OwnerWhatsAppError):
        await fake.send_text_in_window("+919820012345", "x", idempotency_key="k")
    assert fake.sent == []
    await fake.send_text_in_window("+919820012345", "x", idempotency_key="k")
    assert len(fake.sent) == 1


def test_signatures_are_checked_over_the_raw_body() -> None:
    fake = FakeOwnerWhatsApp(secret=b"synthetic-secret")
    body = _body(
        {
            "id": "wamid.1",
            "from": "+919820012345",
            "type": "text",
            "text": "hi",
            "timestamp": "2026-12-12T10:00:00+00:00",
        }
    )
    assert fake.verify_webhook(fake.signed_headers(body), body)
    assert fake.verify_webhook({SIGNATURE_HEADER.upper(): fake.sign(body)}, body)
    assert not fake.verify_webhook(fake.signed_headers(body), body + b" ")
    assert not fake.verify_webhook({}, body)
    assert not fake.verify_webhook({SIGNATURE_HEADER: "sha256=" + "0" * 64}, body)
    other = FakeOwnerWhatsApp(secret=b"another-secret")
    assert not other.verify_webhook(fake.signed_headers(body), body)


def test_inbound_messages_are_normalised() -> None:
    fake = FakeOwnerWhatsApp()
    events = fake.parse_inbound(
        _body(
            {
                "id": "wamid.1",
                "from": "+919820012345",
                "type": "text",
                "text": "hi",
                "timestamp": "2026-12-12T10:00:00+00:00",
            },
            {
                "id": "wamid.2",
                "from": "+919820012345",
                "type": "media",
                "media": {"id": "m-1", "mime_type": "audio/ogg"},
                "timestamp": "2026-12-12T10:00:01+00:00",
            },
            {
                "id": "wamid.3",
                "from": "+919820012345",
                "type": "button",
                "button_id": "opaque-token-1",
                "timestamp": "2026-12-12T10:00:02+00:00",
            },
            {
                "id": "wamid.4",
                "from": "+919820012345",
                "type": "reaction",
                "timestamp": "2026-12-12T10:00:03+00:00",
            },
        )
    )
    assert [e.kind for e in events] == [
        InboundKind.TEXT,
        InboundKind.MEDIA,
        InboundKind.BUTTON,
        InboundKind.OTHER,
    ]
    assert events[0].text == "hi"
    assert events[1].media is not None
    assert events[1].media.media_id == "m-1"
    assert events[2].button_id == "opaque-token-1"


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        json.dumps({"messages": "x"}).encode(),
        _body(
            {
                "id": "wamid.1",
                "from": "12345",
                "type": "text",
                "timestamp": "2026-12-12T10:00:00+00:00",
            }
        ),
        _body(
            {
                "id": "",
                "from": "+919820012345",
                "type": "text",
                "timestamp": "2026-12-12T10:00:00+00:00",
            }
        ),
        _body({"id": "wamid.1", "from": "+919820012345", "type": "text", "timestamp": "soon"}),
    ],
)
def test_malformed_bodies_are_refused(body: bytes) -> None:
    with pytest.raises(InboundParseError):
        FakeOwnerWhatsApp().parse_inbound(body)


async def test_media_is_served_by_id() -> None:
    fake = FakeOwnerWhatsApp()
    fake.add_media("m-1", b"OggS", "audio/ogg")
    content = await fake.download_media("m-1")
    assert (content.data, content.mime_type) == (b"OggS", "audio/ogg")
    with pytest.raises(OwnerWhatsAppError) as raised:
        await fake.download_media("m-2")
    assert raised.value.retryable is False


def test_none_turns_the_channel_off() -> None:
    assert build_owner_whatsapp(_settings(app_env=AppEnv.PRODUCTION)) is None
    assert build_owner_whatsapp(_settings(app_env=AppEnv.TEST)) is None


def test_fake_in_dev_and_test_uses_the_configured_secret() -> None:
    port = build_owner_whatsapp(
        _settings(
            app_env=AppEnv.DEVELOPMENT,
            owner_whatsapp_provider="fake",
            owner_whatsapp_webhook_secret="synthetic-secret",
        )
    )
    assert isinstance(port, FakeOwnerWhatsApp)
    assert port.secret == b"synthetic-secret"


@pytest.mark.parametrize("env", [AppEnv.STAGING, AppEnv.PRODUCTION])
def test_ac5_fake_refused_in_prod(env: AppEnv) -> None:
    with pytest.raises(ConfigError):
        build_owner_whatsapp(_settings(app_env=env, owner_whatsapp_provider="fake"))


def test_an_unknown_provider_is_refused() -> None:
    with pytest.raises(ConfigError):
        build_owner_whatsapp(_settings(app_env=AppEnv.TEST, owner_whatsapp_provider="meta"))
