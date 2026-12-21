"""Paiement Airtel Money via l'interface PaymentProvider.

Deux modes sont supportes par l'application :
  - ``manual`` : le proprietaire paie sur le numero Airtel Money / code marchand
    configures par l'administrateur, puis declare le numero Airtel, l'identifiant
    de transaction recu par SMS, le montant et la date. L'admin confirme/refuse.
  - ``api`` : le serveur demande un USSD push (collecte Airtel Money) et le
    client confirme sur son telephone. Le code secret n'est JAMAIS demande,
    transmis ni stocke par l'application.

IMPORTANT - documentation officielle Airtel :
Le portail developpeurs (https://developers.airtel.africa) et sa documentation
produit exigent un compte developpeur / une application par pays (Op-Co) et ne
sont pas consultables librement. Les elements ci-dessous suivent les contrats
publics connus de l'API Open Airtel Money (SDK communautaires) mais doivent etre
confirmes avec l'equipe d'onboarding Airtel pour la RDC (CD) avant mise en
production. Chaque point non verifiable officiellement est marque ``TODO``.

TODO Airtel (a confirmer aupres d'Airtel lors de l'activation du compte CD) :
  - URL de base exacte par environnement et par pays (le portail mentionne des
    hotes par Op-Co ; openapi.airtel.africa est annonce comme ancien). Surcharge
    possible par la variable d'environnement AIRTEL_BASE_URL.
  - Endpoint et format exacts du jeton OAuth2 (ici POST /auth/oauth2/token).
  - Endpoint de collecte v1 ou v2 selon le pays (ici /merchant/v1/payments/).
  - Signature des requetes : le portail evoque x-digital-signature /
    x-message-signing-enabled ; ici signature AES-256-CBC + RSA PKCS#1 v1.5
    (x-signature / x-key) avec la cle publique recuperee sur
    /v1/rsa/encryption-keys, d'apres les SDK publics. Activer/desactiver via
    AIRTEL_SIGNING_ENABLED selon le reglage de l'application chez Airtel.
  - Unite de transaction.amount (unites majeures ou mineures selon la devise)
    et presence de amount/currency dans la reponse d'enquete.
  - Signification exacte des statuts TA / TIP et codes d'erreur
    (DP00800001006, ESB000039, ...).
  - Verification des callbacks : entetes/format exact du hash/signature et cle
    HMAC fournie dans les parametres de l'application Airtel. Un callback n'est
    JAMAIS accepte sur sa seule foi : le statut est toujours re-interroge.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional
from urllib.parse import quote as urlquote

try:  # dependance optionnelle au chargement (tests sans reseau)
    import requests
except Exception:  # pragma: no cover - requests est dans requirements.txt
    requests = None

try:
    from cryptography.hazmat.primitives import hashes, padding as sym_padding, serialization
    from cryptography.hazmat.primitives.asymmetric import padding as asym_padding, rsa
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except Exception:  # pragma: no cover
    hashes = None
    sym_padding = None
    serialization = None
    asym_padding = None
    rsa = None
    Cipher = None
    algorithms = None
    modes = None


# TODO Airtel : confirmer les indicatifs pays Airtel Money (l'application
# normalise par defaut sur +243 pour AIRTEL_COUNTRY=CD).
AIRTEL_COUNTRY_CODES = {
    "CD": "+243",
    "CG": "+242",
    "UG": "+256",
    "KE": "+254",
    "TZ": "+255",
    "RW": "+250",
    "ZM": "+260",
    "MW": "+265",
    "NG": "+234",
    "GH": "+233",
    "FR": "+33",
    "BE": "+32",
}

# TODO Airtel : verifier les hotes officiels par pays (CD). Certains pays
# utilisent des hotes dedies (ex. openapiuat.airtel.ug / openapi.airtel.ug).
AIRTEL_BASE_URLS = {
    "sandbox": "https://openapiuat.airtel.africa",
    "production": "https://openapi.airtel.africa",
}

# Statuts de transaction documentes publiquement.
# TS = succes, TF = echec, TIP = en cours, TA = ambigu (TODO confirmer le sens).
AIRTEL_TRANSACTION_STATUS = {
    "TS": "confirmed",
    "TF": "failed",
    "TIP": "pending",
    "TA": "pending",
}

# Codes d'erreur publics connus (TODO verifier/liste complete aupres d'Airtel).
AIRTEL_ERROR_CODES = {
    "DP00800001006": "Requete refusee par Airtel Money",
    "ESB000039": "Service Airtel Money indisponible",
}


@dataclass
class ProviderResult:
    """Resultat normalise d'une operation fournisseur (creation ou statut)."""

    ok: bool
    status: str = "pending"  # pending | confirmed | failed | unavailable | error
    provider_status: Optional[str] = None
    reference: Optional[str] = None
    amount_minor: Optional[int] = None
    currency: Optional[str] = None
    owner_id: Optional[int] = None
    raw: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    definitely_not_sent: bool = False


class PaymentProvider:
    """Interface commune pour un fournisseur de paiement.

    Une implementation future (autre agregateur / autre pays) n'a qu'a fournir
    ``initiate``, ``check_status`` et ``verify_callback``. Tout le reste de
    l'application (creation du paiement, statut pending/confirm/reject,
    prolongation de l'abonnement) passe par ``record_payment(...)`` et la table
    ``subscription_payments``.
    """

    name = "generic"
    supports_ussd_push = False

    def is_configured(self) -> bool:
        return True

    def initiate(
        self,
        *,
        reference: str,
        msisdn: str,
        amount_minor: int,
        currency: str,
        callback_url: str,
        owner_id: Optional[int] = None,
        plan_code: Optional[str] = None,
    ) -> ProviderResult:
        raise NotImplementedError

    def check_status(self, reference: str) -> ProviderResult:
        raise NotImplementedError

    def verify_callback(
        self,
        *,
        headers: Mapping[str, str],
        raw_body: bytes,
        payload: Mapping[str, Any],
    ) -> bool:
        raise NotImplementedError


class ManualAirtelMoneyProvider(PaymentProvider):
    """Fournisseur Airtel Money en mode manuel (declaration + validation admin).

    Aucun appel reseau : le proprietaire paie sur le numero / code marchand
    configure par l'admin puis declare son identifiant de transaction, que
    l'administrateur confirme ou refuse. Implemente la meme interface que le
    mode API pour que le reste de l'application soit identique.
    """

    name = "airtel_money_manual"
    supports_ussd_push = False

    def is_configured(self) -> bool:
        return True

    def initiate(self, **kwargs) -> ProviderResult:
        return ProviderResult(
            ok=False,
            status="unavailable",
            definitely_not_sent=True,
            error="Le mode manuel ne lance pas de demande USSD.",
        )

    def check_status(self, reference: str) -> ProviderResult:
        return ProviderResult(
            ok=False,
            status="unavailable",
            error="Le statut est confirme par l'administrateur en mode manuel.",
        )

    def verify_callback(self, **kwargs) -> bool:
        return False


class AirtelMoneyProvider(PaymentProvider):
    """Fournisseur Airtel Money (collecte / USSD push)."""

    name = "airtel_money"
    supports_ussd_push = True

    def __init__(
        self,
        *,
        env: str = "sandbox",
        client_id: str = "",
        client_secret: str = "",
        country: str = "CD",
        currency: str = "CDF",
        base_url: str = "",
        signing_enabled: bool = True,
        callback_secret: str = "",
        timeout: float = 20.0,
        session=None,
        clock=None,
    ):
        self.env = (env or "sandbox").strip().lower()
        self.client_id = (client_id or "").strip()
        self.client_secret = (client_secret or "").strip()
        self.country = (country or "CD").strip().upper()
        self.currency = (currency or "CDF").strip().upper()
        self.base_url = (
            (base_url or "").strip()
            or os.environ.get("AIRTEL_BASE_URL", "").strip()
            or AIRTEL_BASE_URLS.get(self.env, AIRTEL_BASE_URLS["sandbox"])
        ).rstrip("/")
        self.signing_enabled = bool(signing_enabled)
        self.callback_secret = (callback_secret or "").strip()
        self.timeout = timeout
        self.session = session
        self.clock = clock or time.time
        self._token: Optional[str] = None
        self._token_expires_at = 0.0
        self._public_key = None

    # --- Configuration -----------------------------------------------------
    def is_configured(self) -> bool:
        return bool(self.base_url and self.client_id and self.client_secret)

    # --- HTTP bas niveau ---------------------------------------------------
    def _http(self):
        if self.session is not None:
            return self.session
        if requests is None:
            raise RuntimeError("Le module requests est requis pour l'API Airtel Money.")
        # TODO Airtel : timeouts / retries a aligner sur les recommandations officielles.
        return requests

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        json_body: Any = None,
        raw_body: Optional[bytes] = None,
        params: Optional[Dict[str, str]] = None,
    ) -> tuple[Optional[int], Optional[Dict[str, Any]], Optional[str]]:
        http = self._http()
        url = self.base_url + path
        request_headers = {"Accept": "application/json"}
        if headers:
            request_headers.update(headers)
        try:
            if raw_body is not None:
                request_headers.setdefault("Content-Type", "application/json")
                response = http.request(
                    method,
                    url,
                    headers=request_headers,
                    data=raw_body,
                    params=params,
                    timeout=self.timeout,
                )
            elif json_body is not None:
                response = http.request(
                    method,
                    url,
                    headers=request_headers,
                    json=json_body,
                    params=params,
                    timeout=self.timeout,
                )
            else:
                response = http.request(
                    method,
                    url,
                    headers=request_headers,
                    params=params,
                    timeout=self.timeout,
                )
            status_code = getattr(response, "status_code", None)
            try:
                payload = response.json()
            except Exception:
                try:
                    payload = json.loads(response.text or "{}")
                except Exception:
                    payload = None
            if not isinstance(payload, dict):
                payload = {"raw_text": str(getattr(response, "text", "") or "")[:500]}
            return status_code, payload, None
        except Exception as exc:  # requests.RequestException et erreurs simulateur
            # Ne jamais journaliser l'URL complete avec un numero ou un secret.
            return None, None, f"Service Airtel Money indisponible ({type(exc).__name__})"

    def _access_token(self, force_refresh: bool = False) -> tuple[Optional[str], Optional[str]]:
        if not self.is_configured():
            return None, "Configuration Airtel Money incomplete (AIRTEL_CLIENT_ID / AIRTEL_CLIENT_SECRET)."
        now = self.clock()
        if not force_refresh and self._token and now < self._token_expires_at - 15:
            return self._token, None
        # TODO Airtel : confirmer l'endpoint et le corps exact du jeton OAuth2.
        status, payload, error = self._request_json(
            "POST",
            "/auth/oauth2/token",
            headers={"Accept": "*/*", "Content-Type": "application/json"},
            json_body={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "client_credentials",
            },
        )
        if error:
            return None, error
        if status is None or status < 200 or status >= 300 or not payload:
            return None, "Authentification Airtel Money refusee."
        token = payload.get("access_token") or (payload.get("data") or {}).get("access_token")
        if not token:
            return None, "Jeton Airtel Money absent de la reponse."
        try:
            expires_in = int(payload.get("expires_in") or 180)
        except (TypeError, ValueError):
            expires_in = 180
        self._token = str(token)
        self._token_expires_at = now + max(30, expires_in)
        return self._token, None

    # --- Signature des requetes (Collection v2 / message signing) ----------
    def _load_public_key(self, token: str):
        if self._public_key is not None:
            return self._public_key
        if serialization is None:
            return None
        # TODO Airtel : confirmer le chemin/format de la cle publique de chiffrement.
        status, payload, error = self._request_json(
            "GET",
            "/v1/rsa/encryption-keys",
            headers={"Authorization": "Bearer " + token, "X-Country": self.country, "X-Currency": self.currency},
        )
        if error or not payload or status is None or not (200 <= status < 300):
            return None
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        pem = (
            data.get("public_key")
            or data.get("publicKey")
            or data.get("key")
            or payload.get("public_key")
        )
        if not pem:
            return None
        try:
            if "BEGIN PUBLIC KEY" in pem:
                self._public_key = serialization.load_pem_public_key(pem.encode("utf-8"))
            else:
                der = base64.b64decode(pem)
                self._public_key = serialization.load_der_public_key(der)
        except Exception:
            return None
        return self._public_key

    def _sign_payload(self, token: str, payload_bytes: bytes) -> tuple[Optional[Dict[str, str]], Optional[str]]:
        if not self.signing_enabled:
            return {}, None
        if Cipher is None or asym_padding is None:
            return None, "Bibliotheque cryptography absente pour la signature Airtel Money."
        public_key = self._load_public_key(token)
        if public_key is None:
            return None, "Cle publique Airtel Money indisponible."
        try:
            key = os.urandom(32)
            iv = os.urandom(16)
            padder = sym_padding.PKCS7(128).padder()
            padded = padder.update(payload_bytes) + padder.finalize()
            encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
            ciphertext = encryptor.update(padded) + encryptor.finalize()
            # Format attendu d'apres les SDK publics : base64(aes_key):base64(iv)
            key_iv = (base64.b64encode(key).decode("ascii") + ":" + base64.b64encode(iv).decode("ascii")).encode("ascii")
            sealed = public_key.encrypt(key_iv, asym_padding.PKCS1v15())
            return {
                "x-signature": base64.b64encode(ciphertext).decode("ascii"),
                "x-key": base64.b64encode(sealed).decode("ascii"),
            }, None
        except Exception:
            return None, "Signature de la requete Airtel Money impossible."

    # --- Operations metier -------------------------------------------------
    def initiate(
        self,
        *,
        reference: str,
        msisdn: str,
        amount_minor: int,
        currency: str,
        callback_url: str,
        owner_id: Optional[int] = None,
        plan_code: Optional[str] = None,
    ) -> ProviderResult:
        if not self.is_configured():
            return ProviderResult(
                ok=False,
                status="unavailable",
                definitely_not_sent=True,
                error="Configuration Airtel Money incomplete.",
            )
        token, error = self._access_token()
        if error or not token:
            return ProviderResult(
                ok=False, status="unavailable", definitely_not_sent=True, error=error or "Jeton indisponible."
            )

        currency = (currency or self.currency).upper()
        # TODO Airtel : confirmer si transaction.amount attend des unites majeures
        # (15 pour 15 USD, 33000 pour 33000 CDF) ou mineures selon la devise.
        if currency == "USD":
            amount_value: Any = round(int(amount_minor) / 100, 2)
        else:
            amount_value = int(amount_minor)
        body = {
            "reference": str(reference)[:64],
            # TODO Airtel : certains pays (dont la RDC selon des sources tierces)
            # exposent une collecte v2 avec un corps chiffre different.
            "subscriber": {
                "country": self.country,
                "currency": currency,
                "msisdn": msisdn,
            },
            "transaction": {
                "amount": amount_value,
                "country": self.country,
                "currency": currency,
                "id": str(reference)[:64],
            },
        }
        raw_bytes = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": "Bearer " + token,
            "X-Auth-Token": token,
            "X-Country": self.country,
            "X-Currency": currency,
            "Content-Type": "application/json",
            "Accept": "*/*",
            "X-Callback-Url": callback_url or "",
        }
        sign_headers, sign_error = self._sign_payload(token, raw_bytes)
        if sign_error:
            return ProviderResult(
                ok=False,
                status="unavailable",
                definitely_not_sent=True,
                error=sign_error,
            )
        headers.update(sign_headers or {})

        status, payload, request_error = self._request_json(
            "POST",
            "/merchant/v1/payments/",
            headers=headers,
            raw_body=raw_bytes,
        )
        if request_error:
            return ProviderResult(
                ok=False, status="unavailable", definitely_not_sent=True, error=request_error
            )
        if payload is None:
            payload = {}
        envelope = payload.get("status") if isinstance(payload.get("status"), dict) else {}
        transaction = {}
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        if isinstance(data.get("transaction"), dict):
            transaction = data["transaction"]
        response_code = str(envelope.get("code") or envelope.get("response_code") or envelope.get("result_code") or "")
        message = envelope.get("message") or payload.get("message") or ""
        if message:
            for code, human in AIRTEL_ERROR_CODES.items():
                if code in message:
                    message = f"{human} ({code})"
                    break
        accepted = bool(envelope.get("success")) and (
            status is not None and 200 <= status < 300
        )
        if not accepted:
            # TODO Airtel : affiner selon les codes de succes/pending officiels.
            failure = ProviderResult(
                ok=False,
                status="failed",
                provider_status=response_code or (str(status) if status else "init_failed"),
                raw=payload,
                error=message or "Demande de paiement refusee par Airtel Money.",
            )
            return failure
        return ProviderResult(
            ok=True,
            status="pending",
            provider_status=str(transaction.get("status") or "TIP"),
            reference=str(transaction.get("id") or reference),
            raw=payload,
        )

    def check_status(self, reference: str) -> ProviderResult:
        if not self.is_configured():
            return ProviderResult(ok=False, status="unavailable", error="Configuration Airtel Money incomplete.")
        token, error = self._access_token()
        if error or not token:
            return ProviderResult(ok=False, status="unavailable", error=error or "Jeton indisponible.")
        # TODO Airtel : confirmer que l'enquete se fait bien par notre transaction.id
        # sur /standard/v1/payments/{id} et que la reponse contient amount/currency.
        headers = {
            "Authorization": "Bearer " + token,
            "X-Auth-Token": token,
            "X-Country": self.country,
            "X-Currency": self.currency,
            "Accept": "*/*",
        }
        status, payload, request_error = self._request_json(
            "GET",
            "/standard/v1/payments/" + urlquote(str(reference), safe=""),
            headers=headers,
        )
        if request_error:
            return ProviderResult(ok=False, status="unavailable", error=request_error)
        if payload is None:
            payload = {}
        if status is None or status < 200 or status >= 300:
            message = ""
            if isinstance(payload.get("status"), dict):
                message = str(payload["status"].get("message") or payload["status"].get("code") or "")
            return ProviderResult(
                ok=False,
                status="error",
                provider_status=str(status) if status else "http_error",
                raw=payload,
                error=message or "Statut Airtel Money indisponible.",
            )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        transaction = data.get("transaction") if isinstance(data.get("transaction"), dict) else {}
        code = str(transaction.get("status") or "").upper()
        mapped = AIRTEL_TRANSACTION_STATUS.get(code)
        amount_minor = _extract_amount_minor(transaction, data)
        currency = transaction.get("currency") or data.get("currency")
        if not mapped:
            envelope = payload.get("status") if isinstance(payload.get("status"), dict) else {}
            if envelope.get("success") is False:
                mapped_status = "failed"
            elif not code:
                return ProviderResult(
                    ok=False,
                    status="error",
                    provider_status="missing_status",
                    raw=payload,
                    error="Statut Airtel Money absent de la reponse.",
                )
            else:
                mapped_status = "pending"
            return ProviderResult(
                ok=True,
                status=mapped_status,
                provider_status=code or "unknown",
                reference=transaction.get("id"),
                amount_minor=amount_minor,
                currency=str(currency).upper() if currency else None,
                raw=payload,
                error=transaction.get("message"),
            )
        return ProviderResult(
            ok=True,
            status=mapped,
            provider_status=code,
            reference=transaction.get("id"),
            amount_minor=amount_minor,
            currency=str(currency).upper() if currency else None,
            raw=payload,
            error=transaction.get("message") if mapped == "failed" else None,
        )

    def verify_callback(
        self,
        *,
        headers: Mapping[str, str],
        raw_body: bytes,
        payload: Mapping[str, Any],
    ) -> bool:
        """Verifie l'authenticite d'un callback Airtel Money.

        TODO Airtel : le format officiel exact (entete ``x-digital-signature``
        vs champ ``hash`` du callback, algorithme HMAC/fingerprint et cle) n'a
        pas pu etre verifie sur la documentation en ligne (acces reserve aux
        comptes developpeurs). Implementation prudente actuelle : HMAC-SHA256 du
        corps brut avec AIRTEL_CALLBACK_SECRET (ou, a defaut, AIRTEL_CLIENT_SECRET),
        accepte en hexadecimal ou base64. Sans secret configure, tout callback est
        refuse. Le statut est de toute facon toujours re-interroge cote serveur.
        """
        secret = self.callback_secret or self.client_secret
        if not secret:
            return False
        provided = ""
        lowered = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        for name in ("x-signature", "x-digital-signature", "x-airtel-signature", "signature"):
            if lowered.get(name):
                provided = lowered[name].strip()
                break
        if not provided and isinstance(payload, Mapping):
            provided = str(payload.get("hash") or payload.get("signature") or "").strip()
        if not provided:
            return False
        expected_digest = hmac.new(secret.encode("utf-8"), raw_body or b"", hashlib.sha256).digest()
        candidates = {
            base64.b64encode(expected_digest).decode("ascii"),
            expected_digest.hex(),
        }
        # Certains en-tetes peuvent etre prefixes (ex. "sha256=...").
        if provided.lower().startswith("sha256="):
            provided = provided.split("=", 1)[1].strip()
        return any(hmac.compare_digest(provided, candidate) for candidate in candidates)


def _extract_amount_minor(transaction: Mapping[str, Any], data: Mapping[str, Any]) -> Optional[int]:
    amount = transaction.get("amount")
    currency = transaction.get("currency") or data.get("currency")
    if amount is None and isinstance(transaction.get("transaction"), Mapping):
        nested = transaction["transaction"]
        amount = nested.get("amount")
        currency = nested.get("currency") or currency
    if amount is None:
        return None
    try:
        value = float(str(amount).replace(",", ".").replace(" ", ""))
    except (TypeError, ValueError):
        return None
    currency = str(currency or "").upper()
    if currency == "USD":
        return int(round(value * 100))
    return int(round(value))


def msisdn_country_code(country: str, default: str = "+243") -> str:
    """Indicatif telephonique pour un pays Airtel (repli +243)."""
    return AIRTEL_COUNTRY_CODES.get((country or "").strip().upper(), default)
