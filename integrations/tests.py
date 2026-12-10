from datetime import UTC, datetime
from unittest.mock import patch

import pytest
import requests
from django.test import override_settings

from integrations.base import GeocodeResult, MessagingProvider, SendResult
from integrations.chained import ChainedMessagingProvider
from integrations.google_maps import GoogleMapsProvider
from integrations.infobip import InfobipProvider, SmsProvider, ViberProvider
from integrations.metering import (
    MeteringMapsProvider,
    MeteringMessagingProvider,
    MeteringRoutesProvider,
)
from integrations.models import (
    METRIC_MAPS_GEOCODE,
    METRIC_MAPS_ROUTE,
    METRIC_SMS,
    METRIC_VIBER,
    GeocodeCache,
    ProviderUsage,
    usage_period,
)
from integrations.providers import get_maps_provider, get_messaging_provider
from integrations.testing import FakeMapsProvider, FakeMessagingProvider
from integrations.usage import quota_summary


@pytest.mark.django_db
@override_settings(MAPS_PROVIDER="integrations.testing.FakeMapsProvider")
def test_cache_prevents_second_provider_call():
    """AC#6: одинаковый адрес второй раз берётся из кэша, провайдер не вызывается."""
    FakeMapsProvider.calls = 0
    provider = get_maps_provider()

    first = provider.geocode("Knez Mihailova 6, Beograd")
    second = provider.geocode("  knez   mihailova 6,  BEOGRAD ")  # тот же ключ после нормализации

    assert first == second
    assert FakeMapsProvider.calls == 1
    assert GeocodeCache.objects.count() == 1


# --- Quota metering (free-tier counters) ---


class _Inner:
    """Минимальные фейки провайдеров для проверки обёрток-счётчиков."""

    def geocode(self, address):
        return GeocodeResult(1.0, 2.0, address, "")

    def route_duration_seconds(self, *a, **k):
        return 600

    def __init__(self, send_result=None):
        self._send_result = send_result

    def send_text(self, to, text):
        return self._send_result


@override_settings(QUOTA_RESET_TZ="America/Los_Angeles")
def test_usage_period_resets_on_pacific_month_boundary():
    """Месячный бакет выровнен под сброс Google Maps (полночь 1-го числа Pacific),
    а не под UTC: late-UTC конец месяца ещё относится к прошлому месяцу по Pacific."""
    # 2026-07-01 03:00 UTC == 2026-06-30 20:00 Pacific → ещё июнь.
    assert usage_period(datetime(2026, 7, 1, 3, 0, tzinfo=UTC)) == "2026-06"
    # 2026-07-01 08:00 UTC == 2026-07-01 01:00 Pacific → уже июль.
    assert usage_period(datetime(2026, 7, 1, 8, 0, tzinfo=UTC)) == "2026-07"


@pytest.mark.django_db
def test_record_increments_atomically_per_period():
    """record() копит в строке (metric, period); период — UTC-месяц."""
    now = datetime(2026, 6, 15, tzinfo=UTC)
    ProviderUsage.record(METRIC_VIBER, now=now)
    ProviderUsage.record(METRIC_VIBER, 3, now=now)
    row = ProviderUsage.objects.get(metric=METRIC_VIBER, period="2026-06")
    assert row.count == 4


@pytest.mark.django_db
def test_record_separate_bucket_per_month():
    ProviderUsage.record(METRIC_SMS, now=datetime(2026, 6, 1, tzinfo=UTC))
    ProviderUsage.record(METRIC_SMS, now=datetime(2026, 7, 1, tzinfo=UTC))
    assert ProviderUsage.objects.filter(metric=METRIC_SMS).count() == 2


@pytest.mark.django_db
def test_metering_maps_counts_each_real_call():
    MeteringMapsProvider(_Inner()).geocode("addr")
    assert ProviderUsage.objects.get(metric=METRIC_MAPS_GEOCODE).count == 1


@pytest.mark.django_db
def test_metering_routes_counts_each_call():
    MeteringRoutesProvider(_Inner()).route_duration_seconds()
    assert ProviderUsage.objects.get(metric=METRIC_MAPS_ROUTE).count == 1


@pytest.mark.django_db
def test_metering_messaging_counts_actual_channel():
    """Считается фактический канал из SendResult (viber/sms), не запрошенный."""
    inner = _Inner(send_result=SendResult(ok=True, channel="sms"))
    MeteringMessagingProvider(inner).send_text("+381", "hi")
    assert ProviderUsage.objects.get(metric=METRIC_SMS).count == 1
    assert not ProviderUsage.objects.filter(metric=METRIC_VIBER).exists()


@pytest.mark.django_db
def test_metering_messaging_skips_failed_send():
    inner = _Inner(send_result=SendResult(ok=False, channel=""))
    MeteringMessagingProvider(inner).send_text("+381", "hi")
    assert ProviderUsage.objects.count() == 0


@pytest.mark.django_db
@override_settings(
    MAPS_PROVIDER="integrations.testing.FakeMapsProvider", USAGE_METERING_ENABLED=True
)
def test_cache_hit_does_not_meter():
    """Кэш-хит геокодинга не доходит до счётчика — считается только первый реальный вызов."""
    FakeMapsProvider.calls = 0
    provider = get_maps_provider()
    provider.geocode("Knez Mihailova 6, Beograd")
    provider.geocode("knez mihailova 6, beograd")  # тот же ключ → кэш
    assert ProviderUsage.objects.get(metric=METRIC_MAPS_GEOCODE).count == 1


@pytest.mark.django_db
@override_settings(FREE_QUOTA_VIBER=1000, FREE_QUOTA_SMS=500, FREE_QUOTA_MAPS=10000)
def test_quota_summary_used_limit_remaining():
    now = datetime(2026, 6, 10, tzinfo=UTC)
    ProviderUsage.record(METRIC_VIBER, 120, now=now)
    ProviderUsage.record(METRIC_MAPS_GEOCODE, 800, now=now)
    ProviderUsage.record(METRIC_MAPS_ROUTE, 200, now=now)
    summary = {b["key"]: b for b in quota_summary(now=now)}
    assert summary["viber"]["remaining"] == 880
    assert summary["sms"]["remaining"] == 500  # ничего не потрачено
    assert summary["maps"]["used"] == 1000 and summary["maps"]["remaining"] == 9000
    assert summary["maps"]["pct"] == 10


@pytest.mark.django_db
@override_settings(FREE_QUOTA_MAPS=10000, FREE_QUOTA_VIBER=1000)
def test_quota_maps_is_monthly_viber_is_lifetime():
    """Maps сбрасывается помесячно (другой месяц не считается); Viber — пожизненно."""
    june = datetime(2026, 6, 1, tzinfo=UTC)
    may = datetime(2026, 5, 1, tzinfo=UTC)
    ProviderUsage.record(METRIC_MAPS_GEOCODE, 300, now=may)  # прошлый месяц — не в счёт
    ProviderUsage.record(METRIC_MAPS_GEOCODE, 50, now=june)
    ProviderUsage.record(METRIC_VIBER, 10, now=may)
    ProviderUsage.record(METRIC_VIBER, 5, now=june)
    summary = {b["key"]: b for b in quota_summary(now=june)}
    assert summary["maps"]["used"] == 50  # только июнь
    assert summary["viber"]["used"] == 15  # май + июнь


@pytest.mark.django_db
@override_settings(FREE_QUOTA_VIBER=0)
def test_quota_unlimited_when_limit_zero():
    ProviderUsage.record(METRIC_VIBER, 7, now=datetime(2026, 6, 1, tzinfo=UTC))
    viber = {b["key"]: b for b in quota_summary(now=datetime(2026, 6, 1, tzinfo=UTC))}["viber"]
    assert viber["remaining"] is None and viber["used"] == 7


def _fake_response(payload):
    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return payload

    return _Resp()


def test_google_provider_parses_ok():
    """Успешный OK-ответ → GeocodeResult."""
    payload = {
        "status": "OK",
        "results": [
            {
                "formatted_address": "Knez Mihailova 6, Beograd 11000, Srbija",
                "geometry": {"location": {"lat": 44.8167, "lng": 20.4592}},
            }
        ],
    }
    with patch("integrations.google_maps.requests.get", return_value=_fake_response(payload)):
        result = GoogleMapsProvider(api_key="test-key").geocode("Knez Mihailova 6")

    assert result == GeocodeResult(44.8167, 20.4592, "Knez Mihailova 6, Beograd 11000, Srbija")


def test_google_provider_zero_results_returns_none():
    """ZERO_RESULTS → None (адрес не распознан)."""
    payload = {"status": "ZERO_RESULTS", "results": []}
    with patch("integrations.google_maps.requests.get", return_value=_fake_response(payload)):
        result = GoogleMapsProvider(api_key="test-key").geocode("несуществующий адрес")
    assert result is None


def test_google_provider_network_error_returns_none():
    """Сетевой сбой → None (мягкая деградация, без исключения наружу)."""
    with patch(
        "integrations.google_maps.requests.get",
        side_effect=requests.RequestException("timeout"),
    ):
        result = GoogleMapsProvider(api_key="test-key").geocode("Knez Mihailova 6")
    assert result is None


def test_google_provider_no_key_returns_none():
    """Без ключа геокодинг отключён → None."""
    assert GoogleMapsProvider(api_key="").geocode("Knez Mihailova 6") is None


# --- Story 2.3: Viber → SMS fallback ---


def _ok_response():
    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"messages": [{"messageId": "m-1"}]}

    return _Resp()


def _infobip():
    return InfobipProvider(base_url="https://x", api_key="k", sender="S", channel="viber")


def test_viber_ok_no_sms():
    """AC#1/#3: Viber успешен → SMS не вызывается, channel=viber."""
    with patch("integrations.infobip.requests.post", return_value=_ok_response()) as post:
        result = _infobip().send_text("+381641234567", "hi")
    assert result.ok and result.channel == "viber"
    assert post.call_count == 1
    assert post.call_args.args[0].endswith("/viber/2/messages")


def test_viber_fail_falls_back_to_sms():
    """AC#2: Viber падает → SMS, channel=sms."""
    calls = []

    def _side_effect(url, **kwargs):
        calls.append(url)
        if url.endswith("/viber/2/messages"):
            raise requests.RequestException("viber down")
        return _ok_response()

    with patch("integrations.infobip.requests.post", side_effect=_side_effect):
        result = _infobip().send_text("+381641234567", "hi")
    assert result.ok and result.channel == "sms"
    assert any("/viber/2/messages" in u for u in calls)
    assert any("/sms/2/text/advanced" in u for u in calls)


@override_settings(INFOBIP_SMS_FALLBACK=False)
def test_viber_fail_no_fallback_when_disabled():
    """AC#5: при выключенном fallback Viber-сбой → ok=False, без SMS."""
    with patch(
        "integrations.infobip.requests.post",
        side_effect=requests.RequestException("down"),
    ) as post:
        result = InfobipProvider(
            base_url="https://x", api_key="k", sender="S", channel="viber", sms_fallback=False
        ).send_text("+381641234567", "hi")
    assert result.ok is False
    assert post.call_count == 1  # только Viber


def test_channel_sms_sends_sms_directly():
    """AC#4: INFOBIP_CHANNEL=sms → сразу SMS, без Viber."""
    with patch("integrations.infobip.requests.post", return_value=_ok_response()) as post:
        result = InfobipProvider(
            base_url="https://x", api_key="k", sender="S", channel="sms"
        ).send_text("+381641234567", "hi")
    assert result.ok and result.channel == "sms"
    assert post.call_args.args[0].endswith("/sms/2/text/advanced")


def test_no_key_returns_not_ok():
    assert InfobipProvider(api_key="", channel="viber").send_text("+381", "x").ok is False


@override_settings(INFOBIP_WEBHOOK_SECRET="whsec", PUBLIC_BASE_URL="https://javi.serbito.rs")
def test_viber_payload_includes_report_webhook():
    """notifyUrl/webhooks: Viber-сообщение содержит delivery/seen webhook с секретом."""
    with patch("integrations.infobip.requests.post", return_value=_ok_response()) as post:
        _infobip().send_text("+381641234567", "hi")
    msg = post.call_args.kwargs["json"]["messages"][0]
    url = msg["webhooks"]["delivery"]["url"]
    assert url.endswith("/webhooks/infobip/reports/?secret=whsec")
    assert msg["webhooks"]["seen"]["url"] == url


@override_settings(INFOBIP_WEBHOOK_SECRET="whsec", PUBLIC_BASE_URL="https://javi.serbito.rs")
def test_sms_payload_includes_notify_url():
    with patch("integrations.infobip.requests.post", return_value=_ok_response()) as post:
        InfobipProvider(base_url="https://x", api_key="k", sender="S", channel="sms").send_text(
            "+381641234567", "hi"
        )
    msg = post.call_args.kwargs["json"]["messages"][0]
    assert msg["notifyUrl"].endswith("/webhooks/infobip/reports/?secret=whsec")
    assert msg["notifyContentType"] == "application/json"


@override_settings(INFOBIP_WEBHOOK_SECRET="")
def test_no_webhook_when_secret_unset():
    with patch("integrations.infobip.requests.post", return_value=_ok_response()) as post:
        _infobip().send_text("+381641234567", "hi")
    assert "webhooks" not in post.call_args.kwargs["json"]["messages"][0]


# --- P0: single-channel providers (Infobip-backed) ---


def test_viber_provider_sends_only_viber():
    """ViberProvider шлёт ТОЛЬКО Viber, channel=viber, attempts пуст (одно-канальный)."""
    with patch("integrations.infobip.requests.post", return_value=_ok_response()) as post:
        result = ViberProvider(base_url="https://x", api_key="k", sender="S").send_text(
            "+381641234567", "hi"
        )
    assert result.ok and result.channel == "viber"
    assert result.attempts == ()
    assert post.call_count == 1
    assert post.call_args.args[0].endswith("/viber/2/messages")


def test_viber_provider_failure_returns_not_ok():
    with patch(
        "integrations.infobip.requests.post",
        side_effect=requests.RequestException("down"),
    ):
        result = ViberProvider(base_url="https://x", api_key="k", sender="S").send_text(
            "+381", "hi"
        )
    assert result.ok is False and result.channel == ""


def test_sms_provider_sends_only_sms():
    """SmsProvider шлёт ТОЛЬКО SMS, channel=sms."""
    with patch("integrations.infobip.requests.post", return_value=_ok_response()) as post:
        result = SmsProvider(base_url="https://x", api_key="k", sender="S").send_text(
            "+381641234567", "hi"
        )
    assert result.ok and result.channel == "sms"
    assert post.call_args.args[0].endswith("/sms/2/text/advanced")


def test_single_channel_provider_no_key_not_ok():
    assert ViberProvider(api_key="").send_text("+381", "x").ok is False
    assert SmsProvider(api_key="").send_text("+381", "x").ok is False


# --- P0: ChainedMessagingProvider ---


class _StubChannel(MessagingProvider):
    """Одно-канальный стаб: задаём channel и успех/провал для проверки цепочки."""

    def __init__(self, channel, ok, mid="m"):
        self.channel = channel  # одно-канальный провайдер знает свой канал
        self._ok = ok
        self._mid = mid
        self.calls = 0

    def send_text(self, to_e164, text):
        self.calls += 1
        if self._ok:
            return SendResult(ok=True, provider_message_id=self._mid, channel=self.channel)
        return SendResult(ok=False, channel="")


def test_chain_returns_first_success_and_stops():
    """Первый ok=True выигрывает; последующие провайдеры НЕ вызываются."""
    a = _StubChannel("viber", ok=True, mid="v-1")
    b = _StubChannel("sms", ok=True, mid="s-1")
    result = ChainedMessagingProvider([a, b]).send_text("+381", "hi")
    assert result.ok and result.channel == "viber" and result.provider_message_id == "v-1"
    assert a.calls == 1 and b.calls == 0
    assert tuple((x.channel, x.ok) for x in result.attempts) == (("viber", True),)


def test_chain_falls_through_to_next_on_failure():
    """Первый падает → пробуем следующий; attempts содержит обе попытки по порядку."""
    a = _StubChannel("viber", ok=False)
    b = _StubChannel("sms", ok=True, mid="s-1")
    result = ChainedMessagingProvider([a, b]).send_text("+381", "hi")
    assert result.ok and result.channel == "sms" and result.provider_message_id == "s-1"
    assert a.calls == 1 and b.calls == 1
    assert tuple((x.channel, x.ok) for x in result.attempts) == (
        ("viber", False),
        ("sms", True),
    )


def test_chain_all_fail():
    """Все падают → ok=False, channel="", attempts со всеми попытками."""
    a = _StubChannel("viber", ok=False)
    b = _StubChannel("sms", ok=False)
    result = ChainedMessagingProvider([a, b]).send_text("+381", "hi")
    assert result.ok is False and result.channel == "" and result.provider_message_id is None
    assert tuple((x.channel, x.ok) for x in result.attempts) == (
        ("viber", False),
        ("sms", False),
    )


@pytest.mark.django_db
def test_metering_counts_winning_channel_of_chain():
    """Метеринг поверх цепочки считает только победивший канал (sms), не проигравший."""
    chain = ChainedMessagingProvider(
        [_StubChannel("viber", ok=False), _StubChannel("sms", ok=True, mid="s-1")]
    )
    MeteringMessagingProvider(chain).send_text("+381", "hi")
    assert ProviderUsage.objects.get(metric=METRIC_SMS).count == 1
    assert not ProviderUsage.objects.filter(metric=METRIC_VIBER).exists()


# --- P0: factory default chain reproduces today's Viber→SMS behavior ---


@override_settings(
    INFOBIP_BASE_URL="https://x",
    INFOBIP_API_KEY="k",
    INFOBIP_SENDER="S",
    INFOBIP_CHANNEL="viber",
    INFOBIP_SMS_FALLBACK=True,
    MESSAGING_CHAIN=[],
    USAGE_METERING_ENABLED=False,
)
def test_default_chain_viber_ok_no_sms():
    """Дефолтная цепочка = [Viber, Sms]: Viber успешен → SMS не вызывается."""
    with patch("integrations.infobip.requests.post", return_value=_ok_response()) as post:
        result = get_messaging_provider().send_text("+381641234567", "hi")
    assert result.ok and result.channel == "viber"
    assert post.call_count == 1
    assert post.call_args.args[0].endswith("/viber/2/messages")


@override_settings(
    INFOBIP_BASE_URL="https://x",
    INFOBIP_API_KEY="k",
    INFOBIP_SENDER="S",
    INFOBIP_CHANNEL="viber",
    INFOBIP_SMS_FALLBACK=True,
    MESSAGING_CHAIN=[],
    USAGE_METERING_ENABLED=False,
)
def test_default_chain_viber_fail_falls_back_to_sms():
    """Viber падает → SMS, channel=sms (дефолтная цепочка [Viber, Sms])."""
    calls = []

    def _side_effect(url, **kwargs):
        calls.append(url)
        if url.endswith("/viber/2/messages"):
            raise requests.RequestException("viber down")
        return _ok_response()

    with patch("integrations.infobip.requests.post", side_effect=_side_effect):
        result = get_messaging_provider().send_text("+381641234567", "hi")
    assert result.ok and result.channel == "sms"
    assert any("/viber/2/messages" in u for u in calls)
    assert any("/sms/2/text/advanced" in u for u in calls)
    assert tuple((x.channel, x.ok) for x in result.attempts) == (
        ("viber", False),
        ("sms", True),
    )


@override_settings(
    INFOBIP_BASE_URL="https://x",
    INFOBIP_API_KEY="k",
    INFOBIP_SENDER="S",
    INFOBIP_CHANNEL="viber",
    INFOBIP_SMS_FALLBACK=False,
    MESSAGING_CHAIN=[],
    USAGE_METERING_ENABLED=False,
)
def test_default_chain_no_sms_when_fallback_disabled():
    """INFOBIP_SMS_FALLBACK=False → цепочка только [Viber]; Viber-сбой → ok=False, без SMS."""
    with patch(
        "integrations.infobip.requests.post",
        side_effect=requests.RequestException("down"),
    ) as post:
        result = get_messaging_provider().send_text("+381641234567", "hi")
    assert result.ok is False
    assert post.call_count == 1  # только Viber


@override_settings(
    INFOBIP_BASE_URL="https://x",
    INFOBIP_API_KEY="k",
    INFOBIP_SENDER="S",
    INFOBIP_CHANNEL="sms",
    MESSAGING_CHAIN=[],
    USAGE_METERING_ENABLED=False,
)
def test_default_chain_channel_sms_is_sms_only():
    """INFOBIP_CHANNEL=sms → цепочка только [Sms], сразу SMS без Viber."""
    with patch("integrations.infobip.requests.post", return_value=_ok_response()) as post:
        result = get_messaging_provider().send_text("+381641234567", "hi")
    assert result.ok and result.channel == "sms"
    assert post.call_count == 1
    assert post.call_args.args[0].endswith("/sms/2/text/advanced")


@override_settings(
    MESSAGING_CHAIN=[
        "integrations.testing.FailingMessagingProvider",
        "integrations.testing.FakeMessagingProvider",
    ],
    USAGE_METERING_ENABLED=False,
)
def test_factory_builds_chain_from_messaging_chain_setting():
    """MESSAGING_CHAIN (dotted-paths) собирается в ChainedMessagingProvider по порядку."""
    FakeMessagingProvider.sent = []
    result = get_messaging_provider().send_text("+381", "hi")
    assert result.ok and result.channel == "viber"  # первый упал, второй (Fake) выиграл
    assert len(result.attempts) == 2


@override_settings(
    MESSAGING_PROVIDER="integrations.testing.FakeMessagingProvider",
    USAGE_METERING_ENABLED=False,
)
def test_factory_honors_single_messaging_provider_override():
    """Обратная совместимость: MESSAGING_PROVIDER (одиночный) используется напрямую."""
    FakeMessagingProvider.sent = []
    result = get_messaging_provider().send_text("+381", "hi")
    assert result.ok and result.channel == "viber"
    assert len(FakeMessagingProvider.sent) == 1


@override_settings(
    TELEGRAM_ENABLED=True,
    WHATSAPP_ENABLED=True,
    INFOBIP_CHANNEL="viber",
    INFOBIP_SMS_FALLBACK=True,
)
def test_default_chain_order_with_all_channels_enabled():
    """Слитая логика P2+P3: при обоих флагах цепочка = telegram→viber→whatsapp→sms."""
    from integrations.providers import _default_chain_paths

    assert _default_chain_paths() == [
        "integrations.telegram.TelegramProvider",
        "integrations.infobip.ViberProvider",
        "integrations.whatsapp.WhatsAppProvider",
        "integrations.infobip.SmsProvider",
    ]


# --- SERBITO-362 ---


@override_settings(
    INFOBIP_WEBHOOK_SECRET="whsec",
    INFOBIP_WEBHOOK_SECRET_IN_URL=False,
    PUBLIC_BASE_URL="https://javi.serbito.rs",
)
def test_no_secret_in_report_url_when_subscription_is_used():
    """JAVI-3: with an Infobip subscription (Basic auth) the message carries no report URL."""
    with patch("integrations.infobip.requests.post", return_value=_ok_response()) as post:
        _infobip().send_text("+381641234567", "hi")
        InfobipProvider(base_url="https://x", api_key="k", sender="S", channel="sms").send_text(
            "+381641234567", "hi"
        )
    for call in post.call_args_list:
        msg = call.kwargs["json"]["messages"][0]
        assert "webhooks" not in msg and "notifyUrl" not in msg
        assert "whsec" not in str(msg)


def _http_error(url, status=403):
    response = requests.Response()
    response.status_code = status
    response.url = url
    return requests.HTTPError(f"{status} Client Error: Forbidden for url: {url}", response=response)


def test_geocoding_error_log_has_no_key_or_address(caplog):
    """JAVI-5: requests' error text holds the URL with the API key and the customer address."""
    url = "https://maps.googleapis.com/maps/api/geocode/json?address=Tajna+adresa+5&key=AIzaKEY"
    with patch("integrations.google_maps.requests.get", side_effect=_http_error(url)):
        assert GoogleMapsProvider(api_key="AIzaKEY").geocode("Tajna adresa 5") is None
    text = caplog.text
    assert "Geocoding request failed: HTTPError: HTTP 403" in text
    assert "AIzaKEY" not in text and "Tajna" not in text


def test_routes_connection_error_log_has_no_url(caplog):
    from integrations.google_maps import GoogleRoutesProvider

    error = requests.ConnectionError("Max retries exceeded with url: /x?key=AIzaKEY")
    with patch("integrations.google_maps.requests.post", side_effect=error):
        provider = GoogleRoutesProvider(api_key="AIzaKEY")
        assert provider.route_duration_seconds((1, 2), (3, 4)) is None
    assert "Routes request failed: ConnectionError" in caplog.text
    assert "AIzaKEY" not in caplog.text


# Aikido SAST (SSRF): the Infobip API key only goes to an https origin.
@pytest.mark.parametrize(
    "base_url",
    [
        "http://x.api.infobip.com",
        "file:///etc/passwd",
        "https://user@x.api.infobip.com",
        "https://x.api.infobip.com/other/path",
        "https://x.api.infobip.com/?q=1",
        "x.api.infobip.com",
    ],
)
def test_infobip_refuses_a_base_url_that_is_not_an_https_origin(base_url):
    with pytest.raises(ValueError, match="https origin"):
        InfobipProvider(base_url=base_url, api_key="k", sender="S", channel="sms")


def test_infobip_keeps_an_https_origin():
    provider = InfobipProvider(
        base_url="https://m9dw19.api.infobip.com/", api_key="k", sender="S", channel="sms"
    )
    assert provider.base_url == "https://m9dw19.api.infobip.com"
