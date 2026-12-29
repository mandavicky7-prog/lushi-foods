"""Fournisseur de messages WhatsApp (API WhatsApp Cloud de Meta).

Le reste de l'application ne connait que l'interface ``MessageProvider`` :
- ``WhatsAppCloudProvider`` : envoi reel via l'API Graph de Meta (modeles
  approuves uniquement, aucun message texte libre) ;
- ``NullProvider`` : utilise quand rien n'est configure (aucun appel reseau,
  le message reste en attente cote application).

Aucun secret (jeton d'acces) n'est journalise ni inclus dans les erreurs.
"""

from dataclasses import dataclass
import re

import requests

DEFAULT_TEMPLATE_LANG = "fr"
DEFAULT_API_VERSION = "v23.0"
DEFAULT_PHONE_COUNTRY_CODE = "+243"
DEFAULT_TIMEOUT = (3.05, 8.0)
PARAM_MAX_LENGTH = 1024

# Codes d'erreur Meta documentes (WhatsApp Cloud API).
ERROR_CODE_TOKEN = "190"
ERROR_CODE_TEST_RECIPIENT = "131030"
ERROR_CODE_OUTSIDE_WINDOW = "131047"
# Famille des erreurs de modele (absent, non approuve, en pause, desactive...).
TEMPLATE_ERROR_CODES = {
    "132000",
    "132001",
    "132002",
    "132005",
    "132007",
    "132012",
    "132015",
}

USER_MESSAGES = {
    ERROR_CODE_TOKEN: "Jeton d'accès WhatsApp invalide ou expiré.",
    ERROR_CODE_TEST_RECIPIENT: (
        "Numéro destinataire non autorisé (mode test WhatsApp)."
    ),
    ERROR_CODE_OUTSIDE_WINDOW: (
        "Fenêtre de 24 h dépassée : un modèle approuvé est requis."
    ),
}

INVALID_NUMBER_MESSAGE = (
    "Numéro WhatsApp invalide. Utilisez le format international, "
    "ex. +243 812 345 678."
)


def normalize_whatsapp_number(
    value, default_country_code=DEFAULT_PHONE_COUNTRY_CODE
):
    """Normalise un numero au format international en chiffres uniquement.

    Regles :
    - ``+243 812 345 678`` -> ``243812345678`` ;
    - ``00 243 ...`` -> ``243...`` (prefixe international) ;
    - ``0812 345 678`` -> ``243812345678`` (zero initial retire, indicatif
      par defaut ajoute) ;
    - ``243812345678`` -> ``243812345678`` (indicatif deja present).
    Leve ``ValueError`` avec un message clair si le numero est invalide.
    """
    text = str(value or "").strip()
    digits = re.sub(r"\D", "", text)
    if not digits:
        raise ValueError(INVALID_NUMBER_MESSAGE)
    country = re.sub(r"\D", "", str(default_country_code or ""))
    if country.startswith("00"):
        country = country[2:]
    country = country or "243"
    if text.startswith("+"):
        full = digits
    elif digits.startswith("00") and len(digits) > 2:
        full = digits[2:]
    elif digits.startswith(country) and len(digits) > len(country):
        full = digits
    else:
        if digits.startswith("0"):
            digits = digits[1:]
        full = country + digits
    if not re.fullmatch(r"[1-9]\d{7,14}", full):
        raise ValueError(INVALID_NUMBER_MESSAGE)
    return full


def clean_template_param(value, max_length=PARAM_MAX_LENGTH):
    """Nettoie un parametre de modele : ni retour a la ligne ni tabulation."""
    text = "" if value is None else str(value)
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_length]


class MessageProviderError(Exception):
    """Echec d'envoi normalise (code fournisseur + message sans secret)."""

    def __init__(self, message, code=None, status_code=None, provider_message=None):
        self.code = None if code in (None, "") else str(code)
        self.status_code = status_code
        self.provider_message = provider_message or message
        super().__init__(message)


def describe_whatsapp_error(code=None, message=""):
    """Message utilisateur clair pour un code d'erreur Meta (sans secret)."""
    code_text = "" if code in (None, "") else str(code)
    if code_text in USER_MESSAGES:
        return USER_MESSAGES[code_text]
    lower = (message or "").lower()
    if code_text in TEMPLATE_ERROR_CODES or (
        "template" in lower
        and any(
            needle in lower
            for needle in (
                "not exist",
                "not approved",
                "approved",
                "paused",
                "disabled",
                "rejected",
            )
        )
    ):
        return (
            "Modèle WhatsApp absent ou non approuvé. Vérifiez son nom, sa langue "
            "et son statut dans WhatsApp Manager."
        )
    if code_text:
        return f"Échec d'envoi WhatsApp (code {code_text})."
    return "Échec d'envoi WhatsApp."


class MessageProvider:
    """Interface commune des fournisseurs de messages."""

    is_configured = True

    def send_template(self, to, template_name, language, params):  # pragma: no cover
        raise NotImplementedError


class NullProvider(MessageProvider):
    """Fournisseur inactif quand WhatsApp Cloud API n'est pas configure."""

    is_configured = False

    def send_template(self, to, template_name, language, params):
        return None


def build_template_payload(to, template_name, language, params):
    """Construit le corps JSON d'un message modele WhatsApp Cloud API."""
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": language or DEFAULT_TEMPLATE_LANG},
        },
    }
    cleaned = [clean_template_param(param) for param in (params or [])]
    if cleaned:
        payload["template"]["components"] = [
            {
                "type": "body",
                "parameters": [
                    {"type": "text", "text": param} for param in cleaned
                ],
            }
        ]
    return payload


@dataclass
class WhatsAppCloudConfig:
    access_token: str
    phone_number_id: str
    business_account_id: str = ""
    api_version: str = DEFAULT_API_VERSION
    template_lang: str = DEFAULT_TEMPLATE_LANG
    verify_token: str = ""
    app_secret: str = ""

    @property
    def configured(self):
        return bool(self.access_token and self.phone_number_id)


def _mask_secret(text, secret):
    if secret and text:
        return str(text).replace(str(secret), "[masque]")
    return str(text or "")


class WhatsAppCloudProvider(MessageProvider):
    """Envoi de modeles approuves via l'API Graph de Meta."""

    is_configured = True

    def __init__(self, access_token, phone_number_id, api_version,
                 business_account_id="", timeout=DEFAULT_TIMEOUT, session=None):
        if not access_token or not phone_number_id:
            raise ValueError(
                "WHATSAPP_ACCESS_TOKEN et WHATSAPP_PHONE_NUMBER_ID sont requis."
            )
        self.access_token = access_token
        self.phone_number_id = phone_number_id
        self.api_version = api_version or DEFAULT_API_VERSION
        self.business_account_id = business_account_id or ""
        self.timeout = timeout
        self._session = session

    @property
    def messages_url(self):
        return (
            f"https://graph.facebook.com/{self.api_version}/"
            f"{self.phone_number_id}/messages"
        )

    def _post(self, url, **kwargs):
        if self._session is not None:
            return self._session.post(url, **kwargs)
        return requests.post(url, **kwargs)

    def _safe_error(self, value):
        text = _mask_secret(value, self.access_token)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:500]

    def send_template(self, to, template_name, language=DEFAULT_TEMPLATE_LANG,
                      params=None):
        try:
            recipient = normalize_whatsapp_number(to)
        except ValueError as exc:
            raise MessageProviderError(
                str(exc), code="invalid_number", provider_message=str(exc)
            ) from exc
        payload = build_template_payload(
            recipient,
            template_name,
            language or DEFAULT_TEMPLATE_LANG,
            params or [],
        )
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }
        try:
            response = self._post(
                self.messages_url,
                headers=headers,
                json=payload,
                timeout=self.timeout,
            )
        except requests.RequestException:
            message = "Service WhatsApp injoignable (délai dépassé ou réseau)."
            raise MessageProviderError(message) from None
        except Exception:
            message = "Échec de connexion au service WhatsApp."
            raise MessageProviderError(message) from None

        try:
            data = response.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        error = data.get("error") if isinstance(data.get("error"), dict) else None
        status_code = getattr(response, "status_code", None)
        if error or (isinstance(status_code, int) and status_code >= 400):
            error = error or {}
            code = error.get("code")
            provider_message = self._safe_error(
                error.get("message") or f"HTTP {status_code}"
            )
            description = describe_whatsapp_error(code, provider_message)
            raise MessageProviderError(
                description,
                code=code,
                status_code=status_code if isinstance(status_code, int) else None,
                provider_message=provider_message,
            )
        messages = data.get("messages") or []
        if messages and isinstance(messages[0], dict):
            return messages[0].get("id")
        return None
