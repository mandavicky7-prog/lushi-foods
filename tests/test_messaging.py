"""Tests du fournisseur de messages WhatsApp Cloud API (sans reseau reel)."""

import messaging


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


def test_normalisation_numeros_whatsapp():
    assert messaging.normalize_whatsapp_number("0812 345 678") == "243812345678"
    assert messaging.normalize_whatsapp_number("+243 812-345-678") == "243812345678"
    assert messaging.normalize_whatsapp_number("00 243 812 345 678") == "243812345678"
    assert messaging.normalize_whatsapp_number("243812345678") == "243812345678"
    assert messaging.normalize_whatsapp_number("+33 6 12 34 56 78") == "33612345678"
    for bad in ("", "abc", "123"):
        try:
            messaging.normalize_whatsapp_number(bad)
        except ValueError as exc:
            assert "invalide" in str(exc).lower()
        else:  # pragma: no cover
            raise AssertionError(f"numero invalide accepte : {bad!r}")


def test_payload_modele_exact_et_nettoyage_parametres():
    payload = messaging.build_template_payload(
        "243812345678",
        "nouvelle_commande",
        "fr",
        ["Chez\nAli", "F-000042\t", "12,50 $", "https://exemple.test/orders/42"],
    )
    assert payload == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": "243812345678",
        "type": "template",
        "template": {
            "name": "nouvelle_commande",
            "language": {"code": "fr"},
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": "Chez Ali"},
                        {"type": "text", "text": "F-000042"},
                        {"type": "text", "text": "12,50 $"},
                        {"type": "text", "text": "https://exemple.test/orders/42"},
                    ],
                }
            ],
        },
    }


def test_nettoyage_parametre_limite_longueur():
    cleaned = messaging.clean_template_param("a" * 2000 + "\n\tb")
    assert len(cleaned) == messaging.PARAM_MAX_LENGTH
    assert "\n" not in cleaned and "\t" not in cleaned
    assert messaging.clean_template_param("  a\n\n b\t c  ") == "a b c"


def test_requete_whatsapp_cloud_exacte_sans_retry():
    session = FakeSession(
        FakeResponse(200, {"messages": [{"id": "wamid.abc123"}]})
    )
    provider = messaging.WhatsAppCloudProvider(
        "jeton-secret",
        "123456789",
        "v99.0",
        business_account_id="999",
        timeout=(1.0, 2.0),
        session=session,
    )
    result = provider.send_template(
        "+243 812 345 678", "nouvelle_commande", "fr", ["Chez Ali", "F-1"]
    )
    assert result == "wamid.abc123"
    assert len(session.calls) == 1
    url, kwargs = session.calls[0]
    assert url == "https://graph.facebook.com/v99.0/123456789/messages"
    assert kwargs["headers"] == {
        "Authorization": "Bearer jeton-secret",
        "Content-Type": "application/json",
    }
    assert kwargs["timeout"] == (1.0, 2.0)
    assert kwargs["json"]["to"] == "243812345678"
    assert kwargs["json"]["type"] == "template"
    assert kwargs["json"]["template"]["name"] == "nouvelle_commande"
    assert kwargs["json"]["template"]["language"] == {"code": "fr"}
    assert kwargs["json"]["template"]["components"][0]["parameters"] == [
        {"type": "text", "text": "Chez Ali"},
        {"type": "text", "text": "F-1"},
    ]


def test_erreurs_meta_mappees_et_sans_secret():
    cases = [
        (190, "Invalid OAuth access token", "jeton"),
        (131030, "Recipient phone number not in allowed list", "test"),
        (131047, "Re-engagement message", "24 h"),
        (132001, "Template name does not exist", "Modèle"),
        (132012, "Template is not approved", "Modèle"),
    ]
    for code, meta_message, expected in cases:
        response = FakeResponse(
            400,
            {
                "error": {
                    "code": code,
                    "message": f"{meta_message} jeton-secret",
                }
            },
        )
        provider = messaging.WhatsAppCloudProvider(
            "jeton-secret", "123", "v23.0", session=FakeSession(response)
        )
        try:
            provider.send_template("243812345678", "nouvelle_commande", "fr", ["x"])
        except messaging.MessageProviderError as exc:
            assert exc.code == str(code)
            assert expected.lower() in str(exc).lower()
            assert "jeton-secret" not in str(exc)
            assert "jeton-secret" not in (exc.provider_message or "")
            assert "[masque]" in (exc.provider_message or "")
        else:  # pragma: no cover
            raise AssertionError(f"erreur {code} non levee")


def test_numero_invalide_statut_erreur_claire():
    session = FakeSession(FakeResponse(200, {}))
    provider = messaging.WhatsAppCloudProvider(
        "jeton", "123", "v23.0", session=session
    )
    try:
        provider.send_template("abc", "nouvelle_commande", "fr", [])
    except messaging.MessageProviderError as exc:
        assert exc.code == "invalid_number"
        assert "invalide" in str(exc).lower()
    else:  # pragma: no cover
        raise AssertionError("numero invalide accepte")
    assert session.calls == []


def test_null_provider_sans_configuration():
    provider = messaging.NullProvider()
    assert provider.is_configured is False
    assert provider.send_template("243812345678", "x", "fr", ["a"]) is None


def test_cli_whatsapp_test_sans_afficher_jeton(monkeypatch):
    import app as lushi

    calls = []

    class FakeProvider(messaging.NullProvider):
        is_configured = True

        def send_template(self, to, template_name, language, params):
            calls.append((to, template_name, language, list(params)))
            return "wamid.test"

    monkeypatch.setattr(lushi, "get_message_provider", lambda: FakeProvider())
    runner = lushi.app.test_cli_runner()
    result = runner.invoke(lushi.whatsapp_test_cli, ["0812345678"])
    assert result.exit_code == 0, result.output
    assert calls == [("0812345678", "test_whatsapp", "fr", ["Test Lushi Foods"])]
    assert "wamid.test" in result.output
    assert "jeton" not in result.output.lower()

    class FailingProvider(messaging.NullProvider):
        is_configured = True

        def send_template(self, to, template_name, language, params):
            raise messaging.MessageProviderError(
                "Jeton d'accès WhatsApp invalide ou expiré.", code="190"
            )

    monkeypatch.setattr(lushi, "get_message_provider", lambda: FailingProvider())
    result = runner.invoke(lushi.whatsapp_test_cli, ["0812345678"])
    assert result.exit_code != 0
    assert "code 190" in result.output
    assert "jeton" not in result.output.lower() or "jeton d'accès" in result.output.lower()


def test_cli_whatsapp_test_non_configure(monkeypatch):
    import app as lushi

    monkeypatch.setattr(lushi, "get_message_provider", lambda: messaging.NullProvider())
    runner = lushi.app.test_cli_runner()
    result = runner.invoke(lushi.whatsapp_test_cli, ["0812345678"])
    assert result.exit_code != 0
    assert "pas configure" in result.output or "pas configuré" in result.output
