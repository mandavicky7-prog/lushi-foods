"""
Lushi Foods - application Flask.

Fonctionnalites :
  - restaurants (creation par un proprietaire), plats avec prix + image,
  - recherche de restaurants (nom/adresse),
  - commandes clients, facture en PDF/HTML,
  - notifications de commande (Web Push et WhatsApp Cloud API / Meta),
  - comptes proprietaire vs client,
  - parametres : devise (CDF/USD, conversion au taux fixe 1 USD = 2 200 CDF),
  - partage de l'application.

Abonnement : formules Standard 15 USD / mois (3 restaurants) et Business
30 USD / mois (6 restaurants + espace publicitaire video) pour le PROPRIETAIRE
uniquement ; les clients sont gratuits. Le reglement se fait par Airtel Money
(mode manuel ou API USSD push). Les commandes se paient directement au restaurant.
"""

import calendar
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
import zipfile
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from io import BytesIO
from urllib.parse import quote_plus, unquote, urlparse

import click
from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

import database
import messaging
import storage

try:
    from airtel_money import (
        AIRTEL_COUNTRY_CODES,
        AirtelMoneyProvider,
        ManualAirtelMoneyProvider,
        PaymentProvider,
        ProviderResult,
        msisdn_country_code,
    )
except Exception:  # pragma: no cover - module toujours present dans le depot
    AIRTEL_COUNTRY_CODES = {}
    AirtelMoneyProvider = None
    ManualAirtelMoneyProvider = None
    PaymentProvider = object
    ProviderResult = None
    def msisdn_country_code(country, default="+243"):
        return default

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_dotenv(path=None):
    """Charge un fichier .env local dans os.environ (sans dependance externe).

    Les variables deja definies dans l'environnement restent prioritaires.
    """
    path = path or os.path.join(BASE_DIR, ".env")
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv()

def _env_flag(name, default=False):
    """Variable d'environnement booleenne (1/true/yes/on)."""
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


DEBUG = _env_flag("FLASK_DEBUG")
DEFAULT_SECRET_KEY = "dev-secret-change-me"

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "frontend", "templates"),
    static_folder=os.path.join(BASE_DIR, "frontend", "static"),
    static_url_path="/static",
)
app.secret_key = os.environ.get("SECRET_KEY") or DEFAULT_SECRET_KEY
if not DEBUG and app.secret_key == DEFAULT_SECRET_KEY:
    raise RuntimeError(
        "SECRET_KEY absente ou egale a la valeur par defaut : definissez SECRET_KEY "
        "dans .env (ou FLASK_DEBUG=1 pour le developpement local)."
    )
# Cookie de session : SameSite=Lax + HttpOnly, et Secure en production (HTTPS).
# SESSION_COOKIE_SECURE est active automatiquement hors debug, sauf si la
# variable d'environnement SESSION_COOKIE_SECURE impose une autre valeur.
SESSION_COOKIE_SECURE = _env_flag("SESSION_COOKIE_SECURE", default=not DEBUG)
# Duree de vie de la session (cookie permanent) : 7 jours par defaut.
SESSION_LIFETIME_DAYS = int(os.environ.get("SESSION_LIFETIME_DAYS", "7") or 7)
app.config.update(
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=SESSION_COOKIE_SECURE,
    PERMANENT_SESSION_LIFETIME=timedelta(days=SESSION_LIFETIME_DAYS),
    # Pas de cache navigateur des fichiers statiques (images mises a jour).
    SEND_FILE_MAX_AGE_DEFAULT=0,
)

# Derriere un load balancer / proxy de confiance (Vercel, Nginx...), on lui
# fait confiance pour X-Forwarded-For/Proto/Host (1 = un seul proxy devant
# l'application). 0 par defaut : aucune confiance aux en-tetes clients.
try:
    PROXY_FIX_HOPS = max(0, int(os.environ.get("PROXY_FIX_HOPS", "0") or 0))
except ValueError:
    PROXY_FIX_HOPS = 0
if PROXY_FIX_HOPS:
    app.wsgi_app = ProxyFix(
        app.wsgi_app,
        x_for=PROXY_FIX_HOPS,
        x_proto=PROXY_FIX_HOPS,
        x_host=PROXY_FIX_HOPS,
        x_port=PROXY_FIX_HOPS,
        x_prefix=PROXY_FIX_HOPS,
    )

# --- Liens publics et connexion ---------------------------------------------
# Duree de vie du lien public de facture (jours, depuis la creation du jeton).
INVOICE_LINK_TTL_DAYS = int(os.environ.get("INVOICE_LINK_TTL_DAYS", "30") or 30)
# Anti force brute : LOGIN_MAX_ATTEMPTS echecs par IP et par email, puis
# blocage de LOGIN_BLOCK_SECONDS (10 minutes par defaut).
LOGIN_MAX_ATTEMPTS = int(os.environ.get("LOGIN_MAX_ATTEMPTS", "5") or 5)
LOGIN_BLOCK_SECONDS = int(os.environ.get("LOGIN_BLOCK_SECONDS", "600") or 600)
# Indicatif utilise pour normaliser les numeros locaux ("0812..." -> "+243812...").
# Ancien nom accepte en repli : DEFAULT_COUNTRY_CODE.
DEFAULT_PHONE_COUNTRY_CODE = os.environ.get(
    "DEFAULT_PHONE_COUNTRY_CODE",
    "+" + os.environ.get("DEFAULT_COUNTRY_CODE", "243").strip().lstrip("+"),
)
_cc_digits = re.sub(r"\D", "", DEFAULT_PHONE_COUNTRY_CODE or "")
if _cc_digits.startswith("00"):
    _cc_digits = _cc_digits[2:]
DEFAULT_PHONE_COUNTRY_CODE = "+" + (_cc_digits or "243")


# --- En-tetes de securite (toutes les reponses) -----------------------------
# Pages a jeton public : aucune fuite de l'URL via le Referer.
TOKEN_PUBLIC_ENDPOINTS = {"delivery_track", "invoice_pdf_public"}


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    referrer = "no-referrer" if request.endpoint in TOKEN_PUBLIC_ENDPOINTS else "same-origin"
    response.headers.setdefault("Referrer-Policy", referrer)
    # Interdit l'inclusion de l'app dans l'iframe d'un autre site. Les iframes
    # SORTANTES (carte Google Maps du suivi livreur) restent autorisees : aucune
    # directive frame-src n'est definie.
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'self'")
    return response


# --- Pages d'erreur ---------------------------------------------------------
ERROR_MESSAGES = {
    403: "Accès refusé. Ce contenu n'est pas accessible avec votre compte.",
    404: "Page introuvable. Le lien est peut-être invalide ou la page a été déplacée.",
    500: "Une erreur interne est survenue. Réessayez dans un instant.",
}


@app.errorhandler(404)
def page_not_found(error):
    return render_template("error.html", code=404, message=ERROR_MESSAGES[404]), 404


@app.errorhandler(403)
def forbidden(error):
    return render_template("error.html", code=403, message=ERROR_MESSAGES[403]), 403


@app.errorhandler(500)
def internal_error(error):
    # Trace complete dans les logs serveur uniquement, jamais dans la reponse.
    original = getattr(error, "original_exception", None) or error
    app.logger.error("Erreur interne : %s", original)
    return render_template("error.html", code=500, message=ERROR_MESSAGES[500]), 500

# --- Images des plats -------------------------------------------------------
UPLOAD_FOLDER = os.path.join(app.instance_path, "uploads")
ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "gif"}
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # 5 Mo par requete

# --- Abonnement -------------------------------------------------------------
# Seul le proprietaire du restaurant paie ; les clients sont gratuits.
# Deux formules par defaut, modifiables dans l'espace admin :
# Standard 15 USD / mois, Business 30 USD / mois.
SUBSCRIPTION_PRICE_USD = 15
SUBSCRIPTION_PERIOD = "mois"
SUBSCRIPTION_CURRENCY = "USD"
SUBSCRIPTION_APPLIES_TO = "owner"
PLAN_DEFAULTS = (
    ("standard", "Standard", 1500),
    ("business", "Business", 3000),
)
PLAN_LABELS = {code: name for code, name, _cents in PLAN_DEFAULTS}
PLAN_MAX_RESTAURANTS = {"standard": 3, "business": 6}
PLAN_FEATURES = {
    "standard": (
        "Jusqu'à 3 restaurants",
        "Menu, plats et prix en USD ou CDF",
        "Commandes et factures clients",
        "Espace propriétaire complet",
    ),
    "business": (
        "Jusqu'à 6 restaurants",
        "Tout le contenu Standard",
        "Espace publicitaire vidéo",
        "Accompagnement prioritaire",
    ),
}
CLIENT_FEATURES = (
    "Commander auprès des restaurants",
    "Suivre ses commandes",
    "Télécharger ses factures (PDF)",
    "Gratuit, sans abonnement",
)
SUBSCRIPTION_STATE_LABELS = {
    "active": "Actif",
    "renewal_due": "À renouveler",
    "late": "En retard",
    "blocked": "Bloqué",
    "payment_pending": "Paiement à confirmer",
}
# Mode de paiement historique (colonne `mode` de subscription_payments).
PAYMENT_MODES = {
    "mobile_money": "Mobile money",
    "cash": "Espèces",
    "bank": "Banque",
    "other": "Autre",
}
# Canal Airtel Money (colonne dediee `airtel_mode`) : manuel ou API USSD push.
AIRTEL_MODE_LABELS = {
    "manual": "Airtel Money (manuel)",
    "api": "Airtel Money (API)",
}
PAYMENT_STATUS_LABELS = {
    "pending": "En attente",
    "confirmed": "Confirmé",
    "rejected": "Refusé",
    "expired": "Expiré",
}
PAYMENT_STATUS_LABELS_ALL = PAYMENT_STATUS_LABELS

# --- Airtel Money -----------------------------------------------------------
# Mode unique de reglement de l'abonnement : "manual" (defaut) ou "api".
# Toutes les valeurs viennent de l'environnement / .env (jamais en dur).
AIRTEL_MODE = (os.environ.get("AIRTEL_MODE", "manual") or "manual").strip().lower()
if AIRTEL_MODE not in ("manual", "api"):
    AIRTEL_MODE = "manual"

# --- SaaS Pay ---------------------------------------------------------------
# Moyen de paiement manuel alternatif (entre la plateforme et les restaurants).
# Pas d'API : le proprietaire paie via SaaS Pay puis declare la reference.
SAASPAY_ENABLED = _env_flag("SAASPAY_ENABLED", default=True)
SAASPAY_NUMBER = os.environ.get("SAASPAY_NUMBER", "").strip()
SAASPAY_INSTRUCTIONS = (
    os.environ.get("SAASPAY_INSTRUCTIONS", "").strip()
    or "Payez votre abonnement via SaaS Pay, puis declarez la reference de transaction ci-dessous."
)
PROVIDER_LABELS = {
    "airtel_money": "Airtel Money",
    "saaspay": "SaaS Pay",
}
AIRTEL_ENV = (os.environ.get("AIRTEL_ENV", "sandbox") or "sandbox").strip().lower()
if AIRTEL_ENV not in ("sandbox", "production"):
    AIRTEL_ENV = "sandbox"
AIRTEL_CLIENT_ID = os.environ.get("AIRTEL_CLIENT_ID", "").strip()
AIRTEL_CLIENT_SECRET = os.environ.get("AIRTEL_CLIENT_SECRET", "").strip()
AIRTEL_COUNTRY = (os.environ.get("AIRTEL_COUNTRY", "CD") or "CD").strip().upper()
AIRTEL_CURRENCY = (os.environ.get("AIRTEL_CURRENCY", "CDF") or "CDF").strip().upper()
if AIRTEL_CURRENCY not in ("USD", "CDF"):
    AIRTEL_CURRENCY = "CDF"
AIRTEL_BASE_URL = os.environ.get("AIRTEL_BASE_URL", "").strip()
AIRTEL_CALLBACK_SECRET = os.environ.get("AIRTEL_CALLBACK_SECRET", "").strip()
AIRTEL_SIGNING_ENABLED = _env_flag("AIRTEL_SIGNING_ENABLED", default=True)


def get_airtel_mode():
    """Mode Airtel actif (manual ou api), lu depuis .env avec repli manuel."""
    raw = os.environ.get("AIRTEL_MODE")
    value = raw if raw is not None else AIRTEL_MODE
    value = (value or "manual").strip().lower()
    return value if value in ("manual", "api") else "manual"


def get_airtel_env():
    raw = os.environ.get("AIRTEL_ENV")
    value = raw if raw is not None else AIRTEL_ENV
    value = (value or "sandbox").strip().lower()
    return value if value in ("sandbox", "production") else "sandbox"


def get_airtel_currency():
    raw = os.environ.get("AIRTEL_CURRENCY")
    value = raw if raw is not None else AIRTEL_CURRENCY
    value = (value or "CDF").strip().upper()
    return value if value in ("USD", "CDF") else "CDF"


def get_airtel_country():
    raw = os.environ.get("AIRTEL_COUNTRY")
    value = raw if raw is not None else AIRTEL_COUNTRY
    return (value or "CD").strip().upper()


def get_airtel_client_id():
    raw = os.environ.get("AIRTEL_CLIENT_ID")
    return (raw if raw is not None else AIRTEL_CLIENT_ID or "").strip()


def get_airtel_client_secret():
    raw = os.environ.get("AIRTEL_CLIENT_SECRET")
    return (raw if raw is not None else AIRTEL_CLIENT_SECRET or "").strip()


def get_airtel_base_url():
    raw = os.environ.get("AIRTEL_BASE_URL")
    return (raw if raw is not None else AIRTEL_BASE_URL or "").strip()


def get_airtel_callback_secret():
    raw = os.environ.get("AIRTEL_CALLBACK_SECRET")
    return (raw if raw is not None else AIRTEL_CALLBACK_SECRET or "").strip()


def get_payment_provider(mode=None, settings=None):
    """Retourne le fournisseur Airtel Money (interface PaymentProvider).

    Un fournisseur de test peut etre injecte via
    ``app.config["PAYMENT_PROVIDER"]`` (ou une fabrique
    ``app.config["PAYMENT_PROVIDER_FACTORY"](mode)``).
    """
    mode = (mode or get_airtel_mode()).strip().lower()
    if mode == "manual":
        if ManualAirtelMoneyProvider is not None:
            return ManualAirtelMoneyProvider()
        return None
    override = app.config.get("PAYMENT_PROVIDER")
    if override is not None:
        # Fournisseur injecte (tests ou integration future) : prioritaire des
        # que le mode API est demande.
        return override
    factory = app.config.get("PAYMENT_PROVIDER_FACTORY")
    if callable(factory):
        return factory(mode)
    if AirtelMoneyProvider is None:
        return None
    return AirtelMoneyProvider(
        env=get_airtel_env(),
        client_id=get_airtel_client_id(),
        client_secret=get_airtel_client_secret(),
        country=get_airtel_country(),
        currency=get_airtel_currency(),
        base_url=get_airtel_base_url(),
        signing_enabled=AIRTEL_SIGNING_ENABLED,
        callback_secret=get_airtel_callback_secret(),
    )


def airtel_msisdn_country_code():
    return msisdn_country_code(get_airtel_country(), default="+243")


def normalize_airtel_msisdn(value):
    """Normalise un numero Airtel Money au format E.164 (+243 par defaut)."""
    if not value:
        return None
    text = str(value).strip()
    plain = re.sub(r"\D", "", text)
    if not plain:
        return None
    country = airtel_msisdn_country_code()
    prefix = country.lstrip("+")
    if text.startswith("+"):
        normalized = "+" + plain
    elif plain.startswith("00") and len(plain) > 2:
        normalized = "+" + plain[2:]
    elif plain.startswith(prefix) and len(plain) > len(prefix):
        normalized = "+" + plain
    else:
        if plain.startswith("0"):
            plain = plain[1:]
        normalized = "+" + prefix + plain
    return normalized if is_valid_phone(normalized) else None


def mask_phone(value):
    """Masque un numero : seuls les 3 derniers chiffres restent visibles."""
    digits = re.sub(r"\D", "", value or "")
    if not digits:
        return "—"
    if len(digits) <= 3:
        return "***" + digits
    return "***" + digits[-3:]


def _now_iso_after(minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=int(minutes))).strftime(
        "%Y-%m-%d %H:%M:%S UTC"
    )


def _seconds_until(iso_text, default=0):
    """Secondes restantes avant une date texte ISO (0 si depassee/invalide)."""
    if not iso_text:
        return int(default or 0)
    text = str(iso_text).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S UTC", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            target = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            return max(0, int((target - datetime.now(timezone.utc)).total_seconds()))
        except ValueError:
            continue
    return 0
# Fuseau horaire de l'application (calculs d'echeance et de statistiques).
APP_TIMEZONE = os.environ.get("APP_TIMEZONE", "Africa/Lubumbashi")
# Migration des proprietaires existants : duree de depart (jours) ou date
# d'echeance explicite (AAAA-MM-JJ). Par defaut : 30 jours a partir du
# deploiement / de la migration.
EXISTING_OWNER_START_DAYS = int(os.environ.get("EXISTING_OWNER_START_DAYS", "30") or 30)
EXISTING_OWNER_START_DATE = os.environ.get("EXISTING_OWNER_START_DATE", "").strip()

# --- Preferences d'affichage (devise) ---------------------------------------
# Les montants sont stockes en cents USD (devise de reference) et convertis
# a l'affichage avec un taux fixe : 1 USD = 2 200 CDF.
CURRENCIES = {
    "CDF": "FC",
    "USD": "$",
}
CURRENCY_RATES = {"USD": 1.0, "CDF": 2200.0}
USD_TO_CDF = CURRENCY_RATES["CDF"]
# Un cent USD vaut exactement 22 FC (2200 / 100), ce qui permet des
# conversions sans perte entre les deux devises.
CDF_PER_USD_CENT = int(USD_TO_CDF // 100)
DEFAULT_CURRENCY = "USD"

# URL publique HTTPS de l'app (liens de suivi envoyes au livreur).
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
# Ancien nom de la colonne de rappels (migration idempotente uniquement).
_LEGACY_REMINDERS_COLUMN = "twil" "io_reminders_enabled"

# --- Fournisseur de messages WhatsApp (Cloud API de Meta) -------------------
# Un seul numero d'envoi pour toute la plateforme. Aucun secret dans le code.
WHATSAPP_ACCESS_TOKEN = os.environ.get("WHATSAPP_ACCESS_TOKEN", "")
WHATSAPP_BUSINESS_ACCOUNT_ID = os.environ.get("WHATSAPP_BUSINESS_ACCOUNT_ID", "")
WHATSAPP_PHONE_NUMBER_ID = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "")
WHATSAPP_API_VERSION = os.environ.get(
    "WHATSAPP_API_VERSION", messaging.DEFAULT_API_VERSION
) or messaging.DEFAULT_API_VERSION
WHATSAPP_TEMPLATE_LANG = os.environ.get(
    "WHATSAPP_TEMPLATE_LANG", messaging.DEFAULT_TEMPLATE_LANG
) or messaging.DEFAULT_TEMPLATE_LANG
WHATSAPP_TEMPLATE_NEW_ORDER = os.environ.get(
    "WHATSAPP_TEMPLATE_NEW_ORDER", "nouvelle_commande"
) or "nouvelle_commande"
WHATSAPP_TEMPLATE_DELIVERY_LINK = os.environ.get(
    "WHATSAPP_TEMPLATE_DELIVERY_LINK", "lien_livreur"
) or "lien_livreur"
WHATSAPP_TEMPLATE_SUBSCRIPTION_REMINDER = os.environ.get(
    "WHATSAPP_TEMPLATE_SUBSCRIPTION_REMINDER", "rappel_abonnement"
) or "rappel_abonnement"
WHATSAPP_TEMPLATE_TEST = os.environ.get(
    "WHATSAPP_TEMPLATE_TEST", "test_whatsapp"
) or "test_whatsapp"
WHATSAPP_VERIFY_TOKEN = os.environ.get("WHATSAPP_VERIFY_TOKEN", "")
WHATSAPP_APP_SECRET = os.environ.get("WHATSAPP_APP_SECRET", "")

# Web Push (VAPID) - notifications navigateur sans service tiers.
VAPID_PUBLIC_KEY = (os.environ.get("VAPID_PUBLIC_KEY", "") or "").strip()
VAPID_PRIVATE_KEY = (os.environ.get("VAPID_PRIVATE_KEY", "") or "").strip()
VAPID_SUBJECT = (os.environ.get("VAPID_SUBJECT", "") or "mailto:admin@lushifoods.com").strip()


def whatsapp_configured():
    """Vrai si le fournisseur WhatsApp Cloud API est configure."""
    return bool(WHATSAPP_ACCESS_TOKEN and WHATSAPP_PHONE_NUMBER_ID)


def get_message_provider():
    """Retourne le fournisseur de messages actif (ou NullProvider)."""
    if whatsapp_configured():
        return messaging.WhatsAppCloudProvider(
            WHATSAPP_ACCESS_TOKEN,
            WHATSAPP_PHONE_NUMBER_ID,
            WHATSAPP_API_VERSION,
            business_account_id=WHATSAPP_BUSINESS_ACCOUNT_ID,
        )
    return messaging.NullProvider()


def whatsapp_template_params(kind, **values):
    """Construit les parametres positionnels nettoyes d'un modele."""
    orders = {
        "new_order": ("restaurant", "order", "total", "link"),
        "delivery_link": ("order", "link"),
        "subscription_reminder": ("restaurant", "due_date", "plan"),
    }
    keys = orders.get(kind, ())
    return [messaging.clean_template_param(values.get(key, "")) for key in keys]

# --- Contact Lushi Foods ----------------------------------------------------
# Coordonnees de contact informatives (l'abonnement se paie par Airtel Money).
LUSHI_CONTACT_PHONE = os.environ.get("LUSHI_CONTACT_PHONE", "").strip()
LUSHI_CONTACT_EMAIL = os.environ.get("LUSHI_CONTACT_EMAIL", "").strip()


def public_base_url():
    """Base publique de l'application (config, Vercel ou requete en cours)."""
    raw = os.environ.get("PUBLIC_BASE_URL")
    base = (raw if raw is not None else PUBLIC_BASE_URL or "").rstrip("/")
    if base:
        return base
    vercel = (os.environ.get("VERCEL_URL") or "").strip().rstrip("/")
    if vercel:
        return "https://" + vercel.replace("https://", "").replace("http://", "")
    if has_request_context():
        return request.url_root.rstrip("/")
    return ""


def public_url(endpoint, **values):
    """URL absolue publique (PUBLIC_BASE_URL si definie, sinon hote de la requete)."""
    base = public_base_url()
    try:
        path = url_for(endpoint, **values)
    except RuntimeError:
        path = "/" + str(endpoint).strip("/")
    if base:
        return base + path
    if has_request_context():
        try:
            return url_for(endpoint, _external=True, **values)
        except RuntimeError:
            return path
    # Hors requete (worker/thread) sans PUBLIC_BASE_URL : chemin relatif.
    return path


def public_path_url(path):
    """URL absolue a partir d'un chemin local (utile hors requete/worker)."""
    path = "/" + str(path or "").lstrip("/")
    base = public_base_url()
    if base:
        return base + path
    if has_request_context():
        return request.url_root.rstrip("/") + path
    return path


def public_track_url(token):
    """URL absolue du suivi livreur."""
    return public_url("delivery_track", token=token)

# --- Roles ------------------------------------------------------------------
ROLE_OWNER = "owner"
ROLE_CLIENT = "client"
ROLE_ADMIN = "admin"
# Le role admin n'est jamais proposable a l'inscription.
REGISTER_ROLES = (ROLE_OWNER, ROLE_CLIENT)
ROLES = (ROLE_OWNER, ROLE_CLIENT, ROLE_ADMIN)

# --- Catalogue / commandes --------------------------------------------------
MENU_CATEGORIES = ("Entrées", "Plats", "Desserts", "Boissons", "Autres")
SORT_OPTIONS = {
    "": "Pertinence",
    "price_asc": "Prix croissant",
    "price_desc": "Prix décroissant",
    "name": "Nom (A-Z)",
}
ORDER_STATUSES = {
    "pending": "En attente",
    "preparing": "En préparation",
    "ready": "Prête",
    "delivered": "Livrée",
    "cancelled": "Annulée",
}
# Icones photo par aliment (frontend/static/img/food/) : affichees sur les
# cartes des plats sans photo uploadée, quand le nom/description correspond.
FOOD_ICONS = {
    "pizza": "img/food/pizza.png",
    "poulet-frit": "img/food/poulet.png",
    "sprite": "img/food/sprite.png",
    "donut": "img/food/donut.png",
    "salade": "img/food/salade.png",
    "wrap": "img/food/wrap.png",
    # Assiette par defaut : remplace l'emoji assiette partout ou il apparait.
    "assiette": "img/food/assiette-2.png",
}
# Icones photo des categories (cercles).
CATEGORY_ICON_IMAGES = {
    "Entrées": FOOD_ICONS["salade"],
    "Plats": FOOD_ICONS["pizza"],
    "Desserts": FOOD_ICONS["donut"],
    "Boissons": FOOD_ICONS["sprite"],
    "Autres": FOOD_ICONS["poulet-frit"],
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('owner', 'client', 'admin')),
    name          TEXT,
    phone         TEXT,
    latitude      REAL,
    longitude     REAL,
    whatsapp_opt_in    INTEGER NOT NULL DEFAULT 0,
    whatsapp_opt_in_at TEXT,
    created_at    TEXT NOT NULL
);

-- Formules d'abonnement. Les limites sont optionnelles (NULL = illimite) :
-- aucune limite n'est inventee par defaut.
CREATE TABLE IF NOT EXISTS plans (
    code                  TEXT PRIMARY KEY,
    name                  TEXT NOT NULL,
    price_cents           INTEGER NOT NULL,
    max_restaurants       INTEGER,
    max_items             INTEGER,
    whatsapp_monthly_quota INTEGER,
    active                INTEGER NOT NULL DEFAULT 1,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL
);

-- Un abonnement par proprietaire (owner_id unique).
CREATE TABLE IF NOT EXISTS subscriptions (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id           INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    plan_code          TEXT NOT NULL DEFAULT 'standard' REFERENCES plans(code),
    pending_plan_code  TEXT,
    current_period_end TEXT,
    grace_days         INTEGER,
    manual_block       INTEGER NOT NULL DEFAULT 0,
    notes              TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

-- Parametres globaux de la plateforme (une seule ligne, id = 1).
CREATE TABLE IF NOT EXISTS admin_settings (
    id                         INTEGER PRIMARY KEY CHECK (id = 1),
    period_months              INTEGER NOT NULL DEFAULT 1,
    default_grace_days         INTEGER NOT NULL DEFAULT 3,
    reminder_days              INTEGER NOT NULL DEFAULT 7,
    payment_instructions       TEXT NOT NULL DEFAULT '',
    subscription_reminders_enabled INTEGER NOT NULL DEFAULT 0,
    airtel_money_number        TEXT NOT NULL DEFAULT '',
    payment_expiry_minutes     INTEGER NOT NULL DEFAULT 30,
    payment_max_attempts_per_hour INTEGER NOT NULL DEFAULT 5,
    escalation_delay_minutes   INTEGER NOT NULL DEFAULT 3,
    whatsapp_utility_rate_usd  REAL NOT NULL DEFAULT 0.0046,
    whatsapp_cost_alert_percent INTEGER NOT NULL DEFAULT 80,
    updated_at                 TEXT
);

-- Journal des actions admin (qui, quoi, quand, sur quel abonnement).
CREATE TABLE IF NOT EXISTS admin_audit_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id        INTEGER,
    admin_email     TEXT,
    action          TEXT NOT NULL,
    subscription_id INTEGER,
    owner_id        INTEGER,
    details         TEXT,
    created_at      TEXT NOT NULL
);

-- Statistiques de visites : agregats par jour uniquement, aucune IP ni
-- User-Agent ni chemin detaille. Les hachages d'unicite sont purges > 2 jours.
CREATE TABLE IF NOT EXISTS site_stats_daily (
    day             TEXT PRIMARY KEY,
    unique_visitors INTEGER NOT NULL DEFAULT 0,
    page_views      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS site_stats_visitors (
    day          TEXT NOT NULL,
    visitor_hash TEXT NOT NULL,
    PRIMARY KEY (day, visitor_hash)
);

CREATE TABLE IF NOT EXISTS restaurants (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id            INTEGER REFERENCES users(id) ON DELETE SET NULL,
    name                TEXT NOT NULL,
    address             TEXT NOT NULL,
    owner_name          TEXT,
    owner_phone         TEXT NOT NULL,
    latitude            REAL,
    longitude           REAL,
    subscription_price  INTEGER NOT NULL DEFAULT 15,
    subscription_status TEXT NOT NULL DEFAULT 'active',
    subscription_until  TEXT,
    subscription_current_period_end TEXT,
    logo_filename       TEXT,
    created_at          TEXT NOT NULL
);

-- Paiements d'abonnement (declarations "J'ai paye" ou saisie admin).
-- Aucun paiement de commande n'existe : les commandes se reglent au restaurant.
CREATE TABLE IF NOT EXISTS subscription_payments (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id               INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    plan_code              TEXT NOT NULL,
    reference_amount_cents INTEGER NOT NULL DEFAULT 0,
    currency               TEXT NOT NULL DEFAULT 'USD',
    amount_minor           INTEGER NOT NULL DEFAULT 0,
    mode                   TEXT NOT NULL DEFAULT 'mobile_money',
    reference              TEXT,
    paid_at                TEXT NOT NULL,
    periods                INTEGER NOT NULL DEFAULT 1,
    period_start           TEXT,
    period_end             TEXT,
    status                 TEXT NOT NULL DEFAULT 'pending'
                               CHECK (status IN ('pending', 'confirmed', 'rejected', 'expired')),
    recorded_by            TEXT NOT NULL DEFAULT 'owner',
    recorded_by_id         INTEGER,
    note                   TEXT,
    created_at             TEXT NOT NULL,
    reviewed_at            TEXT,
    reviewed_by            INTEGER,
    provider               TEXT DEFAULT 'airtel_money',
    provider_reference     TEXT,
    provider_status        TEXT,
    msisdn                 TEXT,
    airtel_mode            TEXT,
    requested_at           TEXT,
    confirmed_at           TEXT,
    expires_at             TEXT,
    raw_callback           TEXT
);

CREATE TABLE IF NOT EXISTS menu_items (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    name           TEXT NOT NULL,
    description    TEXT,
    category       TEXT,
    price_cents    INTEGER NOT NULL,
    price_currency TEXT,
    price_amount   INTEGER,
    image_filename TEXT,
    created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    restaurant_id    INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    customer_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    customer_name    TEXT,
    customer_phone   TEXT,
    delivery_address TEXT,
    delivery_token   TEXT,
    invoice_token    TEXT,
    invoice_token_created_at TEXT,
    invoice_token_expires_at TEXT,
    courier_phone    TEXT,
    currency         TEXT NOT NULL DEFAULT 'USD',
    status           TEXT NOT NULL DEFAULT 'pending',
    total_cents      INTEGER NOT NULL,
    total_amount     INTEGER,
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_items (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id       INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    menu_item_id   INTEGER REFERENCES menu_items(id) ON DELETE SET NULL,
    name           TEXT NOT NULL,
    price_cents    INTEGER NOT NULL,
    price_currency TEXT,
    price_amount   INTEGER,
    quantity       INTEGER NOT NULL,
    size_label     TEXT,
    extras_label   TEXT,
    unit_currency  TEXT,
    unit_amount    INTEGER
);

-- Tailles et ingredients par plat (facultatifs : un plat sans ligne garde le
-- comportement d'origine). Les supplements suivent le meme stockage que les prix.
CREATE TABLE IF NOT EXISTS menu_item_sizes (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    menu_item_id   INTEGER NOT NULL REFERENCES menu_items(id) ON DELETE CASCADE,
    label          TEXT NOT NULL,
    detail         TEXT,
    price_cents    INTEGER NOT NULL DEFAULT 0,
    price_currency TEXT,
    price_amount   INTEGER,
    position       INTEGER NOT NULL DEFAULT 0,
    is_default     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS menu_item_extras (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    menu_item_id   INTEGER NOT NULL REFERENCES menu_items(id) ON DELETE CASCADE,
    name           TEXT NOT NULL,
    price_cents    INTEGER NOT NULL DEFAULT 0,
    price_currency TEXT,
    price_amount   INTEGER,
    image_filename TEXT,
    position       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS notifications (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        INTEGER REFERENCES orders(id) ON DELETE CASCADE,
    recipient_phone TEXT NOT NULL,
    channel         TEXT NOT NULL,
    message         TEXT NOT NULL,
    status          TEXT NOT NULL,
    provider_message_id TEXT,
    error_code      TEXT,
    error_message   TEXT,
    read_at         TEXT,
    created_at      TEXT NOT NULL
);

-- File d'envoi fiable (Web Push + WhatsApp) : idempotente et sans donnee
-- personnelle copiee (seules des references commande/abonnement sont gardees).
CREATE TABLE IF NOT EXISTS notification_deliveries (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id            INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind                TEXT NOT NULL
                        CHECK (kind IN ('new_order', 'delivery_link', 'subscription_reminder')),
    channel             TEXT NOT NULL CHECK (channel IN ('push', 'whatsapp')),
    order_id            INTEGER REFERENCES orders(id) ON DELETE CASCADE,
    subscription_id     INTEGER,
    status              TEXT NOT NULL DEFAULT 'scheduled'
                        CHECK (status IN ('scheduled', 'sending', 'sent', 'delivered',
                                          'failed', 'skipped', 'cancelled')),
    skip_reason         TEXT,
    scheduled_at        TEXT NOT NULL,
    attempts            INTEGER NOT NULL DEFAULT 0,
    sent_at             TEXT,
    delivered_at        TEXT,
    read_at             TEXT,
    acknowledged_at     TEXT,
    provider_message_id TEXT,
    error_code          TEXT,
    error_message       TEXT,
    dedupe_key          TEXT NOT NULL UNIQUE,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_deliveries_order_channel_kind
    ON notification_deliveries(order_id, channel, kind)
    WHERE order_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_deliveries_due
    ON notification_deliveries(status, scheduled_at);
CREATE INDEX IF NOT EXISTS idx_deliveries_owner
    ON notification_deliveries(owner_id, created_at);

-- Abonnements Web Push des proprietaires (max 5 appareils actifs par compte).
CREATE TABLE IF NOT EXISTS push_subscriptions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    endpoint        TEXT NOT NULL UNIQUE,
    p256dh          TEXT NOT NULL,
    auth            TEXT NOT NULL,
    label           TEXT,
    created_at      TEXT NOT NULL,
    last_success_at TEXT,
    failure_count   INTEGER NOT NULL DEFAULT 0,
    active          INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_push_subscriptions_user
    ON push_subscriptions(user_id, active);

CREATE TABLE IF NOT EXISTS login_attempts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ip           TEXT,
    email        TEXT,
    attempted_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_login_attempts_ip ON login_attempts(ip, attempted_at);
CREATE INDEX IF NOT EXISTS idx_login_attempts_email ON login_attempts(email, attempted_at);
"""


# --- Utilitaires ------------------------------------------------------------
def now_utc():
    """Horloge injectable (les tests peuvent la remplacer)."""
    return datetime.now(timezone.utc)


def _format_utc(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def now_iso():
    return _format_utc(now_utc())


def now_iso_after(minutes):
    return _format_utc(now_utc() + timedelta(minutes=float(minutes or 0)))


# Replis si la base de fuseaux (tzdata) n'est pas disponible sous Windows.
_TZ_FALLBACK_OFFSETS = {
    "UTC": 0,
    "Etc/UTC": 0,
    "Africa/Lubumbashi": 2,
    "Africa/Kinshasa": 1,
    "Africa/Johannesburg": 2,
    "Africa/Lagos": 1,
    "Africa/Nairobi": 3,
    "Europe/Paris": 1,
    "Europe/London": 0,
    "America/New_York": -5,
    "America/Los_Angeles": -8,
    "Pacific/Kiritimati": 14,
    "Pacific/Honolulu": -10,
    "Pacific/Pago_Pago": -11,
}


def app_timezone():
    """Objet fuseau horaire de APP_TIMEZONE (repli sur un decalage fixe)."""
    name = (APP_TIMEZONE or "Africa/Lubumbashi").strip() or "Africa/Lubumbashi"
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        return timezone(timedelta(hours=_TZ_FALLBACK_OFFSETS.get(name, 2)))


def local_now():
    """Heure locale de l'application dans APP_TIMEZONE."""
    return datetime.now(app_timezone())


def local_today():
    """Date du jour dans APP_TIMEZONE."""
    return local_now().date()


def _as_date(value, default=None):
    """Convertit une date / datetime / texte ISO en objet date."""
    if value is None or value == "":
        return default
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return default
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return default


def _date_text(value):
    moment = _as_date(value)
    return moment.isoformat() if moment else None


def _parse_amount_text(value):
    """Texte de montant saisi ('9,99 $', '2 200 FC') -> nombre positif."""
    if value is None:
        raise ValueError("montant manquant")
    text = (
        str(value)
        .strip()
        .upper()
        .replace("CDF", "")
        .replace("FC", "")
        .replace("$", "")
        .replace(",", ".")
        .replace(" ", "")
    )
    if text == "":
        raise ValueError("montant vide")
    amount = float(text)
    if amount < 0:
        raise ValueError("montant negatif")
    return amount


def to_minor(value, currency=None):
    """Montant saisi -> unite mineure de sa devise.

    USD : cents (9.99 -> 999) ; CDF : francs entiers (5 000 -> 5000).
    """
    currency = currency or get_currency()
    amount = _parse_amount_text(value)
    if currency == "CDF":
        return round(amount)
    return round(amount * 100)


def minor_to_usd_cents(minor, currency):
    """Unite mineure d'une devise -> cents USD (devise de reference)."""
    if currency == "CDF":
        return round((minor or 0) / CDF_PER_USD_CENT)
    return int(minor or 0)


def usd_cents_to_minor(cents, currency):
    """Cents USD -> unite mineure d'une devise, au taux fixe."""
    if currency == "CDF":
        return int(cents or 0) * CDF_PER_USD_CENT
    return int(cents or 0)


def convert_minor(minor, from_currency, to_currency):
    """Convertit un montant entre devises sans modifier la valeur d'origine."""
    if (from_currency or "USD") == (to_currency or "USD"):
        return int(minor or 0)
    return usd_cents_to_minor(minor_to_usd_cents(minor, from_currency), to_currency)


def to_cents(value, currency=None):
    """Convertit un montant saisi dans `currency` en cents USD (devise de reference)."""
    currency = currency or get_currency()
    return minor_to_usd_cents(to_minor(value, currency), currency)


def parse_price(value, currency=None):
    """Saisie d'un prix -> (cents USD, unite mineure dans la devise saisie)."""
    currency = currency or get_currency()
    minor = to_minor(value, currency)
    return minor_to_usd_cents(minor, currency), minor


def get_currency():
    """Devise choisie (session), avec repli sur USD hors requete."""
    try:
        code = session.get("currency", DEFAULT_CURRENCY)
    except RuntimeError:
        code = DEFAULT_CURRENCY
    return code if code in CURRENCIES else DEFAULT_CURRENCY


def _sans_accents(text):
    return "".join(
        c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c)
    )


# Validation maison au format E.164 (aucune dependance) :
#   "+" suivi de 8 a 15 chiffres, le premier chiffre (indicatif pays) non nul.
# Reference : plan de numerotation ITU-T E.164 (max 15 chiffres).
E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")
PHONE_FORMAT_ERROR = (
    "Numéro de téléphone invalide. Utilisez le format international, "
    "ex. +243 812 345 678."
)


def normalize_phone(value):
    """Normalise un numero au format international E.164 (+243...).

    Regles documentees :
    - "+216 20 123 456" -> "+21620123456" (prefixe international conserve) ;
    - "00 243 812 ..."  -> "+243812345678" ("00" = prefixe international) ;
    - "0812 345 678"    -> "+243812345678" (numero local : indicatif
      DEFAULT_PHONE_COUNTRY_CODE, zero initial retire) ;
    - "243812345678"    -> "+243812345678" (deja prefixe par l'indicatif local) ;
    - les separateurs (espaces, points, tirets, parentheses) sont ignores.
    Un texte sans chiffre est renvoye tel quel (puis refuse par la validation).
    """
    if not value:
        return value
    text = str(value).strip()
    plain = re.sub(r"\D", "", text)
    if not plain:
        return text
    country = DEFAULT_PHONE_COUNTRY_CODE.lstrip("+")
    if text.startswith("+"):
        return "+" + plain
    if plain.startswith("00") and len(plain) > 2:
        return "+" + plain[2:]
    if plain.startswith(country) and len(plain) > len(country):
        return "+" + plain
    if plain.startswith("0"):
        plain = plain[1:]
    return "+" + country + plain if plain else text


def is_valid_phone(value):
    """Vrai si le numero est deja au format E.164 (voir E164_RE)."""
    return bool(E164_RE.match((value or "").strip()))


def clean_phone(value):
    """Normalise puis valide un numero.

    Retourne (numero, erreur) : numero vide et aucune erreur si la saisie est
    vide ; (None, message) si le numero est invalide.
    """
    phone = normalize_phone((value or "").strip())
    if not phone:
        return "", None
    if not is_valid_phone(phone):
        return None, PHONE_FORMAT_ERROR
    return phone, None


def subscription_active(restaurant):
    """Abonnement actif : statut 'active' et echeance non depassee (si definie).

    L'acces est active manuellement apres reglement direct aupres de Lushi Foods.
    L'echeance (`subscription_current_period_end`, ou l'ancienne colonne
    `subscription_until`) est verifiee si elle est renseignee. Les statuts
    `past_due`, `canceled` et `inactive` sont refuses.
    """
    if restaurant is None:
        return False
    if (restaurant["subscription_status"] or "") != "active":
        return False
    keys = restaurant.keys()
    end = None
    if "subscription_current_period_end" in keys:
        end = restaurant["subscription_current_period_end"]
    if not end and "subscription_until" in keys:
        end = restaurant["subscription_until"]
    if not end:
        return True
    return str(end)[:10] >= now_iso()[:10]


def add_months(start, months):
    """Ajoute des mois a une date (jour borne au dernier jour du mois cible)."""
    month_index = start.month - 1 + months
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


# --- Formules, abonnements et paiements directs -----------------------------
def get_admin_settings(db=None, ensure=True):
    """Parametres admin (ligne unique id = 1) sous forme de dict."""
    db = db or get_db()
    row = db.execute("SELECT * FROM admin_settings WHERE id = 1").fetchone()
    if row is None and ensure:
        db.execute(
            """INSERT INTO admin_settings
                   (id, period_months, default_grace_days, reminder_days,
                    payment_instructions, subscription_reminders_enabled,
                    airtel_money_number, payment_expiry_minutes,
                    payment_max_attempts_per_hour, escalation_delay_minutes,
                    whatsapp_utility_rate_usd, whatsapp_cost_alert_percent,
                    updated_at)
               VALUES (1, 1, 3, 7, '', 0, '', 30, 5, 3, 0.0046, 80, ?)""",
            (now_iso(),),
        )
        db.commit()
        row = db.execute("SELECT * FROM admin_settings WHERE id = 1").fetchone()
    if row is None:
        return {
            "id": 1,
            "period_months": 1,
            "default_grace_days": 3,
            "reminder_days": 7,
            "payment_instructions": "",
            "subscription_reminders_enabled": 0,
            "airtel_money_number": "",
            "payment_expiry_minutes": 30,
            "payment_max_attempts_per_hour": 5,
            "escalation_delay_minutes": 3,
            "whatsapp_utility_rate_usd": 0.0046,
            "whatsapp_cost_alert_percent": 80,
            "updated_at": None,
        }
    data = dict(row)
    data.setdefault("subscription_reminders_enabled", 0)
    data.setdefault("airtel_money_number", "")
    data.setdefault("payment_expiry_minutes", 30)
    data.setdefault("payment_max_attempts_per_hour", 5)
    data.setdefault("escalation_delay_minutes", 3)
    data.setdefault("whatsapp_utility_rate_usd", 0.0046)
    data.setdefault("whatsapp_cost_alert_percent", 80)
    return data


def update_admin_settings(db, values):
    """Met a jour les parametres admin (champs autorises uniquement)."""
    current = get_admin_settings(db)
    allowed_int = {
        "period_months": (1, 120),
        "default_grace_days": (0, 365),
        "reminder_days": (0, 365),
        "subscription_reminders_enabled": (0, 1),
        "payment_expiry_minutes": (1, 1440),
        "payment_max_attempts_per_hour": (1, 100),
        "escalation_delay_minutes": (0, 1440),
        "whatsapp_cost_alert_percent": (1, 500),
    }
    updates = {}
    for key, (low, high) in allowed_int.items():
        if key not in values:
            continue
        try:
            number = int(values[key])
        except (TypeError, ValueError):
            continue
        updates[key] = max(low, min(high, number))
    if "payment_instructions" in values:
        updates["payment_instructions"] = str(values["payment_instructions"] or "").strip()[:4000]
    if "airtel_money_number" in values:
        updates["airtel_money_number"] = str(values["airtel_money_number"] or "").strip()[:160]
    if "whatsapp_utility_rate_usd" in values and str(values["whatsapp_utility_rate_usd"]).strip() != "":
        try:
            rate = float(str(values["whatsapp_utility_rate_usd"]).replace(",", "."))
        except (TypeError, ValueError):
            rate = None
        if rate is not None and 0 <= rate <= 10:
            updates["whatsapp_utility_rate_usd"] = rate
    if not updates:
        return current
    updates["updated_at"] = now_iso()
    assignments = ", ".join(f"{key} = ?" for key in updates)
    db.execute(
        f"UPDATE admin_settings SET {assignments} WHERE id = 1",
        [*updates.values()],
    )
    return get_admin_settings(db)


def ensure_default_plans(db=None):
    """Cree les formules Standard et Business si elles n'existent pas."""
    db = db or get_db()
    now = now_iso()
    for code, name, price_cents in PLAN_DEFAULTS:
        db.execute(
            """INSERT OR IGNORE INTO plans
                   (code, name, price_cents, max_restaurants, max_items, active,
                    created_at, updated_at)
               VALUES (?, ?, ?, ?, NULL, 1, ?, ?)""",
            (code, name, price_cents, PLAN_MAX_RESTAURANTS.get(code), now, now),
        )
        # Migration : limites Standard 3 / Business 6 si non renseignees.
        db.execute(
            """UPDATE plans SET max_restaurants = ?, updated_at = ?
               WHERE code = ? AND max_restaurants IS NULL""",
            (PLAN_MAX_RESTAURANTS.get(code), now, code),
        )
    return db.execute("SELECT * FROM plans ORDER BY price_cents, code").fetchall()


def get_plans(db=None, active_only=False):
    db = db or get_db()
    sql = "SELECT * FROM plans"
    if active_only:
        sql += " WHERE active = 1"
    return db.execute(sql + " ORDER BY price_cents, code").fetchall()


def get_plan(code, db=None):
    db = db or get_db()
    code = (code or "standard").strip().lower()
    return db.execute("SELECT * FROM plans WHERE code = ?", (code,)).fetchone()


def _owner_id(owner):
    if owner is None:
        return None
    if isinstance(owner, int):
        return owner
    try:
        return owner["id"]
    except (KeyError, TypeError, IndexError):
        return getattr(owner, "id", None)


def _owner_row(owner, db):
    if owner is None or isinstance(owner, int):
        return db.execute("SELECT * FROM users WHERE id = ?", (owner,)).fetchone()
    if hasattr(owner, "keys"):
        return owner
    return db.execute("SELECT * FROM users WHERE id = ?", (_owner_id(owner),)).fetchone()


def get_subscription(owner, db=None):
    db = db or get_db()
    owner_id = _owner_id(owner)
    if not owner_id:
        return None
    return db.execute(
        "SELECT * FROM subscriptions WHERE owner_id = ?", (owner_id,)
    ).fetchone()


def ensure_subscription(owner, db=None, plan_code="standard", current_period_end=None):
    """Retourne l'abonnement du proprietaire, en le creant au besoin."""
    db = db or get_db()
    owner_id = _owner_id(owner)
    sub = get_subscription(owner_id, db)
    if sub is not None:
        return sub
    now = now_iso()
    plan_code = plan_code if get_plan(plan_code, db) is not None else "standard"
    db.execute(
        """INSERT OR IGNORE INTO subscriptions
               (owner_id, plan_code, current_period_end, grace_days, manual_block,
                notes, created_at, updated_at)
           VALUES (?, ?, ?, NULL, 0, NULL, ?, ?)""",
        (owner_id, plan_code, _date_text(current_period_end), now, now),
    )
    if current_period_end:
        db.execute(
            """UPDATE restaurants
               SET subscription_status = 'active',
                   subscription_current_period_end = ?
               WHERE owner_id = ?""",
            (_date_text(current_period_end), owner_id),
        )
    return get_subscription(owner_id, db)


def subscription_base_state(owner, today=None, db=None):
    """Etat d'abonnement calcule a la volee (sans tenir compte des pending)."""
    db = db or get_db()
    today = _as_date(today, local_today())
    sub = get_subscription(owner, db)
    if sub is None:
        return "active"
    if sub["manual_block"]:
        return "blocked"
    end = _as_date(sub["current_period_end"])
    if end is None:
        return "active"
    settings = get_admin_settings(db)
    if today > end:
        grace = sub["grace_days"]
        if grace is None:
            grace = settings.get("default_grace_days", 0)
        try:
            grace = max(0, int(grace))
        except (TypeError, ValueError):
            grace = 0
        if today <= end + timedelta(days=grace):
            return "late"
        return "blocked"
    days_left = (end - today).days
    reminder = max(0, int(settings.get("reminder_days", 0) or 0))
    if days_left <= reminder:
        return "renewal_due"
    return "active"


def has_pending_payment(owner, db=None):
    db = db or get_db()
    expire_stale_payments(db, owner_id=owner)
    owner_id = _owner_id(owner)
    return (
        db.execute(
            "SELECT 1 FROM subscription_payments WHERE owner_id = ? AND status = 'pending' LIMIT 1",
            (owner_id,),
        ).fetchone()
        is not None
    )


def subscription_state(owner, today=None, db=None):
    """Etat unique de l'abonnement d'un proprietaire.

    Codes : active, renewal_due (a renouveler bientot), late (en retard dans
    le delai de grace), blocked (echeance + grace depassees ou blocage manuel),
    payment_pending (un paiement pending existe ; n'affecte pas les dates et ne
    debloque jamais un abonnement bloque).
    """
    db = db or get_db()
    base = subscription_base_state(owner, today, db)
    if base == "blocked":
        return "blocked"
    if has_pending_payment(owner, db):
        return "payment_pending"
    return base


def subscription_blocked(owner, today=None, db=None):
    db = db or get_db()
    return subscription_base_state(owner, today, db) == "blocked"


def has_active_subscription(owner, today=None, db=None):
    """Vrai si le proprietaire a un abonnement paye et non expire.

    Un proprietaire sans ligne d'abonnement, sans echeance (nouveau compte non
    paye), avec une echeance depassee ou un blocage manuel n'est PAS actif :
    il n'accede qu'a /subscribe, /logout, /settings et /share.
    """
    db = db or get_db()
    today = _as_date(today, local_today())
    sub = get_subscription(owner, db)
    if sub is None or sub["manual_block"]:
        return False
    end = _as_date(sub["current_period_end"])
    if end is None:
        return False
    # Le delai de grace configure reste valable (etat "late") : l'acces n'est
    # coupe qu'une fois l'echeance + grace depassee ou en cas de blocage manuel.
    return subscription_base_state(owner, today, db) in (
        "active",
        "renewal_due",
        "late",
    )


def owner_has_owner_data(owner, db=None):
    """Vrai si le compte proprietaire possede deja des donnees metier."""
    db = db or get_db()
    owner_id = _owner_id(owner)
    if not owner_id:
        return False
    if db.execute(
        "SELECT 1 FROM restaurants WHERE owner_id = ? LIMIT 1", (owner_id,)
    ).fetchone():
        return True
    if db.execute(
        "SELECT 1 FROM subscription_payments WHERE owner_id = ? LIMIT 1", (owner_id,)
    ).fetchone():
        return True
    if db.execute(
        "SELECT 1 FROM admin_audit_log WHERE owner_id = ? LIMIT 1", (owner_id,)
    ).fetchone():
        return True
    return False


def plan_max_restaurants(plan):
    """Limite de restaurants d'une formule (None = illimite)."""
    if plan is None:
        return None
    try:
        value = plan["max_restaurants"]
    except (KeyError, TypeError, IndexError):
        value = None
    if value is None:
        code = plan["code"] if hasattr(plan, "keys") else None
        return PLAN_MAX_RESTAURANTS.get(code)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def plan_price_cdf(plan):
    """Equivalent CDF lisible d'une formule (taux fixe 1 USD = 2 200 FC)."""
    try:
        cents = int(plan["price_cents"])
    except (KeyError, TypeError, IndexError):
        cents = 0
    cdf = usd_cents_to_minor(cents, "CDF")
    return f"{cdf:,}".replace(",", " ") + " FC"


def selected_plan_code(owner, db=None):
    """Formule qui sera payee au prochain paiement (pending sinon courante)."""
    db = db or get_db()
    sub = get_subscription(owner, db)
    if sub is None:
        return "standard"
    code = sub["pending_plan_code"] or sub["plan_code"] or "standard"
    if get_plan(code, db) is None:
        code = sub["plan_code"] or "standard"
    return code


def select_plan_for_owner(owner, plan_code, db=None):
    """Enregistre le choix de formule avant paiement.

    - compte sans abonnement actif : la formule courante devient la formule
      choisie (elle sera payee) ;
    - compte actif : le choix est memorise pour le prochain paiement sans
      modifier la periode en cours (Standard -> Business se paie au tarif
      Business pour une nouvelle periode, sans prorata ; Business -> Standard
      s'applique au prochain paiement sans rien supprimer).
    """
    db = db or get_db()
    plan = get_plan(plan_code, db)
    if plan is None or not plan["active"]:
        raise ValueError("Formule invalide.")
    sub = ensure_subscription(_owner_id(owner), db, plan_code=plan["code"])
    now = now_iso()
    if has_active_subscription(owner, db=db):
        if plan["code"] == sub["plan_code"]:
            db.execute(
                "UPDATE subscriptions SET pending_plan_code = NULL, updated_at = ? WHERE owner_id = ?",
                (now, _owner_id(owner)),
            )
        else:
            db.execute(
                "UPDATE subscriptions SET pending_plan_code = ?, updated_at = ? WHERE owner_id = ?",
                (plan["code"], now, _owner_id(owner)),
            )
    else:
        db.execute(
            """UPDATE subscriptions
               SET plan_code = ?, pending_plan_code = NULL, updated_at = ?
               WHERE owner_id = ?""",
            (plan["code"], now, _owner_id(owner)),
        )
    return plan


def expected_amount_minor(plan, currency=None):
    """Montant exact d'une periode de formule dans la devise Airtel."""
    currency = (currency or get_airtel_currency()).upper()
    cents = int(plan["price_cents"] if hasattr(plan, "keys") else plan or 0)
    return usd_cents_to_minor(cents, currency)


def _minor_to_amount_value(minor, currency):
    currency = (currency or "USD").upper()
    if currency == "USD":
        return f"{int(minor or 0) / 100:.2f}"
    return str(int(minor or 0))


def expire_stale_payments(db=None, owner_id=None):
    """Expire les demandes de paiement non payees dont le delai est depasse."""
    db = db or get_db()
    now = now_iso()
    sql = """UPDATE subscription_payments
             SET status = 'expired',
                 provider_status = COALESCE(provider_status, 'EXPIRED'),
                 reviewed_at = COALESCE(reviewed_at, ?)
             WHERE status = 'pending' AND expires_at IS NOT NULL
               AND expires_at <> '' AND expires_at <= ?"""
    params = [now, now]
    if owner_id is not None:
        sql += " AND owner_id = ?"
        params.append(_owner_id(owner_id))
    cur = db.execute(sql, params)
    if cur.rowcount:
        db.commit()
    return cur.rowcount


def payment_rate_limit_reached(owner, db=None):
    """Vrai si le proprietaire a depasse sa limite de tentatives par heure."""
    db = db or get_db()
    owner_id = _owner_id(owner)
    settings = get_admin_settings(db)
    try:
        limit = max(1, int(settings.get("payment_max_attempts_per_hour", 5) or 5))
    except (TypeError, ValueError):
        limit = 5
    cutoff = (
        datetime.now(timezone.utc) - timedelta(hours=1)
    ).strftime("%Y-%m-%d %H:%M:%S UTC")
    row = db.execute(
        """SELECT COUNT(*) AS n FROM subscription_payments
           WHERE owner_id = ? AND created_at >= ?""",
        (owner_id, cutoff),
    ).fetchone()
    return int(row["n"] if row else 0) >= limit


def active_pending_payment(owner, db=None):
    """Derniere demande de paiement active (pending non expiree) du proprietaire."""
    db = db or get_db()
    expire_stale_payments(db, owner_id=owner)
    owner_id = _owner_id(owner)
    return db.execute(
        """SELECT * FROM subscription_payments
           WHERE owner_id = ? AND status = 'pending'
           ORDER BY id DESC LIMIT 1""",
        (owner_id,),
    ).fetchone()


def days_until_block(subscription, today=None, db=None):
    """Date de blocage prevue (echeance + grace + 1 jour) ou None."""
    db = db or get_db()
    if subscription is None:
        return None
    end = _as_date(subscription["current_period_end"])
    if end is None:
        return None
    settings = get_admin_settings(db)
    grace = subscription["grace_days"]
    if grace is None:
        grace = settings.get("default_grace_days", 0)
    try:
        grace = max(0, int(grace))
    except (TypeError, ValueError):
        grace = 0
    return end + timedelta(days=grace + 1)


def _amount_to_minor_and_usd(amount, currency):
    """Montant saisi (USD/CDF) -> (unite mineure, cents USD de reference)."""
    currency = (currency or "USD").upper()
    if currency not in CURRENCIES:
        raise ValueError("Devise invalide (USD ou CDF).")
    minor = to_minor(amount, currency)
    if minor < 0:
        raise ValueError("Montant invalide.")
    return minor, minor_to_usd_cents(minor, currency)


def payment_usd_cents(payment):
    """Montant encaisse d'un paiement converti en cents USD (taux fixe)."""
    currency = payment["currency"] if payment["currency"] in CURRENCIES else "USD"
    return minor_to_usd_cents(payment["amount_minor"], currency)


def payment_is_underpaid(payment):
    return int(payment["reference_amount_cents"] or 0) > int(payment_usd_cents(payment))


def _compute_extended_period(subscription, paid_date, periods, settings):
    period_months = max(1, int(settings.get("period_months", 1) or 1))
    periods = max(1, min(36, int(periods or 1)))
    old_end = _as_date(subscription["current_period_end"]) if subscription else None
    if old_end is not None and old_end >= paid_date:
        start = old_end
        end = add_months(old_end, period_months * periods)
    else:
        start = paid_date
        end = add_months(paid_date, period_months * periods)
    return start, end


def _apply_confirmed_payment(db, payment_id, admin_id=None):
    """Applique un paiement confirme : prolonge l'echeance et reactive le resto.

    Regle de changement de formule : Standard -> Business se paie au tarif
    Business pour une nouvelle periode a partir de la date de paiement, sans
    prorata. Business -> Standard et renouvellements conservent la periode deja
    payee (prolongation depuis l'echeance existante si elle est future).
    """
    payment = db.execute(
        "SELECT * FROM subscription_payments WHERE id = ?", (payment_id,)
    ).fetchone()
    if payment is None:
        return None
    owner_id = payment["owner_id"]
    sub = ensure_subscription(owner_id, db)
    settings = get_admin_settings(db)
    paid_date = _as_date(payment["paid_at"], local_today())
    old_plan = (sub["plan_code"] or "standard").lower()
    paid_plan = (payment["plan_code"] or old_plan).lower()
    if get_plan(paid_plan, db) is None:
        paid_plan = old_plan
    old_end = _as_date(sub["current_period_end"])
    period_months = max(1, int(settings.get("period_months", 1) or 1))
    try:
        periods = max(1, min(36, int(payment["periods"] or 1)))
    except (TypeError, ValueError):
        periods = 1
    if (
        old_plan == "standard"
        and paid_plan == "business"
        and old_end is not None
        and old_end >= paid_date
    ):
        # Passage Standard -> Business : nouvelle periode a partir du paiement,
        # au tarif Business, sans prorata de la periode Standard restante.
        start = paid_date
        end = add_months(paid_date, period_months * periods)
    else:
        start, end = _compute_extended_period(sub, paid_date, periods, settings)
    now = now_iso()
    db.execute(
        """UPDATE subscription_payments
           SET status = 'confirmed', period_start = ?, period_end = ?,
               reviewed_at = ?, reviewed_by = ?,
               confirmed_at = COALESCE(confirmed_at, ?)
           WHERE id = ?""",
        (start.isoformat(), end.isoformat(), now, admin_id, now, payment_id),
    )
    db.execute(
        """UPDATE subscriptions
           SET current_period_end = ?, plan_code = ?, pending_plan_code = NULL,
               updated_at = ?
           WHERE owner_id = ?""",
        (end.isoformat(), paid_plan, now, owner_id),
    )
    db.execute(
        """UPDATE restaurants
           SET subscription_status = 'active',
               subscription_until = NULL,
               subscription_current_period_end = ?
           WHERE owner_id = ?""",
        (end.isoformat(), owner_id),
    )
    return end


def record_payment(
    owner=None,
    amount=0,
    currency="USD",
    mode="mobile_money",
    reference=None,
    paid_at=None,
    periods=1,
    status="confirmed",
    recorded_by="admin",
    recorded_by_id=None,
    note=None,
    plan=None,
    accept_underpaid=False,
    db=None,
    owner_id=None,
    provider=None,
    provider_reference=None,
    provider_status=None,
    msisdn=None,
    airtel_mode=None,
    requested_at=None,
    expires_at=None,
    raw_callback=None,
):
    """Point d'entree unique pour enregistrer un paiement d'abonnement.

    - owner / owner_id : proprietaire (ligne users ou identifiant).
    - amount + currency : montant saisi dans la devise (USD ou CDF), converti
      au taux fixe 1 USD = 2 200 CDF pour le montant de reference en cents USD.
    - mode : mode de paiement (mobile_money/cash/bank/other pour les saisies
      admin historiques, ou manual/api pour Airtel Money).
    - status : pending (declaration / demande), confirmed (prolonge la periode),
      rejected, expired (sans effet). Un paiement confirme sous le prix de la
      formule exige accept_underpaid=True.
    - provider / provider_reference (unique) / provider_status / msisdn /
      requested_at / expires_at / raw_callback : suivi Airtel Money.
    Retourne l'identifiant du paiement cree.
    """
    db = db or get_db()
    if owner is None:
        owner = owner_id
    owner_row = _owner_row(owner, db)
    if owner_row is None:
        raise ValueError("Proprietaire introuvable.")
    owner_pk = _owner_id(owner_row)
    ensure_subscription(owner_pk, db)
    sub = get_subscription(owner_pk, db)
    plan_code = (plan or sub["plan_code"] or "standard").strip().lower()
    plan_row = get_plan(plan_code, db)
    if plan_row is None:
        plan_code = "standard"
        plan_row = get_plan("standard", db)
    try:
        periods = max(1, min(36, int(periods or 1)))
    except (TypeError, ValueError):
        periods = 1
    currency = (currency or "USD").upper()
    amount_minor, usd_cents = _amount_to_minor_and_usd(amount, currency)
    mode = (mode or "other").strip().lower()
    airtel_mode = (airtel_mode or "").strip().lower() or None
    # Compatibilite : si un ancien appelant passe manual/api dans `mode`, on
    # conserve la methode historique `mobile_money` et le canal dans airtel_mode.
    if mode in AIRTEL_MODE_LABELS:
        airtel_mode = airtel_mode or mode
        mode = "mobile_money"
    if mode not in PAYMENT_MODES:
        mode = "other"
    if airtel_mode not in AIRTEL_MODE_LABELS:
        if provider == "airtel_money" and not airtel_mode:
            airtel_mode = None
        else:
            airtel_mode = None
    status = (status or "pending").strip().lower()
    if status not in PAYMENT_STATUS_LABELS:
        status = "pending"
    reference = str(reference).strip()[:120] if reference is not None else ""
    provider_reference = (
        str(provider_reference).strip()[:120] if provider_reference is not None else ""
    )
    if provider_reference:
        duplicate = db.execute(
            "SELECT 1 FROM subscription_payments WHERE provider_reference = ? LIMIT 1",
            (provider_reference,),
        ).fetchone()
        if duplicate is not None:
            raise ValueError(
                "Cet identifiant de transaction Airtel Money a déjà été utilisé."
            )
    provider = (provider or "").strip() or (
        "airtel_money" if airtel_mode or provider_reference else None
    )
    reference_amount_cents = int(plan_row["price_cents"]) * periods
    if (
        status == "confirmed"
        and reference_amount_cents > 0
        and usd_cents < reference_amount_cents
        and not accept_underpaid
    ):
        raise ValueError(
            "Montant insuffisant pour la formule : cochez « accepter quand même »."
        )
    paid_date = _as_date(paid_at, local_today())
    now = now_iso()
    requested_at_value = requested_at or (
        now if airtel_mode or status == "pending" else None
    )
    confirmed_at_value = now if status == "confirmed" else None
    msisdn_value = str(msisdn).strip()[:40] if msisdn else None
    raw_value = raw_callback
    if isinstance(raw_value, (dict, list)):
        raw_value = json.dumps(raw_value, ensure_ascii=False)
    if raw_value is not None:
        raw_value = str(raw_value)[:20000]
    try:
        cur = db.execute(
            """INSERT INTO subscription_payments
                   (owner_id, plan_code, reference_amount_cents, currency, amount_minor,
                    mode, reference, paid_at, periods, status, recorded_by,
                    recorded_by_id, note, created_at, provider, provider_reference,
                    provider_status, msisdn, airtel_mode, requested_at, confirmed_at,
                    expires_at, raw_callback)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                owner_pk,
                plan_code,
                reference_amount_cents,
                currency,
                amount_minor,
                mode,
                reference or None,
                paid_date.isoformat(),
                periods,
                status,
                recorded_by,
                recorded_by_id,
                (note or "").strip() or None,
                now,
                provider,
                provider_reference or None,
                (provider_status or "").strip() or None,
                msisdn_value,
                airtel_mode,
                requested_at_value,
                confirmed_at_value,
                expires_at,
                raw_value,
            ),
        )
    except sqlite3.IntegrityError as exc:
        message = str(exc).lower()
        if "provider_reference" in message:
            raise ValueError(
                "Cet identifiant de transaction Airtel Money a déjà été utilisé."
            )
        if "owner_id" in message:
            raise ValueError(
                "Un paiement est déjà en attente pour cet abonnement."
            )
        raise ValueError("Ce paiement n'a pas pu être enregistré (doublon).")
    payment_id = cur.lastrowid
    if status == "confirmed":
        _apply_confirmed_payment(db, payment_id, admin_id=recorded_by_id)
    return payment_id


def confirm_payment(payment_id, admin_id=None, accept_underpaid=False, db=None):
    """Confirme un paiement pending et prolonge l'abonnement (idempotent)."""
    db = db or get_db()
    payment = db.execute(
        "SELECT * FROM subscription_payments WHERE id = ?", (payment_id,)
    ).fetchone()
    if payment is None:
        return None
    if payment["status"] == "confirmed":
        return _as_date(payment["period_end"])
    if payment["status"] == "expired":
        raise ValueError("Ce paiement a expiré et ne peut plus être confirmé.")
    if payment_is_underpaid(payment) and not accept_underpaid:
        raise ValueError(
            "Montant insuffisant pour la formule : cochez « accepter quand même »."
        )
    return _apply_confirmed_payment(db, payment_id, admin_id=admin_id)


def reject_payment(payment_id, admin_id=None, db=None):
    """Refuse un paiement pending (aucun effet sur l'echeance)."""
    db = db or get_db()
    payment = db.execute(
        "SELECT * FROM subscription_payments WHERE id = ?", (payment_id,)
    ).fetchone()
    if payment is None:
        return False
    if payment["status"] == "pending":
        db.execute(
            """UPDATE subscription_payments
               SET status = 'rejected', reviewed_at = ?, reviewed_by = ?
               WHERE id = ?""",
            (now_iso(), admin_id, payment_id),
        )
    return True


def allow_manual_fallback_payment(payment_id, owner_id, db=None):
    """Bascule un paiement API en attente vers une declaration manuelle."""
    db = db or get_db()
    payment = db.execute(
        "SELECT * FROM subscription_payments WHERE id = ? AND owner_id = ?",
        (payment_id, owner_id),
    ).fetchone()
    if payment is None:
        return None
    if payment["status"] == "pending":
        note = (payment["note"] or "").strip()
        extra = "Basculé en paiement manuel."
        note = f"{note} {extra}".strip() if note else extra
        db.execute(
            """UPDATE subscription_payments
               SET status = 'expired', provider_status = 'MANUAL_FALLBACK',
                   expires_at = ?, reviewed_at = ?, note = ?
               WHERE id = ? AND status = 'pending'""",
            (now_iso(), now_iso(), note, payment_id),
        )
    return payment


def _result_value(result, name, default=None):
    if isinstance(result, dict):
        return result.get(name, default)
    return getattr(result, name, default)


def resolve_airtel_mode():
    """Mode effectif du paiement Airtel : manuel ou API configuree.

    Retourne (mode, message). En mode api, si les cles sont absentes ou si le
    fournisseur n'est pas configure, on retombe automatiquement sur manual avec
    un message clair (jamais d'erreur 500).
    """
    if get_airtel_mode() == "manual":
        return "manual", None
    provider = get_payment_provider("api")
    if provider is None:
        return "manual", (
            "Le paiement automatique Airtel Money est momentanément indisponible. "
            "Vous pouvez payer manuellement."
        )
    configured = getattr(provider, "is_configured", None)
    try:
        ready = bool(configured()) if callable(configured) else True
    except Exception:
        ready = False
    if not ready:
        return "manual", (
            "Le paiement automatique Airtel Money n'est pas configuré. "
            "Vous pouvez payer manuellement."
        )
    return "api", None


def _callback_reference_candidates(payload):
    refs = []
    seen = set()

    def add(value):
        if value is None:
            return
        text = str(value).strip()
        if text and text not in seen:
            seen.add(text)
            refs.append(text)

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                lowered = str(key).lower()
                if lowered in (
                    "reference",
                    "id",
                    "transactionid",
                    "transaction_id",
                    "billreference",
                    "txnid",
                ):
                    if isinstance(value, (str, int)):
                        add(value)
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return refs


def find_payment_by_reference(reference, db=None):
    db = db or get_db()
    if not reference:
        return None
    return db.execute(
        """SELECT * FROM subscription_payments
           WHERE provider_reference = ? OR reference = ?
           ORDER BY id DESC LIMIT 1""",
        (str(reference), str(reference)),
    ).fetchone()


def verify_provider_result_matches(payment, result):
    """Verifie que le statut fournisseur correspond au paiement attendu.

    Controle le proprietaire, la reference, la devise et le montant exact.
    Retourne (ok, message).
    """
    owner_value = _result_value(result, "owner_id")
    if owner_value is not None:
        try:
            if int(owner_value) != int(payment["owner_id"]):
                return False, "Propriétaire du paiement incohérent."
        except (TypeError, ValueError):
            return False, "Propriétaire du paiement invalide."
    returned_ref = _result_value(result, "reference")
    if returned_ref:
        accepted = {
            str(v)
            for v in (payment["provider_reference"], payment["reference"])
            if v
        }
        if str(returned_ref) not in accepted:
            return False, "Référence de transaction incohérente."
    returned_currency = _result_value(result, "currency")
    if returned_currency:
        if str(returned_currency).strip().upper() != str(payment["currency"]).upper():
            return False, "Devise du paiement différente de celle attendue."
    amount_minor = _result_value(result, "amount_minor")
    if amount_minor is None:
        return False, "Montant du paiement non vérifiable."
    try:
        if int(amount_minor) != int(payment["amount_minor"]):
            return False, "Montant du paiement différent de celui attendu."
    except (TypeError, ValueError):
        return False, "Montant du paiement invalide."
    return True, None


def _update_payment_tracking(db, payment_id, **values):
    allowed = (
        "provider_status",
        "raw_callback",
        "note",
        "msisdn",
        "provider_reference",
        "requested_at",
        "expires_at",
    )
    updates = {k: v for k, v in values.items() if k in allowed}
    if not updates:
        return
    assignments = ", ".join(f"{key} = ?" for key in updates)
    db.execute(
        f"UPDATE subscription_payments SET {assignments} WHERE id = ?",
        [*updates.values(), payment_id],
    )


def apply_provider_result_to_payment(payment, result, db=None, raw_callback=None):
    """Applique un resultat fournisseur verifie a un paiement.

    - confirmed (TS) + montant/devise/reference/proprietaire conformes -> confirmation ;
    - confirmed mais montant/devise differents -> reste pending (visible admin) ;
    - failed (TF) -> rejected ;
    - pending / indisponible -> reste pending sans confirmer.
    Idempotent : un paiement deja confirme n'est jamais prolonge une deuxieme fois.
    Retourne le statut resultant.
    """
    db = db or get_db()
    current = db.execute(
        "SELECT * FROM subscription_payments WHERE id = ?", (payment["id"],)
    ).fetchone()
    if current is None:
        return None
    if current["status"] == "confirmed":
        return "confirmed"
    status = str(_result_value(result, "status", "pending") or "pending").lower()
    provider_status = _result_value(result, "provider_status")
    raw_value = raw_callback
    if raw_value is None:
        raw_value = _result_value(result, "raw")
    if isinstance(raw_value, (dict, list)):
        raw_json = json.dumps(raw_value, ensure_ascii=False)[:20000]
    elif raw_value is not None:
        raw_json = str(raw_value)[:20000]
    else:
        raw_json = current["raw_callback"]
    if status == "confirmed":
        ok, reason = verify_provider_result_matches(current, result)
        if not ok:
            note = (current["note"] or "").strip()
            reason_text = f"Vérification Airtel : {reason}"
            if reason_text not in note:
                note = f"{note} {reason_text}".strip() if note else reason_text
            _update_payment_tracking(
                db,
                current["id"],
                provider_status=provider_status or current["provider_status"],
                raw_callback=raw_json,
                note=note,
            )
            return "pending"
        _update_payment_tracking(
            db,
            current["id"],
            provider_status=provider_status or "TS",
            raw_callback=raw_json,
        )
        if current["status"] == "expired":
            # Un paiement reellement encaisse et verifie peut etre regularise.
            db.execute(
                "UPDATE subscription_payments SET status = 'pending' WHERE id = ? AND status = 'expired'",
                (current["id"],),
            )
        confirm_payment(current["id"], admin_id=None, db=db)
        return "confirmed"
    if status == "failed":
        if current["status"] in ("pending", "expired"):
            error = _result_value(result, "error") or "Paiement refusé par Airtel Money."
            _update_payment_tracking(
                db,
                current["id"],
                provider_status=provider_status or "TF",
                raw_callback=raw_json,
            )
            db.execute(
                """UPDATE subscription_payments
                   SET status = 'rejected', reviewed_at = ?, note = COALESCE(note, ?)
                   WHERE id = ? AND status IN ('pending', 'expired')""",
                (now_iso(), str(error)[:500], current["id"]),
            )
            return "rejected"
        return current["status"]
    if current["status"] == "pending":
        _update_payment_tracking(
            db,
            current["id"],
            provider_status=provider_status or current["provider_status"],
            raw_callback=raw_json,
        )
    return current["status"]


def initiate_api_payment(owner, plan, msisdn, db=None, callback_url=None):
    """Lance une demande de paiement Airtel Money (USSD push).

    Retourne un dict : {payment_id, status, error, fallback_manual}.
    """
    db = db or get_db()
    owner_id = _owner_id(owner)
    settings = get_admin_settings(db)
    if payment_rate_limit_reached(owner_id, db):
        return {
            "payment_id": None,
            "status": "rate_limited",
            "error": "Trop de tentatives de paiement. Réessayez dans une heure.",
            "fallback_manual": False,
        }
    expire_stale_payments(db, owner_id=owner_id)
    if active_pending_payment(owner_id, db) is not None:
        return {
            "payment_id": None,
            "status": "pending_exists",
            "error": "Un paiement est déjà en attente pour cet abonnement.",
            "fallback_manual": False,
        }
    currency = get_airtel_currency()
    amount_minor = expected_amount_minor(plan, currency)
    reference = f"LUSHI-{owner_id}-{uuid.uuid4().hex[:12].upper()}"
    try:
        minutes = max(1, int(settings.get("payment_expiry_minutes", 30) or 30))
    except (TypeError, ValueError):
        minutes = 30
    expires_at = _now_iso_after(minutes)
    now = now_iso()
    try:
        payment_id = record_payment(
            owner=owner_id,
            amount=_minor_to_amount_value(amount_minor, currency),
            currency=currency,
            mode="mobile_money",
            reference=reference,
            paid_at=local_today().isoformat(),
            periods=1,
            status="pending",
            recorded_by="owner",
            recorded_by_id=owner_id,
            plan=plan["code"],
            db=db,
            provider="airtel_money",
            provider_reference=reference,
            provider_status="INITIATED",
            msisdn=msisdn,
            airtel_mode="api",
            requested_at=now,
            expires_at=expires_at,
        )
    except ValueError as exc:
        return {
            "payment_id": None,
            "status": "error",
            "error": str(exc),
            "fallback_manual": False,
        }
    provider = get_payment_provider("api")
    if provider is None:
        db.execute(
            "UPDATE subscription_payments SET status = 'expired', provider_status = 'UNAVAILABLE' WHERE id = ?",
            (payment_id,),
        )
        return {
            "payment_id": payment_id,
            "status": "unavailable",
            "error": "Le paiement automatique Airtel Money est indisponible. Vous pouvez payer manuellement.",
            "fallback_manual": True,
        }
    try:
        result = provider.initiate(
            reference=reference,
            msisdn=msisdn,
            amount_minor=amount_minor,
            currency=currency,
            callback_url=callback_url
            or public_url("airtel_webhook"),
            owner_id=owner_id,
            plan_code=plan["code"],
        )
    except Exception:
        result = ProviderResult(
            ok=False,
            status="unavailable",
            definitely_not_sent=True,
            error="Service Airtel Money indisponible.",
        )
    status = str(_result_value(result, "status", "unavailable") or "unavailable").lower()
    ok = bool(_result_value(result, "ok", False))
    if not ok or status == "unavailable":
        unavailable = status == "unavailable" or bool(
            _result_value(result, "definitely_not_sent", False)
        )
        provider_status = _result_value(result, "provider_status") or (
            "UNAVAILABLE" if unavailable else "FAILED"
        )
        error = _result_value(result, "error") or "Demande de paiement Airtel Money refusée."
        _update_payment_tracking(
            db,
            payment_id,
            provider_status=provider_status,
            raw_callback=(
                json.dumps(_result_value(result, "raw"), ensure_ascii=False)
                if _result_value(result, "raw") is not None
                else None
            ),
            note=error,
        )
        db.execute(
            "UPDATE subscription_payments SET status = ?, reviewed_at = ? WHERE id = ? AND status = 'pending'",
            ("expired" if unavailable else "rejected", now_iso(), payment_id),
        )
        return {
            "payment_id": payment_id,
            "status": "unavailable" if unavailable else "failed",
            "error": (
                "Le paiement automatique Airtel Money est momentanément indisponible. "
                "Vous pouvez payer manuellement."
                if unavailable
                else error
            ),
            "fallback_manual": unavailable,
        }
    returned_reference = _result_value(result, "reference")
    provider_status = str(_result_value(result, "provider_status") or "TIP")
    _update_payment_tracking(
        db,
        payment_id,
        provider_status=provider_status,
        raw_callback=(
            json.dumps(_result_value(result, "raw"), ensure_ascii=False)
            if _result_value(result, "raw") is not None
            else None
        ),
    )
    if returned_reference and str(returned_reference) != reference:
        clash = db.execute(
            "SELECT 1 FROM subscription_payments WHERE provider_reference = ? AND id <> ?",
            (str(returned_reference), payment_id),
        ).fetchone()
        if clash is None:
            db.execute(
                "UPDATE subscription_payments SET provider_reference = ? WHERE id = ?",
                (str(returned_reference), payment_id),
            )
    if status == "confirmed":
        payment = db.execute(
            "SELECT * FROM subscription_payments WHERE id = ?", (payment_id,)
        ).fetchone()
        apply_provider_result_to_payment(payment, result, db=db)
    return {
        "payment_id": payment_id,
        "status": status,
        "error": None,
        "fallback_manual": False,
    }


def check_payment_status_with_provider(payment, db=None):
    """Interroge le fournisseur pour un paiement API pending. Retourne le statut."""
    db = db or get_db()
    if payment is None:
        return None
    current = db.execute(
        "SELECT * FROM subscription_payments WHERE id = ?", (payment["id"],)
    ).fetchone()
    if current is None or current["status"] != "pending":
        return current["status"] if current is not None else None
    if current["airtel_mode"] != "api":
        return current["status"]
    provider = get_payment_provider("api")
    if provider is None:
        return current["status"]
    configured = getattr(provider, "is_configured", None)
    try:
        if callable(configured) and not configured():
            return current["status"]
    except Exception:
        return current["status"]
    reference = current["provider_reference"] or current["reference"]
    try:
        result = provider.check_status(reference)
    except Exception:
        return current["status"]
    if result is None:
        return current["status"]
    status = str(_result_value(result, "status", "pending") or "pending").lower()
    if status in ("unavailable", "error"):
        provider_status = _result_value(result, "provider_status")
        if provider_status:
            _update_payment_tracking(
                db, current["id"], provider_status=json_safe(provider_status)
            )
        return "pending"
    return apply_provider_result_to_payment(current, result, db=db)


def json_safe(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)[:20000]
    return str(value)[:20000]


def process_airtel_webhook(headers, raw_body, payload, db=None):
    """Traite un callback Airtel : signature + re-interrogation + idempotence.

    Retourne (http_status, dict_body).
    """
    db = db or get_db()
    provider = get_payment_provider("api")
    if provider is None:
        return 503, {"ok": False, "error": "Fournisseur indisponible."}
    verify = getattr(provider, "verify_callback", None)
    try:
        signature_ok = bool(
            verify(headers=headers, raw_body=raw_body, payload=payload)
        ) if callable(verify) else False
    except Exception:
        signature_ok = False
    if not signature_ok:
        return 403, {"ok": False, "error": "Signature invalide."}
    candidates = _callback_reference_candidates(payload)
    payment = None
    for ref in candidates:
        payment = find_payment_by_reference(ref, db)
        if payment is not None:
            break
    if payment is None:
        return 404, {"ok": False, "error": "Paiement introuvable."}
    if payment["status"] == "confirmed":
        # Rejeu idempotent : aucune deuxieme prolongation.
        return 200, {"ok": True, "status": "confirmed", "idempotent": True}
    if payment["status"] not in ("pending", "expired"):
        return 200, {"ok": True, "status": payment["status"]}
    if payment["airtel_mode"] != "api":
        return 400, {"ok": False, "error": "Paiement non API."}
    reference = payment["provider_reference"] or payment["reference"]
    try:
        result = provider.check_status(reference)
    except Exception:
        return 503, {"ok": False, "error": "Verification du statut impossible."}
    if result is None:
        return 503, {"ok": False, "error": "Statut indisponible."}
    status = str(_result_value(result, "status", "pending") or "pending").lower()
    if status in ("unavailable", "error"):
        return 503, {"ok": False, "error": "Statut Airtel indisponible."}
    # Le callback n'est jamais cru sur parole : seul le resultat de la
    # re-interrogation serveur fait foi. La charge utile est conservee pour audit.
    raw_payload = raw_body.decode("utf-8", errors="replace") if isinstance(raw_body, bytes) else str(raw_body)
    raw_payload = raw_payload[:20000]
    new_status = apply_provider_result_to_payment(
        payment, result, db=db, raw_callback=raw_payload
    )
    db.commit()
    return 200, {"ok": True, "status": new_status}


def log_admin_action_system(db, action, owner_id=None, details=None):
    """Journalise une action systeme (migration, tache planifiee)."""
    sub = get_subscription(owner_id, db) if owner_id else None
    db.execute(
        """INSERT INTO admin_audit_log
               (admin_id, admin_email, action, subscription_id, owner_id,
                details, created_at)
           VALUES (NULL, 'systeme', ?, ?, ?, ?, ?)""",
        (
            action,
            sub["id"] if sub is not None else None,
            owner_id,
            json.dumps(details, ensure_ascii=False) if details is not None else None,
            now_iso(),
        ),
    )


def log_admin_action(db, action, owner=None, details=None):
    """Journalise une action admin (qui, quoi, quand, sur quel abonnement)."""
    admin = current_user()
    owner_id = _owner_id(owner)
    sub = get_subscription(owner_id, db) if owner_id else None
    db.execute(
        """INSERT INTO admin_audit_log
               (admin_id, admin_email, action, subscription_id, owner_id,
                details, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            admin["id"] if admin is not None else None,
            admin["email"] if admin is not None else None,
            action,
            sub["id"] if sub is not None else None,
            owner_id,
            json.dumps(details, ensure_ascii=False) if details is not None else None,
            now_iso(),
        ),
    )


def prune_visitor_hashes(db=None, today=None):
    """Purge les hachages d'unicite au-dela de 2 jours (anti-tracage)."""
    db = db or get_db()
    today = _as_date(today, local_today())
    cutoff = (today - timedelta(days=2)).isoformat()
    db.execute("DELETE FROM site_stats_visitors WHERE day < ?", (cutoff,))


def fmt_usd_cents(cents):
    """Montant en cents USD : '15.00 USD'."""
    return f"{(int(cents or 0) / 100):,.2f}".replace(",", " ") + " USD"


def fmt_usd_cdf(cents):
    """Montant USD avec equivalent CDF au taux fixe."""
    cents = int(cents or 0)
    cdf = fmt_amount(cents * CDF_PER_USD_CENT, "CDF")
    return f"{fmt_usd_cents(cents)} ({cdf})"


def plan_price_usd(plan):
    """Prix mensuel d'une formule en USD (entier ou decimal lisible)."""
    cents = int(plan["price_cents"] if hasattr(plan, "keys") else plan)
    value = cents / 100
    return f"{value:.0f}" if value == int(value) else f"{value:.2f}"


def activate_subscription(
    db,
    restaurant_id,
    months=1,
    amount_usd=None,
    admin_id=None,
    note=None,
    period_end=None,
):
    """Compatibilite script : active via record_payment (point d'entree unique).

    Le paiement est enregistre pour le proprietaire du restaurant et prolonge
    l'abonnement. Retourne l'echeance ('YYYY-MM-DD 23:59:59') ou None.
    """
    resto = db.execute(
        "SELECT * FROM restaurants WHERE id = ?", (restaurant_id,)
    ).fetchone()
    if resto is None:
        return None
    owner_id = resto["owner_id"]
    if owner_id is None:
        return None
    months = max(1, min(36, int(months or 1)))
    sub = ensure_subscription(owner_id, db)
    if amount_usd is None:
        plan_row = get_plan(sub["plan_code"] if sub else "standard", db)
        amount_usd = (plan_row["price_cents"] / 100 if plan_row else SUBSCRIPTION_PRICE_USD) * months
    payment_id = record_payment(
        owner=owner_id,
        amount=amount_usd,
        currency="USD",
        mode="other",
        paid_at=local_today().isoformat(),
        periods=months,
        status="confirmed",
        recorded_by="admin",
        recorded_by_id=admin_id,
        note=note,
        accept_underpaid=True,
        db=db,
    )
    end = local_today()
    if payment_id:
        payment = db.execute(
            "SELECT period_end FROM subscription_payments WHERE id = ?", (payment_id,)
        ).fetchone()
        end = _as_date(payment["period_end"], local_today()) if payment else end
    if period_end is not None:
        end = _as_date(period_end, end)
        db.execute(
            "UPDATE subscriptions SET current_period_end = ?, updated_at = ? WHERE owner_id = ?",
            (end.isoformat(), now_iso(), owner_id),
        )
        db.execute(
            "UPDATE restaurants SET subscription_current_period_end = ? WHERE owner_id = ?",
            (end.isoformat(), owner_id),
        )
    return f"{end.isoformat()} 23:59:59"


def deactivate_subscription(db, restaurant_id):
    """Desactive manuellement un restaurant (sans supprimer l'historique)."""
    resto = db.execute(
        "SELECT owner_id FROM restaurants WHERE id = ?", (restaurant_id,)
    ).fetchone()
    db.execute(
        """UPDATE restaurants
           SET subscription_status = 'inactive',
               subscription_current_period_end = NULL
           WHERE id = ?""",
        (restaurant_id,),
    )
    if resto is not None and resto["owner_id"]:
        ensure_subscription(resto["owner_id"], db)
        db.execute(
            "UPDATE subscriptions SET manual_block = 1, updated_at = ? WHERE owner_id = ?",
            (now_iso(), resto["owner_id"]),
        )


def restaurant_coords(restaurant):
    """(latitude, longitude) enregistrees pour un restaurant, ou None."""
    if restaurant is None:
        return None
    keys = restaurant.keys()
    lat = restaurant["latitude"] if "latitude" in keys else None
    lng = restaurant["longitude"] if "longitude" in keys else None
    if lat is None or lng is None:
        return None
    return float(lat), float(lng)


def restaurant_map_query(restaurant):
    """Requete de carte : coordonnees GPS si connues, sinon nom + adresse."""
    coords = restaurant_coords(restaurant)
    if coords:
        return f"{coords[0]:.6f},{coords[1]:.6f}"
    return f"{restaurant['name']}, {restaurant['address']}"


def parse_coordinates(form):
    """(latitude, longitude, erreur) lues dans un formulaire.

    Les deux champs vides donnent (None, None, None). Un seul champ rempli, un
    texte non numerique ou une valeur hors bornes donnent une erreur en francais.
    """
    lat_text = str(form.get("latitude") or "").strip()
    lng_text = str(form.get("longitude") or "").strip()
    if not lat_text and not lng_text:
        return None, None, None
    if not lat_text or not lng_text:
        return None, None, (
            "Position incomplète : indiquez la latitude ET la longitude "
            "(ou utilisez « Ma position actuelle »)."
        )
    try:
        lat = float(lat_text.replace(",", "."))
        lng = float(lng_text.replace(",", "."))
    except ValueError:
        return None, None, (
            "Position invalide : utilisez « Ma position actuelle » "
            "ou saisissez des nombres pour la latitude et la longitude."
        )
    if not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
        return None, None, (
            "Position invalide : latitude entre -90 et 90, longitude entre -180 et 180."
        )
    return lat, lng, None


# --- Adresse Google Maps -> coordonnees -------------------------------------
# Le proprietaire peut coller l'adresse Google Maps de son restaurant si elle
# existe deja ; sinon il cree sa position (bouton « Ma position actuelle »).
GOOGLE_MAPS_HOSTS = {
    "google.com", "www.google.com", "maps.google.com", "goo.gl", "maps.app.goo.gl",
}
_COORD_PAIR = r"(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)"


def _google_maps_host(host):
    host = (host or "").lower().split(":")[0]
    return host in GOOGLE_MAPS_HOSTS or host.endswith(".google.com")


def _valid_lat_lng(lat, lng):
    return -90 <= lat <= 90 and -180 <= lng <= 180


def _resolve_maps_short_link(url):
    """Suit un lien court Google Maps (maps.app.goo.gl) -> (url finale, erreur).

    Seuls les liens Google Maps sont acceptes, avant et apres redirection
    (pas de requete vers un hote arbitraire).
    """
    from urllib.request import Request, urlopen

    try:
        request = Request(url, headers={"User-Agent": "LushiFoods/1.0"})
        with urlopen(request, timeout=5) as response:
            final = response.geturl()
    except Exception:
        return None, (
            "Lien court impossible à résoudre. Ouvrez-le dans Google Maps, puis "
            "collez l'URL complète ou les coordonnées « lat, lng »."
        )
    if not _google_maps_host(urlparse(final).netloc):
        return None, "Ce lien ne mène pas à Google Maps."
    return final, None


def parse_maps_location(text):
    """(latitude, longitude, erreur) depuis un lien Google Maps ou des coordonnees.

    Accepte : « lat, lng », une URL Google Maps complete (@lat,lng, ?q=, ll=,
    !3d!4d) et les liens courts maps.app.goo.gl / goo.gl/maps (resolus).
    """
    text = str(text or "").strip()
    if not text:
        return None, None, None
    match = re.fullmatch(_COORD_PAIR, text)
    if match:
        lat, lng = float(match.group(1)), float(match.group(2))
        if _valid_lat_lng(lat, lng):
            return lat, lng, None
        return None, None, (
            "Coordonnées invalides : latitude entre -90 et 90, longitude entre -180 et 180."
        )
    url = text if "://" in text else "https://" + text
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not _google_maps_host(parsed.netloc):
        return None, None, (
            "Adresse Google Maps invalide. Collez un lien Google Maps "
            "(ex. https://maps.app.goo.gl/…) ou les coordonnées « lat, lng »."
        )
    if parsed.netloc.lower().split(":")[0] in ("goo.gl", "maps.app.goo.gl"):
        url, error = _resolve_maps_short_link(url)
        if error:
            return None, None, error
    decoded = unquote(url)
    for pattern in (
        r"@(-?\d{1,3}(?:\.\d+)?),(-?\d{1,3}(?:\.\d+)?)",
        r"!3d(-?\d{1,3}(?:\.\d+)?)!4d(-?\d{1,3}(?:\.\d+)?)",
        r"[?&](?:q|ll|query|destination|center)=(-?\d{1,3}(?:\.\d+)?),(-?\d{1,3}(?:\.\d+)?)",
    ):
        match = re.search(pattern, decoded)
        if match:
            lat, lng = float(match.group(1)), float(match.group(2))
            if _valid_lat_lng(lat, lng):
                return lat, lng, None
    return None, None, (
        "Impossible de lire la position dans ce lien. Ouvrez-le dans Google Maps, "
        "puis collez l'URL complète ou les coordonnées « lat, lng »."
    )


def food_icon_for(name="", description="", category=""):
    """Icone photo correspondant a un plat (selon nom/description), ou None."""
    text = _sans_accents(f"{name} {description}").lower()
    if "pizza" in text:
        return FOOD_ICONS["pizza"]
    if "salade" in text or "salad" in text:
        return FOOD_ICONS["salade"]
    if "wrap" in text or "tacos" in text or "burrito" in text:
        return FOOD_ICONS["wrap"]
    if "cookie" in text or "biscuit" in text or "donut" in text or "beignet" in text:
        return FOOD_ICONS["donut"]
    if (
        "sprite" in text
        or "soda" in text
        or "cola" in text
        or "gazeuse" in text
        or "canette" in text
    ):
        return FOOD_ICONS["sprite"]
    if "poulet" in text or "chicken" in text:
        return FOOD_ICONS["poulet-frit"]
    return None


def _food_icon_filter(item):
    """Filtre Jinja : icone photo d'un plat (ligne menu_items) ou None."""
    if item is None:
        return None
    try:
        name = item["name"] or ""
        description = item["description"] or ""
        category = item["category"] or ""
    except Exception:  # pragma: no cover - entree inattendue
        return food_icon_for(str(item))
    return food_icon_for(name, description, category)


def _format_amount(value):
    """Montant avec separateur de milliers (espace) et 2 decimales."""
    return f"{value:,.2f}".replace(",", " ")


def fmt_amount(minor, currency):
    """Formate une unite mineure dans sa devise (USD : cents, CDF : francs)."""
    currency = currency if currency in CURRENCIES else DEFAULT_CURRENCY
    value = (minor or 0) / (100 if currency == "USD" else 1)
    return f"{_format_amount(value)} {CURRENCIES[currency]}"


def fmt_money(cents):
    """Convertit des cents USD vers la devise affichee (taux fixe)."""
    currency = get_currency()
    return fmt_amount(usd_cents_to_minor(cents, currency), currency)


def item_price_minor(item, currency=None):
    """Prix d'une ligne (plat ou ligne de commande) dans `currency`.

    Utilise le montant d'origine enregistre avec sa devise quand il existe :
    un prix saisi en CDF n'est jamais arrondi par un aller-retour USD.
    """
    currency = currency or get_currency()
    keys = item.keys() if hasattr(item, "keys") else ()
    amount = item["price_amount"] if "price_amount" in keys else None
    cur = item["price_currency"] if "price_currency" in keys else None
    if amount is None or not cur:
        cur, amount = "USD", item["price_cents"]
    return convert_minor(amount, cur, currency)


def invoice_number(order):
    return f"F-{order['id']:06d}"


def order_currency(order):
    """Devise enregistree avec la commande (repli USD pour les anciennes)."""
    keys = order.keys() if hasattr(order, "keys") else ()
    return (order["currency"] if "currency" in keys and order["currency"] else "USD")


def order_total_amount(order):
    """Total de la commande en unite mineure de sa devise."""
    currency = order_currency(order)
    keys = order.keys() if hasattr(order, "keys") else ()
    if "total_amount" in keys and order["total_amount"] is not None:
        return order["total_amount"]
    return usd_cents_to_minor(order["total_cents"], currency)


def order_item_unit(item, currency):
    """Prix unitaire d'une ligne : instantane de la commande si present."""
    keys = item.keys() if hasattr(item, "keys") else ()
    if "unit_amount" in keys and item["unit_amount"] is not None:
        return item["unit_amount"]
    return item_price_minor(item, currency)


def order_item_details(item):
    """« Taille : … · Ingrédients : … » (vide pour les anciennes commandes)."""
    keys = item.keys() if hasattr(item, "keys") else ()
    parts = []
    if "size_label" in keys and item["size_label"]:
        parts.append(f"Taille : {item['size_label']}")
    if "extras_label" in keys and item["extras_label"]:
        parts.append(f"Ingrédients : {item['extras_label']}")
    return " · ".join(parts)


def invoice_token_expiry():
    """Date d'expiration (UTC, sans suffixe) d'un nouveau jeton de facture."""
    moment = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
        days=INVOICE_LINK_TTL_DAYS
    )
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def invoice_link_valid(order):
    """Le lien public de facture expire INVOICE_LINK_TTL_DAYS jours apres sa creation.

    Utilise orders.invoice_token_expires_at ; pour les anciennes commandes sans
    cette valeur, repli sur invoice_token_created_at (ou created_at) + duree.
    """
    keys = order.keys() if hasattr(order, "keys") else ()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    expires = order["invoice_token_expires_at"] if "invoice_token_expires_at" in keys else None
    if expires:
        try:
            return now < datetime.strptime(str(expires)[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    created = None
    if "invoice_token_created_at" in keys:
        created = order["invoice_token_created_at"]
    created = created or order["created_at"]
    if not created:
        return True
    try:
        moment = datetime.strptime(str(created)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return True
    age = now - moment
    return age < timedelta(days=INVOICE_LINK_TTL_DAYS)


def issue_invoice_token(db, order_id):
    """Cree un nouveau jeton de facture, valable INVOICE_LINK_TTL_DAYS jours."""
    token = uuid.uuid4().hex
    db.execute(
        """UPDATE orders SET invoice_token = ?, invoice_token_created_at = ?,
               invoice_token_expires_at = ? WHERE id = ?""",
        (token, now_iso(), invoice_token_expiry(), order_id),
    )
    return token


app.jinja_env.filters["money"] = fmt_money
app.jinja_env.filters["money_minor"] = lambda minor: fmt_amount(minor, get_currency())
app.jinja_env.filters["money_cur"] = fmt_amount
app.jinja_env.filters["item_price"] = lambda item: fmt_amount(
    item_price_minor(item), get_currency()
)
app.jinja_env.filters["price_in"] = lambda item, currency: fmt_amount(
    item_price_minor(item, currency), currency
)
app.jinja_env.filters["line_price_in"] = lambda item, currency: fmt_amount(
    item_price_minor(item, currency) * (item["quantity"] or 0), currency
)
app.jinja_env.filters["food_icon"] = _food_icon_filter


# --- Securite (CSRF + redirections) -----------------------------------------
CSRF_FIELD = "csrf_token"


def csrf_token():
    """Jeton CSRF de la session (cree au besoin)."""
    token = session.get("_csrf_token")
    if not token:
        token = uuid.uuid4().hex
        session["_csrf_token"] = token
    return token


@app.before_request
def csrf_protect():
    """Refuse tout POST sans jeton CSRF valide (formulaires et API).

    Seul le webhook Airtel Money (/webhooks/airtel) est exempte de CSRF : son
    authenticite est verifiee par signature puis par re-interrogation du statut.
    """
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    if request.path.rstrip("/") in ("/webhooks/airtel", "/webhooks/whatsapp"):
        return None
    if not app.config.get("CSRF_ENABLED", True):
        return None
    sent = request.form.get(CSRF_FIELD) or request.headers.get("X-CSRFToken")
    expected = session.get("_csrf_token")
    if expected and sent and hmac.compare_digest(str(sent), str(expected)):
        return None
    flash("Jeton de securite invalide ou expire. Reessayez.", "error")
    return redirect(request.referrer or url_for("index"))


# --- Garde des proprietaires sans abonnement actif -------------------------
OWNER_BLOCKED_ALLOWED_ENDPOINTS = {
    "subscribe",
    "subscribe_payment_status",
    # Callback serveur Airtel : jamais dependant d'une session navigateur.
    "airtel_webhook",
    "logout",
    "settings",
    "share",
    "static",
}


def owner_subscription_guard_message(owner_id):
    if subscription_blocked(owner_id):
        return "Votre abonnement est suspendu — veuillez payer pour continuer."
    return "Votre abonnement n'est pas actif — veuillez payer pour continuer."


@app.before_request
def guard_blocked_owner():
    """Un proprietaire sans abonnement actif n'accede qu'a /subscribe, /logout,
    /settings et /share (controle serveur de chaque action proprietaire)."""
    if request.endpoint is None or request.endpoint in OWNER_BLOCKED_ALLOWED_ENDPOINTS:
        return None
    user = current_user()
    if user is None or user["role"] != ROLE_OWNER:
        return None
    if not has_active_subscription(user["id"]):
        flash(owner_subscription_guard_message(user["id"]), "error")
        return redirect(url_for("subscribe"))
    return None


# --- Statistiques de visites anonymes ---------------------------------------
VISITOR_COOKIE = "lushi_vid"
TRACKED_PUBLIC_ENDPOINTS = {"index", "restaurants", "restaurant"}
BOT_UA_RE = re.compile(
    r"bot|crawler|spider|slurp|bingpreview|facebookexternalhit|headless|"
    r"python-requests|curl/|wget/|scrapy|monitor",
    re.IGNORECASE,
)


def _request_is_bot():
    ua = request.headers.get("User-Agent", "")
    if not ua.strip():
        return True
    return bool(BOT_UA_RE.search(ua))


def _visitor_hash(visitor_id, day):
    key = (app.secret_key or DEFAULT_SECRET_KEY).encode("utf-8")
    message = f"{day}:{visitor_id}".encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


@app.before_request
def capture_visit_candidate():
    """Prepare le comptage anonyme sur les pages publiques uniquement."""
    if request.method != "GET":
        return None
    if request.endpoint not in TRACKED_PUBLIC_ENDPOINTS:
        return None
    if request.headers.get("DNT", "").strip() == "1":
        return None
    if request.headers.get("Sec-GPC", "").strip() == "1":
        return None
    if _request_is_bot():
        return None
    if request.path.startswith("/static/"):
        return None
    user = current_user()
    if user is not None and user["role"] == ROLE_ADMIN:
        return None
    # Pages privees / admin / jetons exclus par leur endpoint.
    vid = request.cookies.get(VISITOR_COOKIE, "")
    if not re.fullmatch(r"[0-9a-f]{32}", vid or ""):
        vid = uuid.uuid4().hex
        g._new_visitor_cookie = True
    g._visitor_id = vid
    g._track_visit = True
    return None


@app.after_request
def record_visit(response):
    """Enregistre seulement des agregats quotidiens (aucune IP, UA ni chemin)."""
    if not g.get("_track_visit"):
        return response
    if response.status_code >= 400 or response.is_streamed:
        return response
    try:
        db = get_db()
        day = local_today().isoformat()
        vid = g.get("_visitor_id")
        visitor_digest = _visitor_hash(vid, day)
        cur = db.execute(
            "INSERT OR IGNORE INTO site_stats_visitors (day, visitor_hash) VALUES (?, ?)",
            (day, visitor_digest),
        )
        is_new = 1 if cur.rowcount > 0 else 0
        db.execute(
            """INSERT INTO site_stats_daily (day, unique_visitors, page_views)
               VALUES (?, ?, 1)
               ON CONFLICT(day) DO UPDATE SET
                   unique_visitors = site_stats_daily.unique_visitors + excluded.unique_visitors,
                   page_views = site_stats_daily.page_views + 1""",
            (day, is_new),
        )
        prune_visitor_hashes(db, local_today())
        db.commit()
        if g.get("_new_visitor_cookie"):
            response.set_cookie(
                VISITOR_COOKIE,
                vid,
                max_age=180 * 24 * 3600,
                httponly=True,
                samesite="Lax",
                secure=SESSION_COOKIE_SECURE,
            )
    except Exception as exc:  # ne jamais casser une page publique
        app.logger.warning("Statistiques de visite ignorees : %s", exc)
    return response


def safe_next_url(target):
    """N'accepte qu'un chemin local : refuse '//', les URLs absolues et '\\\\'."""
    if not target:
        return None
    target = target.strip()
    if not target.startswith("/") or target.startswith("//"):
        return None
    if target.startswith("/\\") or "\\" in target or "://" in target:
        return None
    return target


# --- Anti force brute (table SQLite login_attempts) ------------------------
# Pas de dependance externe : chaque echec est une ligne (IP, email, date).
def _client_ip():
    return request.remote_addr or ""


def _prune_login_attempts(db, cutoff):
    """Supprime les echecs plus anciens que la fenetre de blocage."""
    db.execute("DELETE FROM login_attempts WHERE attempted_at < ?", (cutoff,))


def login_block_seconds(email, ip=None):
    """Secondes restantes de blocage de connexion (0 = non bloquee).

    Blocage apres LOGIN_MAX_ATTEMPTS echecs pour la meme IP OU le meme email
    pendant LOGIN_BLOCK_SECONDS. Il se leve automatiquement a l'expiration du
    delai, sans intervention.
    """
    db = get_db()
    now = time.time()
    cutoff = now - LOGIN_BLOCK_SECONDS
    _prune_login_attempts(db, cutoff)
    db.commit()
    remaining = 0
    checks = (
        ("ip", ip if ip is not None else _client_ip()),
        ("email", (email or "").lower()),
    )
    for field, value in checks:  # noms de colonnes fixes : pas d'injection SQL
        if not value:
            continue
        rows = db.execute(
            f"""SELECT attempted_at FROM login_attempts
                WHERE {field} = ? AND attempted_at >= ?
                ORDER BY attempted_at""",
            (value, cutoff),
        ).fetchall()
        if len(rows) >= LOGIN_MAX_ATTEMPTS:
            wait = LOGIN_BLOCK_SECONDS - (now - rows[-1]["attempted_at"])
            remaining = max(remaining, int(wait) + 1)
    return remaining


def record_login_failure(email, ip=None):
    """Enregistre un echec de connexion (IP + email)."""
    db = get_db()
    db.execute(
        "INSERT INTO login_attempts (ip, email, attempted_at) VALUES (?, ?, ?)",
        (ip if ip is not None else _client_ip(), (email or "").lower(), time.time()),
    )
    db.commit()


def reset_login_failures(email):
    """Efface les echecs de cet email apres une connexion reussie."""
    db = get_db()
    db.execute("DELETE FROM login_attempts WHERE email = ?", ((email or "").lower(),))
    db.commit()


# Hachage factice : le mot de passe est verifie meme si l'email n'existe pas,
# pour que le temps de reponse ne revele pas la presence du compte.
_DUMMY_PASSWORD_HASH = generate_password_hash(uuid.uuid4().hex)


def _start_user_session(user):
    """Ouvre la session connectee : renouvelle l'identifiant (anti fixation),
    conserve le panier et les preferences, et fixe la duree de vie."""
    cart_data = session.get("cart")
    prefs = {key: session[key] for key in ("currency",) if key in session}
    session.clear()
    session.update(prefs)
    if cart_data:
        session["cart"] = cart_data
    session.permanent = True
    session["user_id"] = user["id"]


# --- Base de donnees --------------------------------------------------------
def get_db():
    if "db" not in g:
        if database.is_postgres():
            g.db = database.connect_postgres()
        else:
            db_path = database.sqlite_path(
                os.path.join(app.instance_path, "lushi_foods.db")
            )
            db_dir = os.path.dirname(db_path)
            if db_dir:
                os.makedirs(db_dir, exist_ok=True)
            g.db = sqlite3.connect(db_path)
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _table_columns(db, table):
    return [r["name"] for r in db.execute(f"PRAGMA table_info({table})").fetchall()]


def _table_exists(db, table):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
        is not None
    )


def _rebuild_users_for_admin(db):
    """Autorise le role 'admin' dans une base creee avant son ajout."""
    row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'users'"
    ).fetchone()
    if row is None or not row["sql"] or "'admin'" in row["sql"]:
        return
    db.commit()
    db.execute("PRAGMA foreign_keys = OFF")
    db.execute(
        """CREATE TABLE users_new (
               id            INTEGER PRIMARY KEY AUTOINCREMENT,
               email         TEXT NOT NULL UNIQUE,
               password_hash TEXT NOT NULL,
               role          TEXT NOT NULL CHECK (role IN ('owner', 'client', 'admin')),
               name          TEXT,
               phone         TEXT,
               latitude      REAL,
               longitude     REAL,
               created_at    TEXT NOT NULL
           )"""
    )
    db.execute(
        """INSERT INTO users_new
               (id, email, password_hash, role, name, phone, latitude, longitude, created_at)
           SELECT id, email, password_hash, role, name, phone, latitude, longitude, created_at
           FROM users"""
    )
    db.execute("DROP TABLE users")
    db.execute("ALTER TABLE users_new RENAME TO users")
    db.commit()
    db.execute("PRAGMA foreign_keys = ON")


def _rebuild_subscription_payments(db, old_columns):
    """Recree subscription_payments avec le schema courant (colonnes + CHECK).

    Necessaire pour les bases creees avant le complement Airtel Money : SQLite
    ne permet ni d'ajouter des valeurs au CHECK(status) ni de renommer une
    colonne sans reconstruction. Les donnees existantes sont conservees.
    """
    old_columns = list(old_columns)
    db.commit()
    db.execute("PRAGMA foreign_keys = OFF")
    db.execute("ALTER TABLE subscription_payments RENAME TO subscription_payments__old")
    db.executescript(
        """
CREATE TABLE subscription_payments (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id               INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    plan_code              TEXT NOT NULL,
    reference_amount_cents INTEGER NOT NULL DEFAULT 0,
    currency               TEXT NOT NULL DEFAULT 'USD',
    amount_minor           INTEGER NOT NULL DEFAULT 0,
    mode                   TEXT NOT NULL DEFAULT 'mobile_money',
    reference              TEXT,
    paid_at                TEXT NOT NULL,
    periods                INTEGER NOT NULL DEFAULT 1,
    period_start           TEXT,
    period_end             TEXT,
    status                 TEXT NOT NULL DEFAULT 'pending'
                               CHECK (status IN ('pending', 'confirmed', 'rejected', 'expired')),
    recorded_by            TEXT NOT NULL DEFAULT 'owner',
    recorded_by_id         INTEGER,
    note                   TEXT,
    created_at             TEXT NOT NULL,
    reviewed_at            TEXT,
    reviewed_by            INTEGER,
    provider               TEXT DEFAULT 'airtel_money',
    provider_reference     TEXT,
    provider_status        TEXT,
    msisdn                 TEXT,
    airtel_mode            TEXT,
    requested_at           TEXT,
    confirmed_at           TEXT,
    expires_at             TEXT,
    raw_callback           TEXT
);
"""
    )
    target_columns = [
        "id",
        "owner_id",
        "plan_code",
        "reference_amount_cents",
        "currency",
        "amount_minor",
        "mode",
        "reference",
        "paid_at",
        "periods",
        "period_start",
        "period_end",
        "status",
        "recorded_by",
        "recorded_by_id",
        "note",
        "created_at",
        "reviewed_at",
        "reviewed_by",
        "provider",
        "provider_reference",
        "provider_status",
        "msisdn",
        "airtel_mode",
        "requested_at",
        "confirmed_at",
        "expires_at",
        "raw_callback",
    ]
    defaults = {}
    select_exprs = []
    for col in target_columns:
        if col in old_columns:
            select_exprs.append(f'"{col}"')
        else:
            select_exprs.append(defaults.get(col, "NULL"))
    db.execute(
        f"INSERT INTO subscription_payments ({', '.join(target_columns)}) "
        f"SELECT {', '.join(select_exprs)} FROM subscription_payments__old"
    )
    db.execute("DROP TABLE subscription_payments__old")
    db.commit()
    db.execute("PRAGMA foreign_keys = ON")


def _migrate_postgres_schema(db):
    """Ajoute/renomme les colonnes apparues apres la creation initiale du schema PG."""
    restaurant_columns = _table_columns(db, "restaurants")
    if "logo_filename" not in restaurant_columns:
        db.execute("ALTER TABLE restaurants ADD COLUMN logo_filename TEXT")

    user_columns = _table_columns(db, "users")
    if "whatsapp_opt_in" not in user_columns:
        db.execute(
            "ALTER TABLE users ADD COLUMN whatsapp_opt_in INTEGER NOT NULL DEFAULT 0"
        )
    if "whatsapp_opt_in_at" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN whatsapp_opt_in_at TEXT")

    notification_columns = _table_columns(db, "notifications")
    if "provider_message_id" not in notification_columns:
        if "provider_sid" in notification_columns:
            db.execute(
                "ALTER TABLE notifications RENAME COLUMN provider_sid TO provider_message_id"
            )
        else:
            db.execute("ALTER TABLE notifications ADD COLUMN provider_message_id TEXT")
    elif "provider_sid" in notification_columns:
        db.execute(
            "UPDATE notifications SET provider_message_id = provider_sid "
            "WHERE provider_message_id IS NULL"
        )
    if "error_code" not in notification_columns:
        db.execute("ALTER TABLE notifications ADD COLUMN error_code TEXT")
    if "error_message" not in notification_columns:
        db.execute("ALTER TABLE notifications ADD COLUMN error_message TEXT")

    admin_columns = _table_columns(db, "admin_settings")
    if (
        "subscription_reminders_enabled" not in admin_columns
        and _LEGACY_REMINDERS_COLUMN in admin_columns
    ):
        db.execute(
            f"ALTER TABLE admin_settings RENAME COLUMN {_LEGACY_REMINDERS_COLUMN} "
            "TO subscription_reminders_enabled"
        )
        admin_columns = _table_columns(db, "admin_settings")
    if "subscription_reminders_enabled" not in admin_columns:
        db.execute(
            "ALTER TABLE admin_settings ADD COLUMN subscription_reminders_enabled "
            "INTEGER NOT NULL DEFAULT 0"
        )
    if "escalation_delay_minutes" not in admin_columns:
        db.execute(
            "ALTER TABLE admin_settings ADD COLUMN escalation_delay_minutes "
            "INTEGER NOT NULL DEFAULT 3"
        )
    if "whatsapp_utility_rate_usd" not in admin_columns:
        db.execute(
            "ALTER TABLE admin_settings ADD COLUMN whatsapp_utility_rate_usd "
            "REAL NOT NULL DEFAULT 0.0046"
        )
    if "whatsapp_cost_alert_percent" not in admin_columns:
        db.execute(
            "ALTER TABLE admin_settings ADD COLUMN whatsapp_cost_alert_percent "
            "INTEGER NOT NULL DEFAULT 80"
        )
    plan_columns = _table_columns(db, "plans")
    if "whatsapp_monthly_quota" not in plan_columns:
        db.execute("ALTER TABLE plans ADD COLUMN whatsapp_monthly_quota INTEGER")


def _init_postgres_db():
    """Cree/verifie le schema PostgreSQL (idempotent, protege par verrou).

    Un marqueur dans ``schema_meta`` evite de rejouer le DDL a chaque demarrage
    a froid ; un verrou consultatif PostgreSQL serialise deux instances qui
    demarreraient en meme temps sur une base vide.
    """
    db = get_db()
    try:
        row = db.execute(
            "SELECT value FROM schema_meta WHERE key = ?", ("version",)
        ).fetchone()
        if row is not None and row["value"] == database.PG_SCHEMA_VERSION:
            return
    except sqlite3.Error:
        db.rollback()

    locked = False
    try:
        db.execute("SELECT pg_advisory_lock(?)", (database.PG_LOCK_KEY,))
        locked = True
        try:
            row = db.execute(
                "SELECT value FROM schema_meta WHERE key = ?", ("version",)
            ).fetchone()
            if row is not None and row["value"] == database.PG_SCHEMA_VERSION:
                db.commit()
                return
        except sqlite3.Error:
            db.rollback()

        db.executescript(database.postgres_schema(SCHEMA))
        _migrate_postgres_schema(db)
        ensure_default_plans(db)
        get_admin_settings(db, ensure=True)
        migrate_existing_owners(db)
        prune_visitor_hashes(db)
        db.execute(
            """INSERT INTO schema_meta (key, value) VALUES (?, ?)
               ON CONFLICT (key) DO UPDATE SET value = excluded.value""",
            ("version", database.PG_SCHEMA_VERSION),
        )
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        raise
    finally:
        if locked:
            try:
                db.execute("SELECT pg_advisory_unlock(?)", (database.PG_LOCK_KEY,))
                db.commit()
            except Exception:
                try:
                    db.rollback()
                except Exception:
                    pass


def init_db():
    if database.is_postgres():
        _init_postgres_db()
        return
    db = get_db()
    # Ancienne table subscription_payments (liee au restaurant) : on la conserve
    # sous un autre nom avant de creer le nouveau schema lie au proprietaire.
    if _table_exists(db, "subscription_payments"):
        legacy_cols = _table_columns(db, "subscription_payments")
        if "owner_id" not in legacy_cols:
            db.execute(
                "ALTER TABLE subscription_payments RENAME TO subscription_payments_legacy"
            )
            db.commit()
    _rebuild_users_for_admin(db)
    db.executescript(SCHEMA)

    def columns(table):
        return [r["name"] for r in db.execute(f"PRAGMA table_info({table})").fetchall()]

    user_columns = columns("users")
    # Position de l'utilisateur, demandee a l'inscription (pre-remplit le resto).
    if "latitude" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN latitude REAL")
    if "longitude" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN longitude REAL")
    # Consentement WhatsApp : absent = non consenti (aucun envoi automatique).
    if "whatsapp_opt_in" not in user_columns:
        db.execute(
            "ALTER TABLE users ADD COLUMN whatsapp_opt_in INTEGER NOT NULL DEFAULT 0"
        )
    if "whatsapp_opt_in_at" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN whatsapp_opt_in_at TEXT")

    menu_columns = columns("menu_items")
    if "image_filename" not in menu_columns:
        db.execute("ALTER TABLE menu_items ADD COLUMN image_filename TEXT")
    if "category" not in menu_columns:
        db.execute("ALTER TABLE menu_items ADD COLUMN category TEXT")
    if "price_currency" not in menu_columns:
        db.execute("ALTER TABLE menu_items ADD COLUMN price_currency TEXT")
    if "price_amount" not in menu_columns:
        db.execute("ALTER TABLE menu_items ADD COLUMN price_amount INTEGER")
    # Migration : les anciens prix etaient stockes en cents USD.
    db.execute("UPDATE menu_items SET price_currency = 'USD' WHERE price_currency IS NULL")
    db.execute("UPDATE menu_items SET price_amount = price_cents WHERE price_amount IS NULL")

    restaurant_columns = columns("restaurants")
    if "subscription_until" not in restaurant_columns:
        db.execute("ALTER TABLE restaurants ADD COLUMN subscription_until TEXT")
    # Echeance historique de l'abonnement par restaurant (compatibilite).
    if "subscription_current_period_end" not in restaurant_columns:
        db.execute("ALTER TABLE restaurants ADD COLUMN subscription_current_period_end TEXT")
    # Position GPS du restaurant (creee depuis la carte par le proprietaire).
    if "latitude" not in restaurant_columns:
        db.execute("ALTER TABLE restaurants ADD COLUMN latitude REAL")
    if "longitude" not in restaurant_columns:
        db.execute("ALTER TABLE restaurants ADD COLUMN longitude REAL")
    # Logo du restaurant (optionnel, image "assiette" par defaut).
    if "logo_filename" not in restaurant_columns:
        db.execute("ALTER TABLE restaurants ADD COLUMN logo_filename TEXT")

    order_columns = columns("orders")
    if "delivery_address" not in order_columns:
        db.execute("ALTER TABLE orders ADD COLUMN delivery_address TEXT")
    if "delivery_token" not in order_columns:
        db.execute("ALTER TABLE orders ADD COLUMN delivery_token TEXT")
    if "invoice_token" not in order_columns:
        db.execute("ALTER TABLE orders ADD COLUMN invoice_token TEXT")
    if "invoice_token_created_at" not in order_columns:
        db.execute("ALTER TABLE orders ADD COLUMN invoice_token_created_at TEXT")
    if "invoice_token_expires_at" not in order_columns:
        db.execute("ALTER TABLE orders ADD COLUMN invoice_token_expires_at TEXT")
    # Migration : les anciens jetons de facture prennent la date de la commande.
    db.execute(
        """UPDATE orders SET invoice_token_created_at = created_at
           WHERE invoice_token IS NOT NULL AND invoice_token_created_at IS NULL"""
    )
    # Migration : expiration des anciens jetons = creation + INVOICE_LINK_TTL_DAYS.
    db.execute(
        """UPDATE orders SET invoice_token_expires_at =
               datetime(substr(COALESCE(invoice_token_created_at, created_at), 1, 19), ?)
           WHERE invoice_token IS NOT NULL AND invoice_token_expires_at IS NULL""",
        (f"+{INVOICE_LINK_TTL_DAYS} days",),
    )
    if "courier_phone" not in order_columns:
        db.execute("ALTER TABLE orders ADD COLUMN courier_phone TEXT")
    if "currency" not in order_columns:
        db.execute("ALTER TABLE orders ADD COLUMN currency TEXT")
    if "total_amount" not in order_columns:
        db.execute("ALTER TABLE orders ADD COLUMN total_amount INTEGER")
    if "status" not in order_columns:
        db.execute("ALTER TABLE orders ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'")
    # Migration : les anciennes commandes etaient en cents USD.
    db.execute("UPDATE orders SET currency = 'USD' WHERE currency IS NULL")
    db.execute("UPDATE orders SET total_amount = total_cents WHERE total_amount IS NULL")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_delivery_token "
        "ON orders(delivery_token)"
    )
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_invoice_token "
        "ON orders(invoice_token)"
    )

    item_columns = columns("order_items")
    if "price_currency" not in item_columns:
        db.execute("ALTER TABLE order_items ADD COLUMN price_currency TEXT")
    if "price_amount" not in item_columns:
        db.execute("ALTER TABLE order_items ADD COLUMN price_amount INTEGER")
    # Instantane des options (tailles / ingredients) : null pour les anciennes commandes.
    if "size_label" not in item_columns:
        db.execute("ALTER TABLE order_items ADD COLUMN size_label TEXT")
    if "extras_label" not in item_columns:
        db.execute("ALTER TABLE order_items ADD COLUMN extras_label TEXT")
    if "unit_currency" not in item_columns:
        db.execute("ALTER TABLE order_items ADD COLUMN unit_currency TEXT")
    if "unit_amount" not in item_columns:
        db.execute("ALTER TABLE order_items ADD COLUMN unit_amount INTEGER")
    db.execute("UPDATE order_items SET price_currency = 'USD' WHERE price_currency IS NULL")
    db.execute("UPDATE order_items SET price_amount = price_cents WHERE price_amount IS NULL")

    notification_columns = columns("notifications")
    if "read_at" not in notification_columns:
        db.execute("ALTER TABLE notifications ADD COLUMN read_at TEXT")
    # Identifiant fournisseur neutre (ancien nom : provider_sid). Les anciennes
    # lignes sont conservees telles quelles.
    if "provider_message_id" not in notification_columns:
        if "provider_sid" in notification_columns:
            db.execute(
                "ALTER TABLE notifications RENAME COLUMN provider_sid TO provider_message_id"
            )
        else:
            db.execute("ALTER TABLE notifications ADD COLUMN provider_message_id TEXT")
    elif "provider_sid" in notification_columns:
        db.execute(
            "UPDATE notifications SET provider_message_id = provider_sid "
            "WHERE provider_message_id IS NULL"
        )
    if "error_code" not in notification_columns:
        db.execute("ALTER TABLE notifications ADD COLUMN error_code TEXT")
    if "error_message" not in notification_columns:
        db.execute("ALTER TABLE notifications ADD COLUMN error_message TEXT")

    # --- Migrations abonnements / administration ---------------------------
    # Colonnes ajoutees aux reglages (Airtel Money, expiration, anti-abus).
    admin_columns = columns("admin_settings")
    if (
        "subscription_reminders_enabled" not in admin_columns
        and _LEGACY_REMINDERS_COLUMN in admin_columns
    ):
        db.execute(
            f"ALTER TABLE admin_settings RENAME COLUMN {_LEGACY_REMINDERS_COLUMN} "
            "TO subscription_reminders_enabled"
        )
        admin_columns = columns("admin_settings")
    for col_name, col_ddl in (
        ("subscription_reminders_enabled", "INTEGER NOT NULL DEFAULT 0"),
        ("airtel_money_number", "TEXT NOT NULL DEFAULT ''"),
        ("payment_expiry_minutes", "INTEGER NOT NULL DEFAULT 30"),
        ("payment_max_attempts_per_hour", "INTEGER NOT NULL DEFAULT 5"),
        ("escalation_delay_minutes", "INTEGER NOT NULL DEFAULT 3"),
        ("whatsapp_utility_rate_usd", "REAL NOT NULL DEFAULT 0.0046"),
        ("whatsapp_cost_alert_percent", "INTEGER NOT NULL DEFAULT 80"),
    ):
        if col_name not in admin_columns:
            db.execute(f"ALTER TABLE admin_settings ADD COLUMN {col_name} {col_ddl}")
    plan_columns = _table_columns(db, "plans")
    if "whatsapp_monthly_quota" not in plan_columns:
        db.execute("ALTER TABLE plans ADD COLUMN whatsapp_monthly_quota INTEGER")
    # Index de la file d'envoi (idempotents, compatibles SQLite/PostgreSQL).
    for ddl in (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_deliveries_order_channel_kind "
        "ON notification_deliveries(order_id, channel, kind) "
        "WHERE order_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_deliveries_due "
        "ON notification_deliveries(status, scheduled_at)",
        "CREATE INDEX IF NOT EXISTS idx_deliveries_owner "
        "ON notification_deliveries(owner_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_push_subscriptions_user "
        "ON push_subscriptions(user_id, active)",
    ):
        try:
            db.execute(ddl)
        except sqlite3.Error:
            pass

    plan_columns = columns("plans")
    if "max_restaurants" not in plan_columns:
        db.execute("ALTER TABLE plans ADD COLUMN max_restaurants INTEGER")

    payment_columns = columns("subscription_payments")
    payment_sql_row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'subscription_payments'"
    ).fetchone()
    payment_sql = (payment_sql_row["sql"] or "") if payment_sql_row else ""
    needs_rebuild = (
        "airtel_mode" not in payment_columns or "'expired'" not in payment_sql
    )
    if needs_rebuild:
        _rebuild_subscription_payments(db, payment_columns)

    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_sub_payments_owner "
        "ON subscription_payments(owner_id, status)"
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_sub_payments_status "
               "ON subscription_payments(status, paid_at)")
    try:
        db.execute("DROP INDEX IF EXISTS idx_sub_payments_single_pending")
    except sqlite3.Error:
        pass
    # L'unicite d'un paiement en attente par abonnement est controlee par la
    # logique applicative (active_pending_payment / initiate_api_payment), pour
    # laisser l'admin enregistrer plusieurs declarations historiques.
    try:
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_sub_payments_provider_ref "
            "ON subscription_payments(provider_reference) "
            "WHERE provider_reference IS NOT NULL"
        )
    except sqlite3.Error:
        pass
    # Un seul paiement Airtel en attente par proprietaire (anti-double simultane).
    # Les paiements saisis par l'admin (sans canal Airtel) restent multiples.
    try:
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_sub_payments_one_airtel_pending "
            "ON subscription_payments(owner_id) "
            "WHERE status = 'pending' AND airtel_mode IS NOT NULL"
        )
    except sqlite3.Error:
        pass
    # Le role admin n'est plus dans une table separee : on importe les
    # eventuels comptes de l'ancienne table `admins` s'ils n'existent pas.
    if _table_exists(db, "admins"):
        try:
            for old_admin in db.execute("SELECT * FROM admins").fetchall():
                email = (old_admin["email"] or "").strip().lower()
                if not email:
                    continue
                exists = db.execute(
                    "SELECT 1 FROM users WHERE lower(email) = ?", (email,)
                ).fetchone()
                if exists is None:
                    db.execute(
                        """INSERT INTO users (email, password_hash, role, name, created_at)
                           VALUES (?, ?, 'admin', ?, ?)""",
                        (
                            email,
                            old_admin["password_hash"],
                            old_admin["name"],
                            old_admin["created_at"] or now_iso(),
                        ),
                    )
        except sqlite3.Error:
            pass
    ensure_default_plans(db)
    get_admin_settings(db, ensure=True)
    migrate_existing_owners(db)
    prune_visitor_hashes(db)
    db.commit()


def migrate_existing_owners(db=None):
    """Cree un abonnement Standard pour chaque proprietaire existant sans abonnement.

    Par defaut la periode de depart court sur EXISTING_OWNER_START_DAYS jours a
    partir de la migration (ou jusqu'a EXISTING_OWNER_START_DATE si definie) :
    personne n'est bloque du jour au lendemain.
    """
    db = db or get_db()
    today = local_today()
    explicit = _as_date(EXISTING_OWNER_START_DATE)
    default_end = explicit or (today + timedelta(days=max(1, EXISTING_OWNER_START_DAYS)))
    owners = db.execute(
        """SELECT u.* FROM users u
           LEFT JOIN subscriptions s ON s.owner_id = u.id
           WHERE u.role = 'owner' AND s.id IS NULL"""
    ).fetchall()
    created = 0
    now = now_iso()
    for owner in owners:
        db.execute(
            """INSERT INTO subscriptions
                   (owner_id, plan_code, current_period_end, grace_days, manual_block,
                    notes, created_at, updated_at)
               VALUES (?, 'standard', ?, NULL, 0, NULL, ?, ?)""",
            (owner["id"], default_end.isoformat(), now, now),
        )
        db.execute(
            """UPDATE restaurants
               SET subscription_status = 'active',
                   subscription_until = NULL,
                   subscription_current_period_end = ?
               WHERE owner_id = ?""",
            (default_end.isoformat(), owner["id"]),
        )
        log_admin_action_system(
            db,
            "migration_owner_subscription",
            owner["id"],
            {"plan": "standard", "period_end": default_end.isoformat()},
        )
        created += 1
    return created


def _validate_image_file(file_storage):
    """Retourne (extension, erreur) pour un fichier image envoye."""
    if file_storage is None or not file_storage.filename:
        return None, None
    original = secure_filename(file_storage.filename)
    ext = original.rsplit(".", 1)[-1].lower() if "." in original else ""
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        return None, "Format d'image non supporte (png, jpg, jpeg, webp, gif)."
    return ext, None


def save_menu_image(file_storage):
    """Enregistre une image de plat. Retourne (filename, erreur)."""
    ext, error = _validate_image_file(file_storage)
    if error:
        return None, error
    if not ext:
        return None, None
    stored = f"{uuid.uuid4().hex}.{ext}"
    storage.save(file_storage, stored, UPLOAD_FOLDER)
    return stored, None


def save_restaurant_logo(file_storage):
    """Enregistre le logo d'un restaurant. Retourne (filename, erreur)."""
    return save_menu_image(file_storage)


def restaurant_logo_available(restaurant):
    if restaurant is None:
        return False
    keys = restaurant.keys() if hasattr(restaurant, "keys") else ()
    if "logo_filename" not in keys:
        return False
    key = restaurant["logo_filename"]
    return bool(key) and storage.exists(key, UPLOAD_FOLDER)


def restaurant_logo_url(restaurant):
    """URL du logo s'il existe, sinon image "assiette" par defaut."""
    if restaurant_logo_available(restaurant):
        return url_for("restaurant_logo", restaurant_id=restaurant["id"])
    return url_for("static", filename=FOOD_ICONS["assiette"])


def delete_restaurant_logo(restaurant):
    """Efface du stockage le logo d'un restaurant (silencieux si absent)."""
    if restaurant is None:
        return
    keys = restaurant.keys() if hasattr(restaurant, "keys") else ()
    filename = restaurant["logo_filename"] if "logo_filename" in keys else None
    if filename:
        storage.delete(filename, UPLOAD_FOLDER)


def menu_item_image_path(item):
    if not item["image_filename"]:
        return None
    key = item["image_filename"]
    if storage.is_database():
        return key if storage.exists(key, UPLOAD_FOLDER) else None
    path = os.path.join(UPLOAD_FOLDER, key)
    return path if os.path.exists(path) else None


def menu_item_image_exists(item):
    key = item["image_filename"] if item is not None else None
    return bool(key) and storage.exists(key, UPLOAD_FOLDER)


def image_response(key, as_attachment=False, download_name=None):
    """Renvoie l'image depuis le stockage courant (disque ou base)."""
    if storage.is_database():
        data = storage.read(key, UPLOAD_FOLDER)
        if data is None:
            return None
        return send_file(
            BytesIO(data),
            mimetype=storage.content_type(key),
            as_attachment=as_attachment,
            download_name=download_name or key,
            conditional=True,
            max_age=0,
        )
    return send_from_directory(
        UPLOAD_FOLDER, key, as_attachment=as_attachment, download_name=download_name
    )


def delete_menu_image(item):
    """Efface du stockage l'image d'un plat (silencieux si absente)."""
    filename = item["image_filename"]
    if not filename:
        return
    storage.delete(filename, UPLOAD_FOLDER)


def delete_restaurant(restaurant_id):
    """Supprime un restaurant et ses donnees (sans commit).

    Les plats, commandes, lignes de commande et notifications partent via les
    cles etrangeres en cascade ; les images des plats et le logo sont effaces du stockage.
    """
    db = get_db()
    resto = db.execute(
        "SELECT * FROM restaurants WHERE id = ?", (restaurant_id,)
    ).fetchone()
    if resto is not None:
        delete_restaurant_logo(resto)
    for item in db.execute(
        "SELECT * FROM menu_items WHERE restaurant_id = ?", (restaurant_id,)
    ).fetchall():
        delete_menu_image(item)
        for extra in db.execute(
            "SELECT * FROM menu_item_extras WHERE menu_item_id = ?", (item["id"],)
        ).fetchall():
            delete_extra_image(extra)
    db.execute("DELETE FROM restaurants WHERE id = ?", (restaurant_id,))


def delete_owner_restaurants(owner_id, name=None):
    """Supprime les restaurants d'un proprietaire (tous, ou ceux du nom donne).

    Retourne le nombre de restaurants supprimes.
    """
    db = get_db()
    sql = "SELECT id FROM restaurants WHERE owner_id = ?"
    params = [owner_id]
    if name is not None:
        sql += " AND name = ?"
        params.append(name)
    ids = [r["id"] for r in db.execute(sql, params).fetchall()]
    for restaurant_id in ids:
        delete_restaurant(restaurant_id)
    db.commit()
    return len(ids)


# --- Authentification -------------------------------------------------------
def current_admin():
    """Compte admin connecte (role admin dans users), sinon None."""
    user = current_user()
    if user is not None and user["role"] == ROLE_ADMIN:
        return user
    return None


def admin_required(view):
    """Reserve une route au role admin.

    Non connecte -> redirection vers /login ; autre role -> 403.
    """
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if user is None:
            flash("Veuillez vous connecter.", "error")
            if request.method == "GET":
                return redirect(url_for("login", next=request.path))
            return redirect(url_for("login"))
        if user["role"] != ROLE_ADMIN:
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def current_user():
    if "current_user" in g:
        return g.current_user
    user = None
    uid = session.get("user_id")
    if uid is not None:
        user = get_db().execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    g.current_user = user
    return user


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if user is None:
            flash("Veuillez vous connecter.", "error")
            # On ne renvoie apres connexion que vers une page consultable en GET.
            if request.method == "GET":
                return redirect(url_for("login", next=request.path))
            return redirect(url_for("login"))
        if user["role"] == ROLE_ADMIN:
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def role_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = current_user()
            if user is None:
                flash("Veuillez vous connecter.", "error")
                return redirect(url_for("login", next=request.path))
            if user["role"] == ROLE_ADMIN:
                abort(403)
            if user["role"] not in roles:
                flash(
                    "Acces reserve aux proprietaires." if ROLE_OWNER in roles else "Acces refuse.",
                    "error",
                )
                return redirect(url_for("index"))
            if user["role"] == ROLE_OWNER and not has_active_subscription(user["id"]):
                flash(owner_subscription_guard_message(user["id"]), "error")
                return redirect(url_for("subscribe"))
            return view(*args, **kwargs)

        return wrapped

    return decorator


def forbid_admin():
    """Renvoie une reponse 403 si un compte admin tente une route interdite."""
    user = current_user()
    if user is not None and user["role"] == ROLE_ADMIN:
        abort(403)
    return None


def restaurant_owner_blocked(restaurant, db=None):
    """Vrai si le proprietaire du restaurant est bloque (abonnement)."""
    if restaurant is None:
        return False
    keys = restaurant.keys() if hasattr(restaurant, "keys") else ()
    owner_id = restaurant["owner_id"] if "owner_id" in keys else None
    if not owner_id:
        return False
    return subscription_blocked(owner_id, db=db)


def restaurant_publicly_available(restaurant, db=None):
    """Restaurant visible/commandable : actif, non expire et proprietaire a jour."""
    if not subscription_active(restaurant):
        return False
    return not restaurant_owner_blocked(restaurant, db=db)


def get_restaurant_or_404(restaurant_id):
    return get_db().execute(
        "SELECT * FROM restaurants WHERE id = ?", (restaurant_id,)
    ).fetchone()


def require_owner_of(restaurant):
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    if restaurant["owner_id"] != user["id"]:
        flash("Vous n'etes pas proprietaire de ce restaurant.", "error")
        return redirect(url_for("index"))
    return None


# --- Panier (stocke dans la session, par restaurant) ------------------------
# Une ligne = plat + taille + ingredients ; les anciennes lignes {item_id: qty}
# restent lues telles quelles. Deux ajouts identiques fusionnent (plafond 99).
def get_cart():
    cart = session.get("cart")
    return cart if isinstance(cart, dict) else {}


def save_cart(cart):
    session["cart"] = cart
    session.modified = True


def _cart_store(cart, restaurant_id):
    store = cart.get(str(restaurant_id))
    if not isinstance(store, dict):
        store = {}
        cart[str(restaurant_id)] = store
    return store


def _line_key(item_id, size_id=None, extra_ids=None):
    """Cle stable d'une ligne : plat + taille + ingredients tries."""
    extras = "-".join(str(x) for x in sorted(extra_ids or []))
    return f"{int(item_id)}:{int(size_id or 0)}:{extras}"


def _line_data(value):
    """Normalise une entree du panier (ancien format entier inclus) ou None."""
    if isinstance(value, dict):
        qty = max(0, min(99, _as_int(value.get("qty"))))
        if qty <= 0:
            return None
        return {
            "item_id": _as_int(value.get("item_id")) or None,
            "size_id": _as_int(value.get("size_id")) or None,
            "extras": sorted({_as_int(x) for x in (value.get("extras") or []) if _as_int(x)}),
            "qty": qty,
        }
    qty = max(0, min(99, _as_int(value)))
    if qty <= 0:
        return None
    return {"item_id": None, "size_id": None, "extras": [], "qty": qty}


def cart_count():
    """Nombre total d'articles dans le panier (tous restaurants)."""
    total = 0
    for store in get_cart().values():
        if isinstance(store, dict):
            for value in store.values():
                line = _line_data(value)
                if line:
                    total += line["qty"]
    return total


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def cart_first_restaurant():
    """Premier restaurant ayant un panier non vide (pour le lien d'en-tete)."""
    for rid, store in get_cart().items():
        if not isinstance(store, dict):
            continue
        if any(_line_data(value) for value in store.values()):
            rid = _as_int(rid)
            if rid:
                return rid
    return None


def get_item_sizes(item_id):
    return get_db().execute(
        "SELECT * FROM menu_item_sizes WHERE menu_item_id = ? ORDER BY position, id",
        (item_id,),
    ).fetchall()


def get_item_extras(item_id):
    return get_db().execute(
        "SELECT * FROM menu_item_extras WHERE menu_item_id = ? ORDER BY position, id",
        (item_id,),
    ).fetchall()


def _option_usd_cents(option):
    """Supplement d'une option en cents USD (devise de reference)."""
    currency, amount = _item_price_fields(option)
    return minor_to_usd_cents(amount, currency)


def unit_price_cents(item, size=None, extras=None):
    """Prix unitaire en cents USD : plat + taille + ingredients (calcule serveur)."""
    total = item["price_cents"]
    if size is not None:
        total += _option_usd_cents(size)
    for extra in extras or []:
        total += _option_usd_cents(extra)
    return total


def unit_price_minor(item, size=None, extras=None, currency=None):
    """Prix unitaire dans `currency`, sans perte pour les montants d'origine."""
    currency = currency or get_currency()
    total = item_price_minor(item, currency)
    if size is not None:
        total += item_price_minor(size, currency)
    for extra in extras or []:
        total += item_price_minor(extra, currency)
    return total


def cart_lines(restaurant_id):
    """Retourne (lignes, total_cents, quantite) du panier d'un restaurant.

    Chaque ligne contient aussi `display_total` : le total exact dans la devise
    affichee, calcule depuis les prix d'origine (sans arrondi intermediaire).
    """
    store = get_cart().get(str(restaurant_id), {})
    lines, total, count = [], 0, 0
    if not isinstance(store, dict):
        return lines, total, count
    db = get_db()
    for key, value in store.items():
        line = _line_data(value)
        if line is None:
            continue
        qty = line["qty"]
        item_id = line["item_id"] or _as_int(str(key).split(":")[0])
        row = db.execute(
            "SELECT * FROM menu_items WHERE id = ? AND restaurant_id = ?",
            (item_id, restaurant_id),
        ).fetchone()
        if row is None:
            continue
        size = None
        if line["size_id"]:
            size = db.execute(
                "SELECT * FROM menu_item_sizes WHERE id = ? AND menu_item_id = ?",
                (line["size_id"], item_id),
            ).fetchone()
        extras = []
        if line["extras"]:
            marks = ",".join("?" * len(line["extras"]))
            extras = db.execute(
                f"""SELECT * FROM menu_item_extras
                    WHERE menu_item_id = ? AND id IN ({marks}) ORDER BY position, id""",
                [item_id, *line["extras"]],
            ).fetchall()
        unit_cents = unit_price_cents(row, size, extras)
        unit_display = unit_price_minor(row, size, extras)
        lines.append({
            "key": key,
            "item": row,
            "size": size,
            "extras": extras,
            "qty": qty,
            "line_total": unit_cents * qty,
            "display_total": unit_display * qty,
            "unit_cents": unit_cents,
            "unit_display": unit_display,
            "size_label": size["label"] if size else None,
            "extras_label": ", ".join(e["name"] for e in extras) or None,
        })
        total += unit_cents * qty
        count += qty
    return lines, total, count


def _item_price_fields(item):
    """(devise, montant) d'origine d'un plat, avec repli sur les cents USD."""
    keys = item.keys() if hasattr(item, "keys") else ()
    cur = item["price_currency"] if "price_currency" in keys else None
    amount = item["price_amount"] if "price_amount" in keys else None
    if not cur or amount is None:
        return "USD", item["price_cents"]
    return cur, amount


def item_options_for(items):
    """{item_id: {"sizes": [...], "extras": [...]}} pour les plats donnes."""
    db = get_db()
    options = {}
    for item in items:
        sizes = db.execute(
            "SELECT * FROM menu_item_sizes WHERE menu_item_id = ? ORDER BY position, id",
            (item["id"],),
        ).fetchall()
        extras = db.execute(
            "SELECT * FROM menu_item_extras WHERE menu_item_id = ? ORDER BY position, id",
            (item["id"],),
        ).fetchall()
        if sizes or extras:
            options[item["id"]] = {"sizes": sizes, "extras": extras}
    return options


def sheet_items_data(items, options):
    """Donnees JSON du panneau de composition (une entree par plat avec options)."""
    data = {"currency": get_currency(), "cdf_per_usd_cent": CDF_PER_USD_CENT, "items": {}}
    entries = data["items"]
    for item in items:
        opts = options.get(item["id"]) or {"sizes": [], "extras": []}
        cur, amount = _item_price_fields(item)
        icon = food_icon_for(item["name"], item["description"] or "", item["category"] or "")
        if item["image_filename"]:
            visuel = url_for("menu_item_image", item_id=item["id"])
        elif icon:
            visuel = url_for("static", filename=icon)
        else:
            visuel = url_for("static", filename=FOOD_ICONS["assiette"])
        entries[str(item["id"])] = {
            "id": item["id"],
            "restaurant_id": item["restaurant_id"],
            "cart_url": url_for("cart_add", restaurant_id=item["restaurant_id"]),
            "name": item["name"],
            "description": item["description"] or "",
            "category": item["category"] or "Autres",
            "image": visuel,
            "price_cents": item["price_cents"],
            "price_currency": cur,
            "price_amount": amount,
            "sizes": [
                {
                    "id": size["id"],
                    "label": size["label"],
                    "detail": size["detail"] or "",
                    "price_cents": _option_usd_cents(size),
                    "price_currency": _item_price_fields(size)[0],
                    "price_amount": _item_price_fields(size)[1],
                    "is_default": bool(size["is_default"]),
                }
                for size in opts["sizes"]
            ],
            "extras": [
                {
                    "id": extra["id"],
                    "name": extra["name"],
                    "price_cents": _option_usd_cents(extra),
                    "price_currency": _item_price_fields(extra)[0],
                    "price_amount": _item_price_fields(extra)[1],
                    "image": (
                        url_for("menu_extra_image", extra_id=extra["id"])
                        if extra["image_filename"] else None
                    ),
                }
                for extra in opts["extras"]
            ],
        }
    return data


def delete_extra_image(extra):
    """Efface du stockage l'image d'un ingredient (silencieux si absente)."""
    filename = extra["image_filename"] if extra is not None else None
    if not filename:
        return
    storage.delete(filename, UPLOAD_FOLDER)


# --- Formulaire proprietaire : tailles et ingredients ----------------------
def _option_currency(values, index):
    currency = values[index] if index < len(values) else get_currency()
    return currency if currency in CURRENCIES else get_currency()


def _read_sizes_from_form(form):
    """Liste de tailles saisies (lignes vides ignorees)."""
    labels = form.getlist("size_label")
    details = form.getlist("size_detail")
    prices = form.getlist("size_price")
    currencies = form.getlist("size_price_currency")
    defaults = {_as_int(x) for x in form.getlist("size_default")}
    rows = []
    for i, label in enumerate(labels):
        label = (label or "").strip()
        if not label:
            continue
        currency = _option_currency(currencies, i)
        try:
            cents, amount = parse_price(prices[i] if i < len(prices) else "", currency)
        except ValueError:
            cents, amount = 0, 0
        rows.append({
            "label": label,
            "detail": (details[i] if i < len(details) else "").strip() or None,
            "price_cents": cents,
            "price_currency": currency,
            "price_amount": amount,
            "position": len(rows),
            "is_default": 1 if i in defaults else 0,
        })
    if rows and not any(row["is_default"] for row in rows):
        rows[0]["is_default"] = 1
    return rows


def _read_extras_from_form(form, files):
    """Liste d'ingredients saisis (id existant, image et suppression d'image)."""
    names = form.getlist("extra_name")
    prices = form.getlist("extra_price")
    currencies = form.getlist("extra_price_currency")
    ids = form.getlist("extra_id")
    images = files.getlist("extra_image")
    removes = {str(x) for x in form.getlist("extra_remove_image")}
    rows = []
    for i, name in enumerate(names):
        name = (name or "").strip()
        if not name:
            continue
        currency = _option_currency(currencies, i)
        try:
            cents, amount = parse_price(prices[i] if i < len(prices) else "", currency)
        except ValueError:
            cents, amount = 0, 0
        extra_id = _as_int(ids[i]) if i < len(ids) else 0
        rows.append({
            "id": extra_id,
            "name": name,
            "price_cents": cents,
            "price_currency": currency,
            "price_amount": amount,
            "position": len(rows),
            "image": images[i] if i < len(images) else None,
            "remove_image": bool(extra_id) and str(extra_id) in removes,
        })
    return rows


def _save_sizes(db, item_id, rows):
    db.execute("DELETE FROM menu_item_sizes WHERE menu_item_id = ?", (item_id,))
    for row in rows:
        db.execute(
            """INSERT INTO menu_item_sizes
                   (menu_item_id, label, detail, price_cents, price_currency,
                    price_amount, position, is_default)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                item_id, row["label"], row["detail"], row["price_cents"],
                row["price_currency"], row["price_amount"], row["position"],
                row["is_default"],
            ),
        )


def _save_extras(db, item_id, rows):
    """Met a jour les ingredients : supprime les absents (et leur image)."""
    existing = {extra["id"]: extra for extra in get_item_extras(item_id)}
    kept = {row["id"] for row in rows if row["id"]}
    for extra_id, extra in existing.items():
        if extra_id not in kept:
            delete_extra_image(extra)
            db.execute("DELETE FROM menu_item_extras WHERE id = ?", (extra_id,))
    erreurs = []
    for row in rows:
        old = existing.get(row["id"])
        image_filename = old["image_filename"] if old is not None else None
        image = row["image"]
        if image is not None and image.filename:
            saved, error = save_menu_image(image)
            if error:
                erreurs.append(error)
            elif saved:
                if image_filename:
                    delete_extra_image({"image_filename": image_filename})
                image_filename = saved
        elif row["remove_image"] and image_filename:
            delete_extra_image({"image_filename": image_filename})
            image_filename = None
        if old is not None:
            db.execute(
                """UPDATE menu_item_extras
                   SET name = ?, price_cents = ?, price_currency = ?, price_amount = ?,
                       image_filename = ?, position = ?
                   WHERE id = ?""",
                (
                    row["name"], row["price_cents"], row["price_currency"],
                    row["price_amount"], image_filename, row["position"], old["id"],
                ),
            )
        else:
            db.execute(
                """INSERT INTO menu_item_extras
                       (menu_item_id, name, price_cents, price_currency,
                        price_amount, image_filename, position)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    item_id, row["name"], row["price_cents"], row["price_currency"],
                    row["price_amount"], image_filename, row["position"],
                ),
            )
    return erreurs


def option_form_rows(rows):
    """Normalise tailles/ingredients pour le formulaire (prix dans sa devise)."""
    result = []
    for row in rows or []:
        data = dict(row) if not isinstance(row, dict) else row
        currency = data.get("price_currency") or "USD"
        amount = data.get("price_amount")
        if amount is None:
            amount = data.get("price_cents") or 0
        value = amount / 100 if currency == "USD" else amount
        result.append({
            "id": data.get("id"),
            "label": data.get("label") or "",
            "detail": data.get("detail") or "",
            "name": data.get("name") or "",
            "price": f"{value:.2f}" if currency == "USD" else str(int(value)),
            "currency": currency,
            "image": data.get("image_filename"),
        })
    return result


def active_orders_count():
    """Nombre affiche dans la pastille de l'en-tete.

    - Proprietaire : notifications de facture non lues.
    - Client : commandes en cours.
    """
    user = current_user()
    if user is None:
        return 0
    db = get_db()
    if user["role"] == ROLE_ADMIN:
        # L'admin n'a aucun acces aux commandes : aucune requete sur `orders`.
        return 0
    if user["role"] == ROLE_OWNER:
        row = db.execute(
            """SELECT COUNT(*) AS n FROM notifications n
               JOIN orders o ON o.id = n.order_id
               JOIN restaurants r ON r.id = o.restaurant_id
               WHERE r.owner_id = ? AND n.read_at IS NULL""",
            (user["id"],),
        ).fetchone()
    else:
        row = db.execute(
            """SELECT COUNT(*) AS n FROM orders
               WHERE customer_user_id = ? AND status NOT IN ('delivered', 'cancelled')""",
            (user["id"],),
        ).fetchone()
    return row["n"]


@app.context_processor
def inject_globals():
    return {
        "SUBSCRIPTION_PRICE_USD": SUBSCRIPTION_PRICE_USD,
        "SUBSCRIPTION_PERIOD": SUBSCRIPTION_PERIOD,
        "SUBSCRIPTION_CURRENCY": SUBSCRIPTION_CURRENCY,
        "SUBSCRIPTION_APPLIES_TO": SUBSCRIPTION_APPLIES_TO,
        "LUSHI_CONTACT_PHONE": LUSHI_CONTACT_PHONE,
        "LUSHI_CONTACT_EMAIL": LUSHI_CONTACT_EMAIL,
        "current_user": current_user(),
        "current_admin": current_admin(),
        "ROLE_OWNER": ROLE_OWNER,
        "ROLE_CLIENT": ROLE_CLIENT,
        "ROLE_ADMIN": ROLE_ADMIN,
        "PLAN_LABELS": PLAN_LABELS,
        "PLAN_FEATURES": PLAN_FEATURES,
        "CLIENT_FEATURES": CLIENT_FEATURES,
        "PLAN_MAX_RESTAURANTS": PLAN_MAX_RESTAURANTS,
        "SUBSCRIPTION_STATE_LABELS": SUBSCRIPTION_STATE_LABELS,
        "PAYMENT_MODES": PAYMENT_MODES,
        "AIRTEL_MODE_LABELS": AIRTEL_MODE_LABELS,
        "PROVIDER_LABELS": PROVIDER_LABELS,
        "SAASPAY_ENABLED": SAASPAY_ENABLED,
        "SAASPAY_NUMBER": SAASPAY_NUMBER,
        "SAASPAY_INSTRUCTIONS": SAASPAY_INSTRUCTIONS,
        "PAYMENT_STATUS_LABELS": PAYMENT_STATUS_LABELS,
        "fmt_usd_cents": fmt_usd_cents,
        "fmt_usd_cdf": fmt_usd_cdf,
        "fmt_amount": fmt_amount,
        "plan_price_usd": plan_price_usd,
        "plan_price_cdf": plan_price_cdf,
        "mask_phone": mask_phone,
        "plan_max_restaurants": plan_max_restaurants,
        "whatsapp_send_configured": whatsapp_configured(),
        "current_currency": get_currency(),
        "currency_symbol": CURRENCIES[get_currency()],
        "usd_to_cdf": f"{USD_TO_CDF:,.0f}".replace(",", " "),
        "currencies": CURRENCIES,
        "share_url": url_for("index", _external=True),
        "cart_count": cart_count(),
        "cart_restaurant_id": cart_first_restaurant(),
        "notifications_count": active_orders_count(),
        "menu_categories": MENU_CATEGORIES,
        "category_icon_images": CATEGORY_ICON_IMAGES,
        "food_icons": FOOD_ICONS,
        "restaurant_logo_url": restaurant_logo_url,
        "restaurant_logo_available": restaurant_logo_available,
        "sort_options": SORT_OPTIONS,
        "order_statuses": ORDER_STATUSES,
        "csrf_token": csrf_token,
    }


# --- Facture ----------------------------------------------------------------
def build_invoice_text(restaurant, order, items):
    """Texte de la facture, dans la devise enregistree avec la commande."""
    currency = order_currency(order)
    status_label = ORDER_STATUSES.get(order["status"], order["status"])
    lines = [
        f"FACTURE {invoice_number(order)}",
        f"Restaurant : {restaurant['name']}",
        f"Adresse : {restaurant['address']}",
        f"Date : {order['created_at']}",
        f"Statut : {status_label}",
    ]
    if order["delivery_address"]:
        lines.append(f"Livraison : {order['delivery_address']}")
    lines += ["", "Articles :"]
    for it in items:
        unit = order_item_unit(it, currency)
        lines.append(
            f"  - {it['name']} x{it['quantity']} "
            f"@ {fmt_amount(unit, currency)} = {fmt_amount(unit * it['quantity'], currency)}"
        )
        details = order_item_details(it)
        if details:
            lines.append(f"      {details}")
    lines.append("")
    lines.append(f"TOTAL : {fmt_amount(order_total_amount(order), currency)}")
    lines.append("Paiement : à régler directement auprès du restaurant (aucun paiement en ligne).")
    return "\n".join(lines)


def whatsapp_invoice_url(details):
    """Lien wa.me pour partager manuellement la facture (texte + PDF public)."""
    order = details["order"]
    text = build_invoice_text(details["restaurant"], order, details["items"])
    token = order["invoice_token"]
    if token:
        text += f"\nFacture PDF : {public_url('invoice_pdf_public', token=token)}"
    return "https://wa.me/?text=" + quote_plus(text)


def build_invoice_pdf(details):
    """Genere la facture en PDF (reportlab), sur plusieurs pages si besoin.

    L'en-tete de colonnes est repete a chaque page et les noms/adresses longs
    sont enroules au lieu d'etre tronques.
    """
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfgen import canvas

    restaurant = details["restaurant"]
    order = details["order"]
    items = details["items"]
    number = details["invoice_number"]
    currency = order_currency(order)

    buffer = BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4
    x_margin = 18 * mm
    bottom = 22 * mm
    y = height - 20 * mm

    name_x = x_margin
    qty_x = width - 70 * mm
    unit_x = width - 40 * mm
    total_x = width - x_margin
    name_width = qty_x - name_x - 6 * mm

    def new_page():
        c.showPage()
        top = height - 20 * mm
        c.setFont("Helvetica", 9)
        c.drawString(x_margin, top + 6 * mm, f"FACTURE N° {number} (suite)")
        return top

    def wrap(text, font, size, max_width):
        return simpleSplit(str(text or ""), font, size, max_width) or [""]

    def draw_paragraph(text, y, font="Helvetica", size=10, leading=5 * mm):
        for line in wrap(text, font, size, width - 2 * x_margin):
            if y < bottom:
                y = new_page()
            c.setFont(font, size)
            c.drawString(x_margin, y, line)
            y -= leading
        return y

    # En-tete de la facture
    c.setFont("Helvetica-Bold", 18)
    c.drawString(x_margin, y, "FACTURE")
    c.setFont("Helvetica", 10)
    c.drawRightString(total_x, y, f"N° {number}")
    y -= 8 * mm
    c.drawRightString(total_x, y, order["created_at"])
    y -= 5 * mm
    status_label = ORDER_STATUSES.get(order["status"], order["status"])
    c.drawRightString(total_x, y, f"Statut : {status_label}")
    y -= 7 * mm

    y = draw_paragraph(restaurant["name"], y, "Helvetica-Bold", 12)
    y = draw_paragraph(restaurant["address"], y)
    if restaurant["owner_name"]:
        y = draw_paragraph(f"Proprietaire : {restaurant['owner_name']}", y)
    y = draw_paragraph(f"Tel proprietaire : {restaurant['owner_phone']}", y)
    y -= 5 * mm

    if order["customer_name"] or order["customer_phone"]:
        y = draw_paragraph("Client", y, "Helvetica-Bold", 11)
        if order["customer_name"]:
            y = draw_paragraph(order["customer_name"], y)
        if order["customer_phone"]:
            y = draw_paragraph(f"Tel : {order['customer_phone']}", y)
        y -= 4 * mm

    if order["delivery_address"]:
        y = draw_paragraph("Adresse de livraison", y, "Helvetica-Bold", 11)
        y = draw_paragraph(order["delivery_address"], y)
        y -= 5 * mm

    def draw_table_header(y):
        c.setFont("Helvetica-Bold", 11)
        c.drawString(name_x, y, "Plat")
        c.drawRightString(qty_x, y, "Qte")
        c.drawRightString(unit_x, y, "P.U.")
        c.drawRightString(total_x, y, "Total")
        y -= 3 * mm
        c.line(x_margin, y, total_x, y)
        return y - 6 * mm

    y = draw_table_header(y)
    leading = 5 * mm
    for it in items:
        name_lines = wrap(it["name"], "Helvetica", 10, name_width)
        details = order_item_details(it)
        detail_lines = wrap(details, "Helvetica-Oblique", 8, name_width) if details else []
        if y - leading < bottom:
            y = new_page()
            y = draw_table_header(y)
        unit = order_item_unit(it, currency)
        c.setFont("Helvetica", 10)
        c.drawString(name_x, y, name_lines[0])
        c.drawRightString(qty_x, y, str(it["quantity"]))
        c.drawRightString(unit_x, y, fmt_amount(unit, currency))
        c.drawRightString(total_x, y, fmt_amount(unit * it["quantity"], currency))
        y -= leading
        for extra in name_lines[1:]:
            if y < bottom:
                y = new_page()
                y = draw_table_header(y)
                c.setFont("Helvetica", 10)
            c.drawString(name_x, y, extra)
            y -= leading
        for detail in detail_lines:
            if y < bottom:
                y = new_page()
                y = draw_table_header(y)
            c.setFont("Helvetica-Oblique", 8)
            c.drawString(name_x + 4 * mm, y, detail)
            y -= leading - 1 * mm

    if y < bottom + 12 * mm:
        y = new_page()
    y -= 2 * mm
    c.line(x_margin, y, total_x, y)
    y -= 8 * mm
    c.setFont("Helvetica-Bold", 13)
    c.drawRightString(unit_x, y, "TOTAL")
    c.drawRightString(total_x, y, fmt_amount(order_total_amount(order), currency))
    y -= 10 * mm
    draw_paragraph(
        "Paiement a regler directement aupres du restaurant (aucun paiement en ligne).",
        y,
        "Helvetica-Oblique",
        9,
    )

    c.showPage()
    c.save()
    return buffer.getvalue()


def get_order_details(order_id):
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None:
        return None
    restaurant = db.execute(
        "SELECT * FROM restaurants WHERE id = ?", (order["restaurant_id"],)
    ).fetchone()
    items = db.execute(
        "SELECT * FROM order_items WHERE order_id = ? ORDER BY id", (order_id,)
    ).fetchall()
    notification = db.execute(
        "SELECT * FROM notifications WHERE order_id = ? ORDER BY id DESC LIMIT 1",
        (order_id,),
    ).fetchone()
    return {
        "order": order,
        "restaurant": restaurant,
        "items": items,
        "notification": notification,
        "invoice_number": invoice_number(order),
        "order_currency": order_currency(order),
        "order_total": fmt_amount(order_total_amount(order), order_currency(order)),
    }


def order_access_allowed(details):
    user = current_user()
    if user is None:
        return False
    if user["role"] == ROLE_ADMIN:
        return False
    if details["order"]["customer_user_id"] == user["id"]:
        return True
    if details["restaurant"]["owner_id"] == user["id"]:
        return True
    return False


# --- Notifications de commande au proprietaire ------------------------------
def restaurant_owner_user(db, restaurant):
    """Compte proprietaire du restaurant (ou None si restaurant sans compte)."""
    keys = restaurant.keys() if hasattr(restaurant, "keys") else ()
    owner_id = restaurant["owner_id"] if "owner_id" in keys else None
    if not owner_id:
        return None
    return db.execute(
        "SELECT * FROM users WHERE id = ? AND role = 'owner'", (owner_id,)
    ).fetchone()


def owner_whatsapp_number(owner, restaurant):
    """Numero WhatsApp du proprietaire (compte d'abord, sinon restaurant)."""
    keys = owner.keys() if owner is not None and hasattr(owner, "keys") else ()
    if owner is not None and "phone" in keys and owner["phone"]:
        return owner["phone"]
    r_keys = restaurant.keys() if hasattr(restaurant, "keys") else ()
    if "owner_phone" in r_keys and restaurant["owner_phone"]:
        return restaurant["owner_phone"]
    return ""


def new_order_template_params(restaurant, order, link):
    """Parametres du modele Utility `nouvelle_commande` (aucune donnee client)."""
    return whatsapp_template_params(
        "new_order",
        restaurant=restaurant["name"],
        order=invoice_number(order),
        total=fmt_amount(order_total_amount(order), order_currency(order)),
        link=link,
    )


def send_whatsapp_template(provider, to, template_name, params):
    """Envoie un modele ; retourne (provider_message_id, error_code, error_text)."""
    try:
        message_id = provider.send_template(
            to, template_name, WHATSAPP_TEMPLATE_LANG, params
        )
        return message_id, None, None
    except messaging.MessageProviderError as exc:
        return None, exc.code, str(exc)
    except Exception:
        return None, None, "Échec d'envoi WhatsApp."


def notify_owner(db, order, restaurant, items):
    """Enregistre la notification de facture (journal interne).

    L'envoi effectif (Web Push puis WhatsApp) est planifie dans la file
    `notification_deliveries` apres validation de la commande. Le message
    stocke dans `notifications` reste la facture interne ; le modele WhatsApp
    ne contient aucune donnee personnelle du client.
    """
    message = build_invoice_text(restaurant, order, items)
    # Le PDF est joignable via le jeton de FACTURE (distinct du suivi livreur) :
    # on le cree si besoin et on ajoute son lien au message du proprietaire.
    token = order["invoice_token"]
    if not token or not invoice_link_valid(order):
        token = issue_invoice_token(db, order["id"])
    message += f"\nFacture PDF : {public_url('invoice_pdf_public', token=token)}"

    owner = restaurant_owner_user(db, restaurant)
    recipient = owner_whatsapp_number(owner, restaurant)
    channel = "whatsapp"
    status = "pending"
    error_code = None
    error_message = None
    if owner is None or not owner["whatsapp_opt_in"]:
        status = "skipped"
    elif not recipient:
        status = "failed"
        error_code = "missing_number"
        error_message = "Numéro WhatsApp manquant."
        app.logger.warning("[notify_owner] Notification non envoyée : numéro manquant.")

    db.execute(
        """INSERT INTO notifications
               (order_id, recipient_phone, channel, message, status,
                provider_message_id, error_code, error_message, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            order["id"],
            recipient,
            channel,
            message,
            status,
            None,
            error_code,
            error_message,
            now_iso(),
        ),
    )


# --- File d'envoi fiable (notification_deliveries) --------------------------
def _delivery_dedupe_key(kind, channel, order_id=None, subscription_id=None,
                         period_end=None):
    """Cle d'idempotence : (reference, canal, type)."""
    if order_id is not None:
        return f"{kind}:order:{order_id}:{channel}"
    if kind == "subscription_reminder":
        return (
            f"subscription_reminder:sub:{subscription_id or 0}:"
            f"{period_end or ''}:{channel}"
        )
    return f"{kind}:sub:{subscription_id or 0}:{channel}"


def find_delivery(db, *, kind, channel, order_id=None, subscription_id=None,
                  period_end=None):
    key = _delivery_dedupe_key(
        kind, channel, order_id=order_id, subscription_id=subscription_id,
        period_end=period_end,
    )
    return db.execute(
        "SELECT * FROM notification_deliveries WHERE dedupe_key = ?", (key,)
    ).fetchone()


def create_delivery(db, *, owner_id, kind, channel, order_id=None,
                    subscription_id=None, period_end=None, status="scheduled",
                    skip_reason=None, scheduled_at=None, error_code=None,
                    error_message=None, reset=False):
    """Insere une livraison si la cle d'idempotence n'existe pas deja."""
    key = _delivery_dedupe_key(
        kind, channel, order_id=order_id, subscription_id=subscription_id,
        period_end=period_end,
    )
    now = now_iso()
    db.execute(
        """INSERT OR IGNORE INTO notification_deliveries
               (owner_id, kind, channel, order_id, subscription_id, status,
                skip_reason, scheduled_at, attempts, error_code, error_message,
                dedupe_key, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)""",
        (
            owner_id, kind, channel, order_id, subscription_id, status,
            skip_reason, scheduled_at or now, error_code, error_message,
            key, now, now,
        ),
    )
    row = db.execute(
        "SELECT * FROM notification_deliveries WHERE dedupe_key = ?", (key,)
    ).fetchone()
    if reset and row is not None:
        db.execute(
            """UPDATE notification_deliveries
               SET status = ?, skip_reason = ?, scheduled_at = ?,
                   sent_at = NULL, delivered_at = NULL, read_at = NULL,
                   acknowledged_at = NULL, provider_message_id = NULL,
                   error_code = ?, error_message = ?, updated_at = ?
               WHERE id = ?""",
            (
                status, skip_reason, scheduled_at or now, error_code,
                error_message, now, row["id"],
            ),
        )
        row = db.execute(
            "SELECT * FROM notification_deliveries WHERE id = ?", (row["id"],)
        ).fetchone()
    return row


def active_push_subscriptions(db, owner_id):
    """Appareils push actifs d'un proprietaire (plus recents d'abord)."""
    return db.execute(
        """SELECT * FROM push_subscriptions
           WHERE user_id = ? AND active = 1
           ORDER BY created_at DESC, id DESC""",
        (owner_id,),
    ).fetchall()


def has_active_push_device(db, owner_id):
    return bool(active_push_subscriptions(db, owner_id))


def _month_start_iso(now=None):
    d = (now or now_utc()).date()
    start = d.replace(day=1)
    return start.strftime("%Y-%m-%d 00:00:00")


def whatsapp_monthly_usage(db, owner_id, now=None):
    """Nombre de livraisons WhatsApp du mois (hors rappels), quota consommé."""
    start = _month_start_iso(now)
    row = db.execute(
        """SELECT COUNT(*) AS n FROM notification_deliveries
           WHERE owner_id = ? AND channel = 'whatsapp'
             AND kind != 'subscription_reminder'
             AND status IN ('scheduled', 'sending', 'sent', 'delivered', 'read')
             AND created_at >= ?""",
        (owner_id, start),
    ).fetchone()
    return int(row["n"] or 0)


def whatsapp_quota_for_owner(db, owner_id):
    """Quota mensuel WhatsApp du propriétaire (None = illimité)."""
    sub = db.execute(
        "SELECT plan_code FROM subscriptions WHERE owner_id = ?",
        (owner_id,),
    ).fetchone()
    if sub is None:
        return None
    plan = db.execute(
        "SELECT whatsapp_monthly_quota FROM plans WHERE code = ?",
        (sub["plan_code"],),
    ).fetchone()
    if plan is None:
        return None
    quota = plan["whatsapp_monthly_quota"]
    if quota is None or str(quota).strip() == "":
        return None
    try:
        quota = int(quota)
    except (TypeError, ValueError):
        return None
    return quota if quota >= 0 else None


def whatsapp_quota_reached(db, owner_id):
    quota = whatsapp_quota_for_owner(db, owner_id)
    if quota is None:
        return False, None, whatsapp_monthly_usage(db, owner_id)
    used = whatsapp_monthly_usage(db, owner_id)
    return used >= quota, quota, used


def schedule_order_notifications(db, order, restaurant):
    """Planifie les livraisons d'une nouvelle commande (idempotent).

    - Web Push immediat si le proprietaire a au moins un appareil actif.
    - Sinon WhatsApp immediat si consentement et fournisseur configure.
    - Si push actif + consentement : WhatsApp programme a maintenant +
      `escalation_delay_minutes` (annule si la commande est vue avant).
    - Sans consentement : aucun WhatsApp (`skipped` / `no_consent`).
    """
    owner = restaurant_owner_user(db, restaurant)
    if owner is None:
        return []
    owner_id = owner["id"]
    order_id = order["id"]
    now = now_iso()
    settings = get_admin_settings(db)
    try:
        delay = int(settings.get("escalation_delay_minutes", 3) or 0)
    except (TypeError, ValueError):
        delay = 3
    push_active = has_active_push_device(db, owner_id)
    rows = []

    rows.append(create_delivery(
        db, owner_id=owner_id, kind="new_order", channel="push",
        order_id=order_id,
        status="scheduled" if push_active else "skipped",
        skip_reason=None if push_active else "no_push_device",
        scheduled_at=now,
    ))

    recipient = owner_whatsapp_number(owner, restaurant)
    provider_configured = False
    try:
        provider_configured = bool(get_message_provider().is_configured)
    except Exception:
        provider_configured = False
    if not owner["whatsapp_opt_in"]:
        rows.append(create_delivery(
            db, owner_id=owner_id, kind="new_order", channel="whatsapp",
            order_id=order_id, status="skipped", skip_reason="no_consent",
            scheduled_at=now,
        ))
    elif not recipient:
        rows.append(create_delivery(
            db, owner_id=owner_id, kind="new_order", channel="whatsapp",
            order_id=order_id, status="failed", error_code="missing_number",
            error_message="Numéro WhatsApp manquant.", scheduled_at=now,
        ))
    elif not provider_configured:
        rows.append(create_delivery(
            db, owner_id=owner_id, kind="new_order", channel="whatsapp",
            order_id=order_id, status="skipped",
            skip_reason="provider_not_configured", scheduled_at=now,
        ))
    else:
        quota_hit, _quota, _used = whatsapp_quota_reached(db, owner_id)
        if quota_hit:
            rows.append(create_delivery(
                db, owner_id=owner_id, kind="new_order", channel="whatsapp",
                order_id=order_id, status="skipped",
                skip_reason="quota_reached", scheduled_at=now,
            ))
        else:
            scheduled_at = now_iso_after(delay) if push_active else now
            rows.append(create_delivery(
                db, owner_id=owner_id, kind="new_order", channel="whatsapp",
                order_id=order_id, status="scheduled", scheduled_at=scheduled_at,
            ))
    return rows


def _deliver_whatsapp_delivery(db, row):
    """Envoie une livraison WhatsApp depuis la file (sans lever d'exception)."""
    provider = get_message_provider()
    if not provider.is_configured:
        return {
            "status": "failed",
            "error_code": "not_configured",
            "error_message": "WhatsApp Cloud API n'est pas configuré.",
        }
    kind = row["kind"]
    template = WHATSAPP_TEMPLATE_NEW_ORDER
    params = []
    to = ""
    if kind == "new_order":
        order = db.execute(
            "SELECT * FROM orders WHERE id = ?", (row["order_id"],)
        ).fetchone()
        if order is None:
            return {
                "status": "failed", "error_code": "order_missing",
                "error_message": "Commande introuvable.",
            }
        restaurant = db.execute(
            "SELECT * FROM restaurants WHERE id = ?", (order["restaurant_id"],)
        ).fetchone()
        owner = db.execute(
            "SELECT * FROM users WHERE id = ?", (row["owner_id"],)
        ).fetchone()
        if restaurant is None or owner is None:
            return {
                "status": "failed", "error_code": "owner_missing",
                "error_message": "Propriétaire ou restaurant introuvable.",
            }
        to = owner_whatsapp_number(owner, restaurant)
        template = WHATSAPP_TEMPLATE_NEW_ORDER
        params = new_order_template_params(
            restaurant, order, public_url("invoice", order_id=order["id"])
        )
    elif kind == "delivery_link":
        order = db.execute(
            "SELECT * FROM orders WHERE id = ?", (row["order_id"],)
        ).fetchone()
        if order is None or not order["delivery_token"]:
            return {
                "status": "failed", "error_code": "missing_link",
                "error_message": "Lien de suivi introuvable.",
            }
        to = order["courier_phone"] or ""
        template = WHATSAPP_TEMPLATE_DELIVERY_LINK
        params = whatsapp_template_params(
            "delivery_link",
            order=invoice_number(order),
            link=public_track_url(order["delivery_token"]),
        )
    elif kind == "subscription_reminder":
        owner = db.execute(
            "SELECT * FROM users WHERE id = ?", (row["owner_id"],)
        ).fetchone()
        if owner is None:
            return {
                "status": "failed", "error_code": "owner_missing",
                "error_message": "Propriétaire introuvable.",
            }
        resto = db.execute(
            "SELECT name, owner_phone FROM restaurants "
            "WHERE owner_id = ? ORDER BY id LIMIT 1",
            (row["owner_id"],),
        ).fetchone()
        sub = db.execute(
            "SELECT * FROM subscriptions WHERE id = ?", (row["subscription_id"],)
        ).fetchone()
        to = (owner["phone"] or (resto["owner_phone"] if resto else "") or "")
        plan_name = "Standard"
        due_date = "—"
        if sub is not None:
            due_date = sub["current_period_end"] or "—"
            plan = db.execute(
                "SELECT name FROM plans WHERE code = ?", (sub["plan_code"],)
            ).fetchone()
            if plan is not None:
                plan_name = plan["name"]
        template = WHATSAPP_TEMPLATE_SUBSCRIPTION_REMINDER
        params = whatsapp_template_params(
            "subscription_reminder",
            restaurant=(resto["name"] if resto else (owner["name"] or "Lushi Foods")),
            due_date=due_date,
            plan=plan_name,
        )
    else:
        return {
            "status": "failed", "error_code": "unknown_kind",
            "error_message": "Type de notification inconnu.",
        }
    if not to:
        return {
            "status": "failed", "error_code": "missing_number",
            "error_message": "Numéro WhatsApp manquant.",
        }
    message_id, error_code, error_message = send_whatsapp_template(
        provider, to, template, params
    )
    if error_message:
        return {
            "status": "failed",
            "error_code": error_code,
            "error_message": error_message,
        }
    return {
        "status": "sent",
        "provider_message_id": message_id,
    }


def push_configured():
    return bool(VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY and VAPID_SUBJECT)


def _vapid_private_key():
    """Charge la clé privée VAPID (PEM ou base64url brute)."""
    raw = VAPID_PRIVATE_KEY
    if not raw:
        return None
    if "BEGIN" in raw:
        return raw
    # py_vapid accepte une clé base64url brute via Vapid.from_string
    try:
        from py_vapid import Vapid
        return Vapid.from_string(raw)
    except Exception:
        return raw


def _push_claims():
    return {"sub": VAPID_SUBJECT}


def build_order_push_payload(order, restaurant):
    """Contenu push minimal (aucune donnée personnelle client)."""
    keys = order.keys() if hasattr(order, "keys") else ()
    total_amount = order["total_amount"] if "total_amount" in keys else None
    if total_amount is None:
        total_amount = order["total_cents"]
    total = fmt_amount(total_amount, order_currency(order))
    resto_name = messaging.clean_template_param(restaurant["name"], max_length=60)
    return {
        "title": "Nouvelle commande",
        "body": f"Nouvelle commande · {resto_name} · {total}",
        "tag": f"order-{order['id']}",
        "url": f"/orders/{order['id']}/invoice",
        "order_id": order["id"],
    }


def _push_subscription_info(row):
    return {
        "endpoint": row["endpoint"],
        "keys": {"p256dh": row["p256dh"], "auth": row["auth"]},
    }


def send_web_push(subscription_row, payload):
    """Envoie un push. Retourne (ok, should_disable, error_code, error_message)."""
    if not push_configured():
        return False, False, "not_configured", "Notifications push non configurées."
    endpoint = subscription_row["endpoint"] or ""
    if not endpoint.lower().startswith("https://"):
        return False, True, "invalid_endpoint", "Endpoint push invalide."
    try:
        from pywebpush import webpush, WebPushException
    except Exception:
        return False, False, "push_unavailable", "Module Web Push indisponible."
    try:
        webpush(
            subscription_info=_push_subscription_info(subscription_row),
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=_vapid_private_key(),
            vapid_claims=_push_claims(),
            timeout=10,
        )
        return True, False, None, None
    except WebPushException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (404, 410):
            return False, True, "gone", "Abonnement push expiré."
        return False, False, f"http_{status}" if status else "push_error", "Échec d'envoi push."
    except Exception:
        return False, False, "push_error", "Échec d'envoi push."


def _deliver_push_delivery(db, row):
    """Envoie le Web Push de nouvelle commande aux appareils actifs du propriétaire."""
    if row["kind"] != "new_order" or not row["order_id"]:
        return {"status": "skipped", "skip_reason": "unsupported"}
    order = db.execute("SELECT * FROM orders WHERE id = ?", (row["order_id"],)).fetchone()
    if order is None:
        return {"status": "failed", "error_code": "order_missing", "error_message": "Commande introuvable."}
    restaurant = db.execute(
        "SELECT * FROM restaurants WHERE id = ?", (order["restaurant_id"],)
    ).fetchone()
    if restaurant is None:
        return {"status": "failed", "error_code": "restaurant_missing", "error_message": "Restaurant introuvable."}
    subs = active_push_subscriptions(db, row["owner_id"])
    if not subs:
        return {"status": "skipped", "skip_reason": "no_push_device"}
    if not push_configured():
        return {"status": "skipped", "skip_reason": "push_not_configured"}
    payload = build_order_push_payload(order, restaurant)
    any_sent = False
    last_error = None
    last_code = None
    now = now_iso()
    for sub in subs:
        ok, should_disable, code, message = send_web_push(sub, payload)
        if ok:
            any_sent = True
            db.execute(
                """UPDATE push_subscriptions
                   SET last_success_at = ?, failure_count = 0, active = 1
                   WHERE id = ?""",
                (now, sub["id"]),
            )
        elif should_disable:
            db.execute(
                "UPDATE push_subscriptions SET active = 0, failure_count = failure_count + 1 WHERE id = ?",
                (sub["id"],),
            )
        else:
            last_error = message
            last_code = code
            # Retry limité : on désactive après 5 échecs non-410.
            db.execute(
                """UPDATE push_subscriptions
                   SET failure_count = failure_count + 1,
                       active = CASE WHEN failure_count + 1 >= 5 THEN 0 ELSE active END
                   WHERE id = ?""",
                (sub["id"],),
            )
    db.commit()
    if any_sent:
        return {"status": "sent"}
    return {
        "status": "failed",
        "error_code": last_code or "push_error",
        "error_message": last_error or "Aucun appareil push n'a pu être notifié.",
    }


def _deliver_claimed(db, row):
    if row["channel"] == "whatsapp":
        return _deliver_whatsapp_delivery(db, row)
    if row["channel"] == "push":
        return _deliver_push_delivery(db, row)
    return {
        "status": "failed", "error_code": "unknown_channel",
        "error_message": "Canal de notification inconnu.",
    }


def _finish_delivery(db, row, outcome):
    now = now_iso()
    status = outcome.get("status") or "failed"
    sent_at = now if status == "sent" else None
    provider_message_id = outcome.get("provider_message_id")
    db.execute(
        """UPDATE notification_deliveries
           SET status = ?, skip_reason = COALESCE(?, skip_reason),
               sent_at = COALESCE(?, sent_at),
               provider_message_id = COALESCE(?, provider_message_id),
               error_code = ?, error_message = ?, updated_at = ?
           WHERE id = ?""",
        (
            status, outcome.get("skip_reason"), sent_at, provider_message_id,
            outcome.get("error_code"), outcome.get("error_message"), now,
            row["id"],
        ),
    )
    # Reflet dans l'ancienne table `notifications` (nouvelle commande WhatsApp).
    if (
        row["kind"] == "new_order"
        and row["channel"] == "whatsapp"
        and row["order_id"]
    ):
        if status == "sent":
            db.execute(
                """UPDATE notifications
                   SET status = 'sent', provider_message_id = ?,
                       error_code = NULL, error_message = NULL
                   WHERE order_id = ? AND channel = 'whatsapp'""",
                (provider_message_id, row["order_id"]),
            )
        elif status == "failed":
            db.execute(
                """UPDATE notifications
                   SET status = 'failed', error_code = ?, error_message = ?
                   WHERE order_id = ? AND channel = 'whatsapp'""",
                (
                    outcome.get("error_code"), outcome.get("error_message"),
                    row["order_id"],
                ),
            )
    db.commit()


def _claim_due_deliveries(db, limit=20, now=None):
    """Reserve atomiquement les livraisons dues (statut `sending`)."""
    now = now or now_iso()
    if database.is_postgres():
        rows = db.execute(
            """SELECT * FROM notification_deliveries
               WHERE status = 'scheduled' AND scheduled_at <= ?
               ORDER BY scheduled_at ASC, id ASC
               LIMIT ? FOR UPDATE SKIP LOCKED""",
            (now, limit),
        ).fetchall()
        ids = []
        for row in rows:
            cur = db.execute(
                """UPDATE notification_deliveries
                   SET status = 'sending', attempts = attempts + 1, updated_at = ?
                   WHERE id = ? AND status = 'scheduled'""",
                (now, row["id"]),
            )
            if cur.rowcount:
                ids.append(row["id"])
        db.commit()
        return [
            db.execute(
                "SELECT * FROM notification_deliveries WHERE id = ?", (i,)
            ).fetchone()
            for i in ids
        ]
    # SQLite : verrou d'ecriture simple le temps de reserver le lot.
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        rows = db.execute(
            """SELECT * FROM notification_deliveries
               WHERE status = 'scheduled' AND scheduled_at <= ?
               ORDER BY scheduled_at ASC, id ASC LIMIT ?""",
            (now, limit),
        ).fetchall()
        ids = []
        for row in rows:
            cur = db.execute(
                """UPDATE notification_deliveries
                   SET status = 'sending', attempts = attempts + 1, updated_at = ?
                   WHERE id = ? AND status = 'scheduled'""",
                (now, row["id"]),
            )
            if cur.rowcount:
                ids.append(row["id"])
        db.commit()
    except Exception:
        db.rollback()
        raise
    return [
        db.execute(
            "SELECT * FROM notification_deliveries WHERE id = ?", (i,)
        ).fetchone()
        for i in ids
    ]


def process_due_deliveries(db, limit=20, now=None):
    """Traite les livraisons dues ; retourne le nombre de lignes traitees."""
    claimed = _claim_due_deliveries(db, limit=limit, now=now)
    done = 0
    for row in claimed:
        try:
            outcome = _deliver_claimed(db, row)
        except Exception as exc:  # ne jamais bloquer la file
            app.logger.warning(
                "Notification #%s : echec inattendu (%s)", row["id"], exc
            )
            outcome = {
                "status": "failed", "error_code": "unexpected_error",
                "error_message": "Échec d'envoi de la notification.",
            }
        _finish_delivery(db, row, outcome)
        done += 1
    return done


def _dispatch_notifications_in_new_context():
    with app.app_context():
        try:
            process_due_deliveries(get_db())
        except Exception as exc:  # pragma: no cover - journalisation seulement
            app.logger.warning("Envoi notifications (thread) ignore : %s", exc)


def kick_notifications_dispatch(db=None):
    """Lance le traitement des envois dus sans bloquer la requete.

    En mode test (ou NOTIFICATIONS_INLINE=1), le traitement est synchrone pour
    des assertions deterministes ; en production un thread court est utilise
    et le worker `flask notifications-worker` traite le reste.
    """
    if app.config.get("TESTING") or _env_flag("NOTIFICATIONS_INLINE"):
        process_due_deliveries(db if db is not None else get_db())
        return
    thread = threading.Thread(
        target=_dispatch_notifications_in_new_context,
        name="notifications-dispatch",
        daemon=True,
    )
    thread.start()


def acknowledge_order(db, order_id, owner_id=None):
    """Marque une commande comme vue et arrete l'escalade WhatsApp en attente."""
    row = db.execute(
        """SELECT o.id, r.owner_id FROM orders o
           JOIN restaurants r ON r.id = o.restaurant_id WHERE o.id = ?""",
        (order_id,),
    ).fetchone()
    if row is None:
        return False
    if owner_id is not None and row["owner_id"] != owner_id:
        return False
    now = now_iso()
    db.execute(
        """UPDATE notification_deliveries
           SET status = 'cancelled', skip_reason = 'acknowledged',
               acknowledged_at = ?, updated_at = ?
           WHERE order_id = ? AND status = 'scheduled'""",
        (now, now, order_id),
    )
    db.execute(
        """UPDATE notification_deliveries
           SET acknowledged_at = COALESCE(acknowledged_at, ?), updated_at = ?
           WHERE order_id = ? AND acknowledged_at IS NULL""",
        (now, now, order_id),
    )
    db.execute(
        "UPDATE notifications SET read_at = COALESCE(read_at, ?) WHERE order_id = ?",
        (now, order_id),
    )
    db.execute(
        """UPDATE notifications SET status = 'cancelled'
           WHERE order_id = ? AND channel = 'whatsapp' AND status = 'pending'
             AND EXISTS (
                 SELECT 1 FROM notification_deliveries d
                 WHERE d.order_id = ? AND d.channel = 'whatsapp'
                   AND d.kind = 'new_order' AND d.status = 'cancelled'
             )""",
        (order_id, order_id),
    )
    db.commit()
    return True


# --- Abonnement : Airtel Money (manuel ou API USSD push) --------------------
@app.route("/billing/portal")
@role_required(ROLE_OWNER)
def billing_portal():
    """Ancien portail de facturation : renvoie vers la page d'abonnement."""
    return redirect(url_for("subscribe"))


@app.route("/subscribe", methods=["GET", "POST"])
def subscribe():
    """Abonnement proprietaire : formules, paiement Airtel Money, suivi."""
    user = current_user()
    db = get_db()
    if request.method == "POST":
        if user is None:
            flash("Veuillez vous connecter.", "error")
            return redirect(url_for("login", next=request.path))
        if user["role"] == ROLE_ADMIN:
            abort(403)
        if user["role"] != ROLE_OWNER:
            flash("Seuls les propriétaires de restaurant peuvent s'abonner.", "error")
            return redirect(url_for("subscribe"))
        action = request.form.get("action", "").strip()
        expire_stale_payments(db, owner_id=user["id"])

        if action == "choose_plan":
            active_pending = active_pending_payment(user, db)
            if active_pending is not None:
                db.rollback()
                flash(
                    "Un paiement est déjà en attente : attendez sa confirmation, "
                    "réessayez ou passez en paiement manuel avant de changer de formule.",
                    "error",
                )
                return redirect(url_for("subscribe", payment=active_pending["id"]))
            plan_code = request.form.get("plan_code", "").strip().lower()
            sub_before = get_subscription(user, db)
            old_code = (sub_before["plan_code"] if sub_before else "standard") or "standard"
            was_active = has_active_subscription(user, db=db)
            try:
                plan = select_plan_for_owner(user, plan_code, db)
            except ValueError as exc:
                db.rollback()
                flash(str(exc), "error")
                return redirect(url_for("subscribe"))
            db.commit()
            if was_active and plan["code"] != old_code:
                if old_code == "standard" and plan["code"] == "business":
                    flash(
                        f"Passage à {plan['name']} : le paiement ({plan_price_usd(plan)} USD) "
                        "couvre une nouvelle période à partir de la date de paiement, "
                        "sans prorata de la période Standard restante. Récapitulatif ci-dessous.",
                        "success",
                    )
                else:
                    flash(
                        f"Passage à {plan['name']} enregistré : il s'appliquera au prochain "
                        "paiement, sans rien supprimer de votre période actuelle.",
                        "success",
                    )
            else:
                flash(f"Formule {plan['name']} sélectionnée.", "success")
            return redirect(url_for("subscribe"))

        if action == "switch_client":
            if owner_has_owner_data(user, db):
                flash(
                    "Impossible de passer en compte client : ce compte possède déjà un "
                    "restaurant ou des données propriétaire. Contactez Lushi Foods si besoin.",
                    "error",
                )
                return redirect(url_for("subscribe"))
            db.execute("UPDATE users SET role = ? WHERE id = ?", (ROLE_CLIENT, user["id"]))
            db.execute("DELETE FROM subscriptions WHERE owner_id = ?", (user["id"],))
            db.commit()
            flash("Votre compte est maintenant un compte client (gratuit).", "success")
            return redirect(url_for("index"))

        if action == "fallback_manual":
            payment_id = request.form.get("payment_id", "")
            payment = None
            if str(payment_id).isdigit():
                payment = db.execute(
                    "SELECT * FROM subscription_payments WHERE id = ? AND owner_id = ?",
                    (int(payment_id), user["id"]),
                ).fetchone()
            if payment is None:
                flash("Paiement introuvable.", "error")
                return redirect(url_for("subscribe"))
            allow_manual_fallback_payment(payment["id"], user["id"], db)
            plan_code = payment["plan_code"] or selected_plan_code(user, db)
            if get_plan(plan_code, db) is not None:
                try:
                    select_plan_for_owner(user, plan_code, db)
                except ValueError:
                    pass
            db.commit()
            flash(
                "Paiement manuel Airtel Money : suivez les instructions puis déclarez "
                "votre identifiant de transaction.",
                "success",
            )
            return redirect(url_for("subscribe", step="manual", plan_code=plan_code))

        if action == "pay_airtel":
            mode, fallback_msg = resolve_airtel_mode()
            plan_code = selected_plan_code(user, db)
            plan = get_plan(plan_code, db)
            if plan is None or not plan["active"]:
                flash("Formule invalide.", "error")
                return redirect(url_for("subscribe"))
            msisdn_raw = (
                request.form.get("msisdn") or request.form.get("phone") or ""
            ).strip()
            if mode == "manual":
                if msisdn_raw:
                    normalized = normalize_airtel_msisdn(msisdn_raw)
                    if not normalized:
                        flash(
                            "Numéro Airtel Money invalide. Utilisez le format international, "
                            "ex. +243 812 345 678.",
                            "error",
                        )
                        return redirect(url_for("subscribe"))
                    session["airtel_manual_msisdn"] = normalized
                if fallback_msg:
                    flash(fallback_msg, "error")
                return redirect(url_for("subscribe", step="manual", plan_code=plan["code"]))
            normalized = normalize_airtel_msisdn(msisdn_raw)
            if not normalized:
                flash(
                    "Indiquez un numéro Airtel Money valide (format E.164, ex. +243812345678).",
                    "error",
                )
                return redirect(url_for("subscribe"))
            if payment_rate_limit_reached(user, db):
                flash(
                    "Trop de tentatives de paiement. Réessayez dans une heure.",
                    "error",
                )
                return redirect(url_for("subscribe"))
            result = initiate_api_payment(
                user,
                plan,
                normalized,
                db=db,
                callback_url=public_url("airtel_webhook"),
            )
            if result["status"] == "pending_exists":
                db.rollback()
                existing = active_pending_payment(user, db)
                flash(result["error"], "error")
                if existing is not None:
                    return redirect(url_for("subscribe", payment=existing["id"]))
                return redirect(url_for("subscribe"))
            if result["status"] == "rate_limited":
                db.rollback()
                flash(result["error"], "error")
                return redirect(url_for("subscribe"))
            if result["fallback_manual"]:
                db.commit()
                session["airtel_manual_msisdn"] = normalized
                flash(
                    result["error"]
                    or fallback_msg
                    or "Paiement automatique indisponible : paiement manuel proposé.",
                    "error",
                )
                return redirect(url_for("subscribe", step="manual", plan_code=plan["code"]))
            if result["status"] == "error":
                db.rollback()
                flash(result["error"] or "Demande de paiement refusée.", "error")
                return redirect(url_for("subscribe"))
            if result["status"] == "failed":
                # Le paiement refuse (et son statut Airtel) doit rester en base
                # pour permettre « Reessayer » / « Payer manuellement ».
                db.commit()
                flash(result["error"] or "Demande de paiement refusée.", "error")
                if result.get("payment_id"):
                    return redirect(url_for("subscribe", payment=result["payment_id"]))
                return redirect(url_for("subscribe"))
            db.commit()
            if result["status"] == "confirmed":
                flash(
                    "Paiement Airtel Money confirmé. Bienvenue dans votre espace propriétaire !",
                    "success",
                )
                return redirect(url_for("owner_dashboard"))
            flash(
                "Demande envoyée. En attente de confirmation sur votre téléphone…",
                "success",
            )
            return redirect(url_for("subscribe", payment=result["payment_id"]))

        if action == "declare_saaspay":
            if not SAASPAY_ENABLED:
                flash("SaaS Pay n'est pas disponible pour le moment.", "error")
                return redirect(url_for("subscribe"))
            plan_code = selected_plan_code(user, db)
            plan = get_plan(plan_code, db)
            if plan is None or not plan["active"]:
                flash("Formule invalide.", "error")
                return redirect(url_for("subscribe"))
            payer_name = (request.form.get("payer_name") or "").strip()[:120]
            payer_phone = (request.form.get("payer_phone") or "").strip()[:40]
            txid = (request.form.get("saaspay_reference") or request.form.get("reference") or "").strip()[:120]
            paid_at_text = (request.form.get("paid_at") or "").strip()
            if not txid:
                flash("Indiquez la référence de transaction SaaS Pay.", "error")
                return redirect(url_for("subscribe", method="saaspay", plan_code=plan["code"]))
            paid_date = _as_date(paid_at_text) if paid_at_text else local_today()
            if paid_date is None:
                flash("Date de paiement invalide.", "error")
                return redirect(url_for("subscribe", method="saaspay", plan_code=plan["code"]))
            if paid_date > local_today():
                flash("La date de paiement ne peut pas être dans le futur.", "error")
                return redirect(url_for("subscribe", method="saaspay", plan_code=plan["code"]))
            if payment_rate_limit_reached(user, db):
                flash("Trop de tentatives de paiement. Réessayez dans une heure.", "error")
                return redirect(url_for("subscribe"))
            if db.execute(
                "SELECT 1 FROM subscription_payments WHERE provider_reference = ? LIMIT 1",
                (txid,),
            ).fetchone():
                flash("Cette référence de transaction a déjà été utilisée.", "error")
                return redirect(url_for("subscribe", method="saaspay", plan_code=plan["code"]))
            existing_pending = active_pending_payment(user, db)
            if existing_pending is not None:
                flash("Un paiement est déjà en attente pour cet abonnement.", "error")
                return redirect(url_for("subscribe", payment=existing_pending["id"]))
            currency = get_airtel_currency()
            amount_minor = expected_amount_minor(plan, currency)
            note = "SaaS Pay"
            if payer_name:
                note += f" - {payer_name}"
            if payer_phone:
                note += f" ({payer_phone})"
            try:
                record_payment(
                    owner=user,
                    amount=_minor_to_amount_value(amount_minor, currency),
                    currency=currency,
                    mode="mobile_money",
                    reference=txid,
                    paid_at=paid_date.isoformat(),
                    status="pending",
                    recorded_by="owner",
                    recorded_by_id=user["id"],
                    provider="saaspay",
                    provider_reference=txid,
                    provider_status="pending_confirmation",
                    msisdn=payer_phone or None,
                    airtel_mode=None,
                    requested_at=utcnow().isoformat(),
                    note=note,
                    plan=plan["code"],
                    db=db,
                )
                db.commit()
            except (ValueError, sqlite3.IntegrityError) as exc:
                db.rollback()
                flash(str(exc), "error")
                return redirect(url_for("subscribe", method="saaspay", plan_code=plan["code"]))
            flash("Merci ! Votre paiement SaaS Pay est en attente de confirmation par l'administrateur.", "success")
            return redirect(url_for("subscribe"))

        is_new_manual = action == "declare_manual" or (
            action == "declare_payment"
            and (
                request.form.get("mode", "").strip().lower() in ("manual", "api")
                or "transaction_id" in request.form
                or "msisdn" in request.form
                or "mode" not in request.form
            )
        )
        if is_new_manual:
            plan_code = selected_plan_code(user, db)
            plan = get_plan(plan_code, db)
            if plan is None or not plan["active"]:
                flash("Formule invalide.", "error")
                return redirect(url_for("subscribe"))
            msisdn_raw = (
                request.form.get("msisdn") or request.form.get("phone") or ""
            ).strip()
            msisdn = normalize_airtel_msisdn(msisdn_raw)
            txid = (
                request.form.get("transaction_id")
                or request.form.get("reference")
                or ""
            ).strip()[:120]
            paid_at_text = (request.form.get("paid_at") or "").strip()
            if not msisdn:
                flash(
                    "Numéro Airtel Money invalide. Utilisez le format international, "
                    "ex. +243 812 345 678.",
                    "error",
                )
                return redirect(url_for("subscribe", step="manual", plan_code=plan["code"]))
            if not txid:
                flash(
                    "Indiquez l'identifiant de transaction reçu par SMS après votre paiement.",
                    "error",
                )
                return redirect(url_for("subscribe", step="manual", plan_code=plan["code"]))
            paid_date = _as_date(paid_at_text) if paid_at_text else local_today()
            if paid_date is None:
                flash("Date de paiement invalide.", "error")
                return redirect(url_for("subscribe", step="manual", plan_code=plan["code"]))
            if paid_date > local_today():
                flash("La date de paiement ne peut pas être dans le futur.", "error")
                return redirect(url_for("subscribe", step="manual", plan_code=plan["code"]))
            if payment_rate_limit_reached(user, db):
                flash(
                    "Trop de tentatives de paiement. Réessayez dans une heure.",
                    "error",
                )
                return redirect(url_for("subscribe"))
            if db.execute(
                "SELECT 1 FROM subscription_payments WHERE provider_reference = ? LIMIT 1",
                (txid,),
            ).fetchone():
                flash(
                    "Cet identifiant de transaction Airtel Money a déjà été utilisé.",
                    "error",
                )
                return redirect(url_for("subscribe", step="manual", plan_code=plan["code"]))
            existing_pending = active_pending_payment(user, db)
            if existing_pending is not None:
                flash(
                    "Un paiement est déjà en attente pour cet abonnement.",
                    "error",
                )
                return redirect(url_for("subscribe", payment=existing_pending["id"]))
            currency = get_airtel_currency()
            amount_minor = expected_amount_minor(plan, currency)
            try:
                record_payment(
                    owner=user,
                    amount=_minor_to_amount_value(amount_minor, currency),
                    currency=currency,
                    mode="mobile_money",
                    reference=txid,
                    paid_at=paid_date.isoformat(),
                    periods=1,
                    status="pending",
                    recorded_by="owner",
                    recorded_by_id=user["id"],
                    plan=plan["code"],
                    db=db,
                    provider="airtel_money",
                    provider_reference=txid,
                    provider_status="PENDING",
                    msisdn=msisdn,
                    airtel_mode="manual",
                    requested_at=now_iso(),
                    expires_at=None,
                )
                db.commit()
            except (ValueError, sqlite3.IntegrityError) as exc:
                db.rollback()
                message = str(exc)
                if "provider_reference" in message or "UNIQUE" in message.upper():
                    message = "Cet identifiant de transaction Airtel Money a déjà été utilisé."
                flash(message, "error")
                return redirect(url_for("subscribe", step="manual", plan_code=plan["code"]))
            session.pop("airtel_manual_msisdn", None)
            flash(
                "Paiement en attente de confirmation. L'administrateur Lushi Foods va "
                "vérifier votre paiement Airtel Money.",
                "success",
            )
            return redirect(url_for("subscribe"))

        if action == "declare_payment":
            # Compatibilite avec l'ancien formulaire de declaration directe.
            amount = request.form.get("amount", "").strip()
            currency = request.form.get("currency", "USD").strip().upper()
            mode = request.form.get("mode", "mobile_money").strip()
            reference = request.form.get("reference", "").strip()[:120]
            paid_at = request.form.get("paid_at", "").strip() or None
            if not amount:
                flash("Indiquez le montant payé.", "error")
                return redirect(url_for("subscribe"))
            try:
                record_payment(
                    owner=user,
                    amount=amount,
                    currency=currency,
                    mode=mode,
                    reference=reference or None,
                    paid_at=paid_at,
                    periods=1,
                    status="pending",
                    recorded_by="owner",
                    recorded_by_id=user["id"],
                    db=db,
                )
                db.commit()
            except (ValueError, sqlite3.IntegrityError) as exc:
                db.rollback()
                flash(str(exc), "error")
                return redirect(url_for("subscribe"))
            flash(
                "Merci ! Votre paiement est en attente de confirmation par l'administrateur.",
                "success",
            )
            return redirect(url_for("subscribe"))

        flash("Action inconnue.", "error")
        return redirect(url_for("subscribe"))

    # --- GET ---------------------------------------------------------------
    plans = get_plans(db, active_only=True)
    settings = get_admin_settings(db)
    airtel_mode, airtel_mode_message = resolve_airtel_mode()
    airtel_currency = get_airtel_currency()

    if user is None:
        return render_template(
            "subscribe.html",
            plans=plans,
            settings=settings,
            subscription=None,
            plan=None,
            state=None,
            pending_payments=[],
            last_payments=[],
            my_restaurants=[],
            block_date=None,
            today=local_today(),
            airtel_mode=airtel_mode,
            airtel_mode_message=airtel_mode_message,
            airtel_currency=airtel_currency,
            selected_plan=None,
            selected_code=None,
            amount_minor=0,
            amount_display="",
            focus_payment=None,
            manual_step=False,
            can_switch_client=False,
            active_subscription=False,
            pending_plan=None,
        )

    if user["role"] == ROLE_CLIENT:
        flash("Votre compte client est gratuit : aucun abonnement n'est nécessaire.", "success")
        return redirect(url_for("index"))
    if user["role"] == ROLE_ADMIN:
        abort(403)
    if user["role"] != ROLE_OWNER:
        return redirect(url_for("index"))

    expire_stale_payments(db, owner_id=user["id"])
    requested_plan = (request.args.get("plan") or "").strip().lower()
    if requested_plan in ("standard", "business") and active_pending_payment(user, db) is None:
        if get_plan(requested_plan, db) is not None and selected_plan_code(user, db) != requested_plan:
            try:
                select_plan_for_owner(user, requested_plan, db)
                db.commit()
                flash(
                    f"Formule {get_plan(requested_plan, db)['name']} sélectionnée.",
                    "success",
                )
            except ValueError:
                db.rollback()
        return redirect(url_for("subscribe"))

    subscription = ensure_subscription(user, db)
    if subscription["pending_plan_code"]:
        plan_for_pending = get_plan(subscription["pending_plan_code"], db)
        if plan_for_pending is None:
            db.execute(
                "UPDATE subscriptions SET pending_plan_code = NULL WHERE owner_id = ?",
                (user["id"],),
            )
            db.commit()
            subscription = get_subscription(user, db)

    focus_payment = None
    payment_arg = (request.args.get("payment") or "").strip()
    if payment_arg.isdigit():
        focus_payment = db.execute(
            "SELECT * FROM subscription_payments WHERE id = ? AND owner_id = ?",
            (int(payment_arg), user["id"]),
        ).fetchone()
        if focus_payment is not None and focus_payment["status"] == "confirmed":
            flash(
                "Paiement Airtel Money confirmé. Bienvenue dans votre espace propriétaire !",
                "success",
            )
            return redirect(url_for("owner_dashboard"))
    if focus_payment is None:
        focus_payment = active_pending_payment(user, db)
    elif focus_payment["status"] == "pending":
        check_expired_single_payment(focus_payment, db)
        focus_payment = db.execute(
            "SELECT * FROM subscription_payments WHERE id = ?", (focus_payment["id"],)
        ).fetchone()

    selected_code = selected_plan_code(user, db)
    selected_plan = get_plan(selected_code, db)
    if selected_plan is None:
        selected_plan = get_plan("standard", db)
        selected_code = "standard"
    amount_minor = expected_amount_minor(selected_plan, airtel_currency) if selected_plan else 0
    amount_display = (
        fmt_amount(amount_minor, airtel_currency) if selected_plan else ""
    )
    pending_payments = db.execute(
        """SELECT * FROM subscription_payments
           WHERE owner_id = ? AND status = 'pending'
           ORDER BY id DESC""",
        (user["id"],),
    ).fetchall()
    last_payments = db.execute(
        """SELECT * FROM subscription_payments
           WHERE owner_id = ? AND status <> 'pending'
           ORDER BY paid_at DESC, id DESC LIMIT 10""",
        (user["id"],),
    ).fetchall()
    my_restaurants = db.execute(
        "SELECT * FROM restaurants WHERE owner_id = ? ORDER BY created_at, id",
        (user["id"],),
    ).fetchall()
    active_subscription = has_active_subscription(user, db=db)
    pending_plan = None
    if subscription["pending_plan_code"]:
        pending_plan = get_plan(subscription["pending_plan_code"], db)
    manual_step = (request.args.get("step") == "manual") and focus_payment is None
    manual_msisdn = session.pop("airtel_manual_msisdn", "") if manual_step else ""
    return render_template(
        "subscribe.html",
        plans=plans,
        settings=settings,
        subscription=subscription,
        plan=selected_plan,
        state=subscription_state(user["id"], db=db),
        pending_payments=pending_payments,
        last_payments=last_payments,
        my_restaurants=my_restaurants,
        block_date=days_until_block(subscription, db=db) if subscription else None,
        today=local_today(),
        airtel_mode=airtel_mode,
        airtel_mode_message=airtel_mode_message,
        airtel_currency=airtel_currency,
        selected_plan=selected_plan,
        selected_code=selected_code,
        amount_minor=amount_minor,
        amount_display=amount_display,
        focus_payment=focus_payment,
        manual_step=manual_step,
        manual_msisdn=manual_msisdn,
        can_switch_client=(
            (not active_subscription) and (not owner_has_owner_data(user, db))
        ),
        active_subscription=active_subscription,
        pending_plan=pending_plan,
        expires_in=_seconds_until(
            focus_payment["expires_at"] if focus_payment is not None else None, 0
        ),
    )


def check_expired_single_payment(payment, db=None):
    """Marque un paiement pending comme expire si son delai est depasse."""
    db = db or get_db()
    if payment is None or payment["status"] != "pending":
        return payment
    expires_at = payment["expires_at"]
    if expires_at and str(expires_at) <= now_iso():
        db.execute(
            """UPDATE subscription_payments
               SET status = 'expired',
                   provider_status = COALESCE(provider_status, 'EXPIRED'),
                   reviewed_at = COALESCE(reviewed_at, ?)
               WHERE id = ? AND status = 'pending'""",
            (now_iso(), payment["id"]),
        )
        db.commit()
        return db.execute(
            "SELECT * FROM subscription_payments WHERE id = ?", (payment["id"],)
        ).fetchone()
    return payment


@app.route("/subscribe/payment/<int:payment_id>/status")
def subscribe_payment_status(payment_id):
    """Statut JSON d'un paiement du proprietaire connecte (polling sans recharger)."""
    user = current_user()
    if user is None:
        return jsonify({"ok": False, "error": "Connexion requise."}), 401
    if user["role"] != ROLE_OWNER:
        if user["role"] == ROLE_ADMIN:
            abort(403)
        return jsonify({"ok": False, "error": "Accès refusé."}), 403
    db = get_db()
    expire_stale_payments(db, owner_id=user["id"])
    payment = db.execute(
        "SELECT * FROM subscription_payments WHERE id = ? AND owner_id = ?",
        (payment_id, user["id"]),
    ).fetchone()
    if payment is None:
        # Un proprietaire ne voit ni n'interroge les paiements des autres.
        return jsonify({"ok": False, "error": "Paiement introuvable."}), 404
    if payment["status"] == "pending":
        if payment["airtel_mode"] == "api":
            check_payment_status_with_provider(payment, db=db)
            db.commit()
        payment = check_expired_single_payment(
            db.execute(
                "SELECT * FROM subscription_payments WHERE id = ?", (payment_id,)
            ).fetchone(),
            db,
        )
    status = payment["status"]
    message = {
        "pending": "En attente de confirmation sur votre téléphone…",
        "confirmed": "Paiement confirmé ! Votre abonnement est actif.",
        "rejected": "Paiement refusé ou échoué.",
        "expired": "Délai dépassé : la demande de paiement a expiré.",
    }.get(status, status)
    payload = {
        "ok": True,
        "payment_id": payment["id"],
        "status": status,
        "status_label": PAYMENT_STATUS_LABELS.get(status, status),
        "message": message,
        "airtel_mode": payment["airtel_mode"],
        "expires_in": _seconds_until(payment["expires_at"], 0),
        "retry_allowed": status in ("rejected", "expired"),
        "manual_allowed": status in ("rejected", "expired"),
        "redirect_url": url_for("owner_dashboard") if status == "confirmed" else None,
    }
    return jsonify(payload)


@app.route("/webhooks/airtel", methods=["POST"])
def airtel_webhook():
    """Callback Airtel Money : signature verifiee + statut re-interroge serveur."""
    raw_body = request.get_data(cache=True)
    try:
        payload = json.loads(raw_body.decode("utf-8") or "{}")
    except Exception:
        return jsonify({"ok": False, "error": "JSON invalide."}), 400
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Charge utile invalide."}), 400
    status_code, body = process_airtel_webhook(
        dict(request.headers), raw_body, payload, db=get_db()
    )
    return jsonify(body), status_code
def query_restaurants(q=""):
    """Restaurants visibles publiquement (actifs et proprietaire a jour)."""
    db = get_db()
    base = """SELECT r.*,
                     (SELECT COUNT(*) FROM menu_items m WHERE m.restaurant_id = r.id) AS menu_count
              FROM restaurants r"""
    conditions = [
        "r.subscription_status = 'active'",
        "(r.subscription_until IS NULL OR r.subscription_until = '' "
        "OR substr(r.subscription_until, 1, 10) >= date('now'))",
        "(r.subscription_current_period_end IS NULL OR r.subscription_current_period_end = '' "
        "OR substr(r.subscription_current_period_end, 1, 10) >= date('now'))",
    ]
    params = []
    if q:
        like = f"%{q}%"
        conditions.append("(LOWER(r.name) LIKE LOWER(?) OR LOWER(r.address) LIKE LOWER(?))")
        params += [like, like]
    sql = base + " WHERE " + " AND ".join(conditions) + " ORDER BY r.created_at DESC, r.id DESC"
    rows = db.execute(sql, params).fetchall()
    # Un proprietaire bloque masque tous ses restaurants des listes/recherches.
    return [row for row in rows if not restaurant_owner_blocked(row, db)]


# --- Webhook WhatsApp Cloud API (Meta) -------------------------------------
def _whatsapp_webhook_signature_ok(raw_body, header):
    secret = (WHATSAPP_APP_SECRET or "").strip()
    if not secret or not header:
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(str(header), expected)


@app.route("/webhooks/whatsapp", methods=["GET", "POST"])
def whatsapp_webhook():
    """Webhook Meta WhatsApp : verification (GET) + statuts (POST)."""
    if request.method == "GET":
        mode = request.args.get("hub.mode")
        token = request.args.get("hub.verify_token")
        challenge = request.args.get("hub.challenge", "")
        expected = (WHATSAPP_VERIFY_TOKEN or "").strip()
        if mode == "subscribe" and expected and token and hmac.compare_digest(str(token), expected):
            return Response(challenge, status=200, mimetype="text/plain")
        return ("Forbidden", 403)

    # POST : signature obligatoire
    raw = request.get_data(cache=True) or b""
    if not (WHATSAPP_APP_SECRET or "").strip():
        return ("Webhook WhatsApp non configure.", 403)
    if not _whatsapp_webhook_signature_ok(raw, request.headers.get("X-Hub-Signature-256", "")):
        return ("Signature invalide.", 403)

    payload = request.get_json(silent=True) or {}
    db = get_db()
    now = now_iso()
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for status in value.get("statuses", []):
                msg_id = (status.get("id") or "").strip()
                st = (status.get("status") or "").strip().lower()
                if not msg_id or not st:
                    continue
                mapped = {
                    "sent": "sent",
                    "delivered": "delivered",
                    "read": "read",
                    "failed": "failed",
                }.get(st)
                if not mapped:
                    continue
                err_code = None
                err_msg = None
                errors = status.get("errors") or []
                if errors:
                    err0 = errors[0] or {}
                    err_code = str(err0.get("code")) if err0.get("code") is not None else None
                    err_msg = str(err0.get("title") or err0.get("message") or "")[:300] or None
                rank = {"scheduled": 0, "sending": 1, "sent": 2, "delivered": 3, "read": 4, "failed": 5, "skipped": 0, "cancelled": 0}
                row = db.execute(
                    "SELECT * FROM notification_deliveries WHERE provider_message_id = ?",
                    (msg_id,),
                ).fetchone()
                if row is not None:
                    current_rank = rank.get(row["status"], 0)
                    new_rank = rank.get(mapped, 0)
                    if mapped == "failed" or new_rank >= current_rank:
                        updates = {"status": mapped, "updated_at": now, "error_code": err_code, "error_message": err_msg}
                        if mapped == "sent":
                            updates["sent_at"] = now
                        if mapped == "delivered":
                            updates["delivered_at"] = now
                        if mapped == "read":
                            updates["read_at"] = now
                            updates["acknowledged_at"] = now
                        sets = ", ".join(f"{k} = ?" for k in updates)
                        db.execute(f"UPDATE notification_deliveries SET {sets} WHERE id = ?", [*updates.values(), row["id"]])
                if mapped == "failed":
                    db.execute("UPDATE notifications SET status='failed', error_code=?, error_message=? WHERE provider_message_id = ?",
                               (err_code, err_msg, msg_id))
                elif mapped in ("sent", "delivered", "read"):
                    db.execute("UPDATE notifications SET status=? WHERE provider_message_id = ? AND status NOT IN ('failed','cancelled')",
                               (mapped, msg_id))
    db.commit()
    return ("", 200)


@app.route("/")
def index():
    q = request.args.get("q", "").strip()
    db = get_db()
    # Plats a la une : uniquement des restaurants visibles (abonnement actif).
    candidates = db.execute(
        """SELECT m.*, r.name AS restaurant_name, r.id AS restaurant_id
           FROM menu_items m JOIN restaurants r ON r.id = m.restaurant_id
           WHERE r.subscription_status = 'active'
             AND (r.subscription_until IS NULL OR r.subscription_until = ''
                  OR substr(r.subscription_until, 1, 10) >= date('now'))
             AND (r.subscription_current_period_end IS NULL
                  OR r.subscription_current_period_end = ''
                  OR substr(r.subscription_current_period_end, 1, 10) >= date('now'))
           ORDER BY (m.image_filename IS NOT NULL) DESC, m.id DESC""",
    ).fetchall()
    blocked_cache = {}
    featured_items = []
    for item in candidates:
        rid = item["restaurant_id"]
        if rid not in blocked_cache:
            resto = get_restaurant_or_404(rid)
            blocked_cache[rid] = restaurant_owner_blocked(resto, db)
        if not blocked_cache[rid]:
            featured_items.append(item)
        if len(featured_items) >= 4:
            break
    hero_item = next(
        (item for item in featured_items if item["image_filename"]),
        featured_items[0] if featured_items else None,
    )
    return render_template(
        "index.html",
        restaurants=query_restaurants(q),
        q=q,
        featured_items=featured_items,
        hero_item=hero_item,
        sheet_data=sheet_items_data(featured_items, item_options_for(featured_items)),
    )


@app.route("/restaurants")
def restaurants():
    """Espace listant tous les restaurants de l'application + recherche."""
    q = request.args.get("q", "").strip()
    return render_template("restaurants.html", restaurants=query_restaurants(q), q=q)


@app.route("/settings", methods=["GET", "POST"])
def settings():
    """Parametres : devise (enregistree dans la session)."""
    if request.method == "POST":
        # Chaque colonne a son propre formulaire : on ne met a jour que le champ fourni.
        currency = request.form.get("currency")
        if currency in CURRENCIES:
            session["currency"] = currency
        flash("Parametres enregistres.", "success")
        return redirect(url_for("settings"))
    return render_template("settings.html")


@app.route("/share")
def share():
    """Partager l'application."""
    return render_template("share.html", share_url=url_for("index", _external=True))


# --- Routes : authentification ----------------------------------------------
@app.route("/register", methods=["GET", "POST"])
def register():
    if current_user() is not None:
        return redirect(url_for("index"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        name = request.form.get("name", "").strip()
        role_input = request.form.get("role", "").strip().lower()
        plan_choice = request.form.get("plan_choice", "").strip().lower()
        plan_code_input = request.form.get("plan_code", "").strip().lower()

        errors = []
        role = None
        chosen_plan_code = None
        if role_input == ROLE_ADMIN:
            # Le role admin n'est jamais attribuable via /register.
            errors.append("Choisissez un type de compte valide.")
        elif plan_choice:
            if plan_choice == ROLE_CLIENT or plan_choice == "client":
                role = ROLE_CLIENT
            elif plan_choice in (ROLE_OWNER, "owner"):
                role = ROLE_OWNER
                chosen_plan_code = plan_code_input or "standard"
            elif plan_choice in ("standard", "business"):
                role = ROLE_OWNER
                chosen_plan_code = plan_choice
            else:
                errors.append("Choisissez un type de compte valide.")
        elif role_input:
            # Compatibilite serveur : un POST explicite role=owner|client reste accepte.
            if role_input == ROLE_OWNER:
                role = ROLE_OWNER
                chosen_plan_code = plan_code_input or "standard"
            elif role_input == ROLE_CLIENT:
                role = ROLE_CLIENT
            else:
                errors.append("Choisissez un type de compte valide.")
        elif plan_code_input in ("standard", "business"):
            role = ROLE_OWNER
            chosen_plan_code = plan_code_input
        elif plan_code_input:
            errors.append("Choisissez une formule valide.")
        else:
            role = ROLE_CLIENT

        db = get_db()
        if role == ROLE_OWNER:
            plan_row = get_plan(chosen_plan_code, db)
            if plan_row is None or not plan_row["active"]:
                errors.append("Choisissez une formule valide (Standard ou Business).")
                chosen_plan_code = None

        phone, phone_error = clean_phone(request.form.get("phone", ""))
        if phone_error:
            errors.append(phone_error)
        latitude, longitude, coord_error = parse_coordinates(request.form)
        if coord_error:
            errors.append(coord_error)
        if not email or "@" not in email:
            errors.append("Email valide obligatoire.")
        if len(password) < 6:
            errors.append("Mot de passe : 6 caracteres minimum.")
        if role not in REGISTER_ROLES:
            errors.append("Choisissez un type de compte valide.")

        if email and db.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            errors.append("Un compte existe deja avec cet email.")

        plans = get_plans(db, active_only=True)
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("register.html", form=request.form, plans=plans), 400

        whatsapp_opt_in = (
            1
            if role == ROLE_OWNER
            and request.form.get("whatsapp_opt_in") in ("1", "on", "true", "yes")
            else 0
        )
        created_at = now_iso()
        cur = db.execute(
            """INSERT INTO users
                   (email, password_hash, role, name, phone, latitude, longitude,
                    whatsapp_opt_in, whatsapp_opt_in_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                email,
                generate_password_hash(password),
                role,
                name or None,
                phone or None,
                latitude,
                longitude,
                whatsapp_opt_in,
                created_at if whatsapp_opt_in else None,
                created_at,
            ),
        )
        if role == ROLE_OWNER:
            ensure_subscription(
                cur.lastrowid,
                db,
                plan_code=chosen_plan_code or "standard",
                current_period_end=None,
            )
        db.commit()
        user = db.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
        _start_user_session(user)
        if role == ROLE_OWNER:
            flash(
                "Compte créé. Choisissez votre formule et réglez par Airtel Money pour "
                "activer votre espace propriétaire.",
                "success",
            )
            return redirect(url_for("subscribe"))
        flash("Compte cree. Bienvenue !", "success")
        return redirect(url_for("index"))

    db = get_db()
    ensure_default_plans(db)
    return render_template("register.html", form={}, plans=get_plans(db, active_only=True))


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user() is not None:
        return redirect(url_for("index"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        blocked = login_block_seconds(email)
        if blocked > 0:
            minutes = max(1, (blocked + 59) // 60)
            flash(
                f"Trop de tentatives de connexion. Réessayez dans {minutes} minute(s).",
                "error",
            )
            return render_template("login.html", form=request.form), 429

        db = get_db()
        user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        # Meme verification (et meme duree) si l'email n'existe pas : le message
        # d'erreur et le temps de reponse ne revelent pas la presence du compte.
        stored_hash = user["password_hash"] if user is not None else _DUMMY_PASSWORD_HASH
        password_ok = check_password_hash(stored_hash, password)

        if user is None or not password_ok:
            record_login_failure(email)
            flash("Email ou mot de passe incorrect.", "error")
            return render_template("login.html", form=request.form), 400

        reset_login_failures(email)
        _start_user_session(user)
        flash("Connexion reussie.", "success")
        if user["role"] == ROLE_OWNER and not has_active_subscription(user["id"]):
            return redirect(url_for("subscribe"))
        next_url = safe_next_url(request.args.get("next") or request.form.get("next"))
        if next_url:
            if user["role"] == ROLE_ADMIN and not next_url.startswith("/admin"):
                next_url = None
            else:
                return redirect(next_url)
        if user["role"] == ROLE_ADMIN:
            return redirect(url_for("admin_dashboard"))
        if user["role"] == ROLE_OWNER:
            return redirect(url_for("owner_dashboard"))
        return redirect(url_for("index"))

    return render_template("login.html", form={})


@app.route("/logout", methods=["POST"])
def logout():
    # La deconnexion ne supprime rien : la suppression du restaurant passe par
    # la page dediee /owner/delete (confirmation par nom).
    session.pop("user_id", None)
    flash("Deconnecte.", "success")
    return redirect(url_for("index"))


# --- Routes : espace admin (Lushi Foods) -----------------------------------
# Cinq ecrans seulement : tableau de bord, abonnements, paiements, calendrier,
# reglages. Aucune page admin n'interroge les tables orders, order_items,
# notifications, menu_items ni les donnees personnelles des clients.
OWNER_FIELDS = "id, email, name, phone, created_at"


def _admin_owner(db, owner_id):
    owner = db.execute(
        f"SELECT {OWNER_FIELDS} FROM users WHERE id = ? AND role = 'owner'",
        (owner_id,),
    ).fetchone()
    if owner is None:
        abort(404)
    return owner


def _admin_owner_rows(db, today=None):
    """Donnees d'abonnements de tous les proprietaires (sans donnees clients)."""
    today = _as_date(today, local_today())
    owners = db.execute(
        f"""SELECT {OWNER_FIELDS} FROM users
            WHERE role = 'owner' ORDER BY created_at DESC, id DESC"""
    ).fetchall()
    subs = {
        row["owner_id"]: row
        for row in db.execute("SELECT * FROM subscriptions").fetchall()
    }
    created = False
    for owner in owners:
        if owner["id"] not in subs:
            subs[owner["id"]] = ensure_subscription(owner["id"], db)
            created = True
    if created:
        db.commit()
    plans = {plan["code"]: plan for plan in get_plans(db)}
    last_payments = {}
    for payment in db.execute(
        "SELECT * FROM subscription_payments ORDER BY paid_at DESC, id DESC"
    ).fetchall():
        last_payments.setdefault(payment["owner_id"], payment)
    restaurant_names = {}
    for resto in db.execute(
        "SELECT owner_id, name FROM restaurants WHERE owner_id IS NOT NULL ORDER BY id"
    ).fetchall():
        restaurant_names.setdefault(resto["owner_id"], []).append(resto["name"])
    rows = []
    for owner in owners:
        sub = subs.get(owner["id"])
        state = subscription_state(owner["id"], today, db)
        last = last_payments.get(owner["id"])
        plan_code = sub["plan_code"] if sub else "standard"
        rows.append({
            "owner": owner,
            "subscription": sub,
            "plan": plans.get(plan_code) or get_plan("standard", db),
            "plan_code": plan_code,
            "state": state,
            "state_label": SUBSCRIPTION_STATE_LABELS.get(state, state),
            "period_end": _as_date(sub["current_period_end"]) if sub else None,
            "block_date": days_until_block(sub, db=db) if sub else None,
            "restaurants": restaurant_names.get(owner["id"], []),
            "last_payment": last,
            "last_payment_usd": payment_usd_cents(last) if last is not None else 0,
        })
    return rows


def _admin_confirmed_payments(db):
    return db.execute(
        "SELECT * FROM subscription_payments WHERE status = 'confirmed' ORDER BY paid_at DESC, id DESC"
    ).fetchall()


def _month_key(moment):
    return moment.strftime("%Y-%m")


def _previous_month_key(today):
    first = today.replace(day=1)
    prev = first - timedelta(days=1)
    return _month_key(prev)


def _visitors_summary(db, today):
    start_30 = (today - timedelta(days=29)).isoformat()
    rows = db.execute(
        "SELECT * FROM site_stats_daily WHERE day >= ? AND day <= ? ORDER BY day",
        (start_30, today.isoformat()),
    ).fetchall()
    by_day = {row["day"]: row for row in rows}
    today_row = by_day.get(today.isoformat())
    last7 = sum(
        (by_day.get((today - timedelta(days=i)).isoformat()) or {"unique_visitors": 0})["unique_visitors"]
        for i in range(7)
    )
    last30 = sum(row["unique_visitors"] for row in rows)
    chart = []
    max_unique = 1
    for i in range(13, -1, -1):
        day = today - timedelta(days=i)
        row = by_day.get(day.isoformat())
        unique = row["unique_visitors"] if row else 0
        views = row["page_views"] if row else 0
        max_unique = max(max_unique, unique)
        chart.append({
            "day": day,
            "label": day.strftime("%d/%m"),
            "unique": unique,
            "views": views,
        })
    for entry in chart:
        entry["height"] = round((entry["unique"] / max_unique) * 100) if max_unique else 0
    return {
        "today_unique": today_row["unique_visitors"] if today_row else 0,
        "today_views": today_row["page_views"] if today_row else 0,
        "last7": last7,
        "last30": last30,
        "chart": chart,
    }


def _admin_render(template, **context):
    db = get_db()
    return render_template(
        template,
        audit_log=db.execute(
            """SELECT a.*, u.name AS owner_name, u.email AS owner_email
               FROM admin_audit_log a
               LEFT JOIN users u ON u.id = a.owner_id
               ORDER BY a.id DESC LIMIT 20"""
        ).fetchall(),
        **context,
    )


@app.route("/admin/login", methods=["GET"])
def admin_login():
    """Ancienne URL : la connexion admin passe par /login."""
    return redirect(url_for("login"))


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.pop("user_id", None)
    flash("Déconnecté.", "success")
    return redirect(url_for("login"))


@app.route("/admin")
@admin_required
def admin_dashboard():
    """Tableau de bord admin : indicateurs agreges uniquement."""
    db = get_db()
    today = local_today()
    rows = _admin_owner_rows(db, today)
    states = {code: 0 for code in SUBSCRIPTION_STATE_LABELS}
    plan_counts = {}
    for plan in get_plans(db):
        plan_counts[plan["code"]] = 0
    for row in rows:
        states[row["state"]] = states.get(row["state"], 0) + 1
        plan_counts[row["plan_code"]] = plan_counts.get(row["plan_code"], 0) + 1

    restaurants = db.execute(
        "SELECT id, owner_id, subscription_status, subscription_until, "
        "subscription_current_period_end FROM restaurants"
    ).fetchall()
    blocked_owner_ids = {row["owner"]["id"] for row in rows if row["state"] == "blocked"}
    active_restaurants = 0
    blocked_restaurants = 0
    for resto in restaurants:
        if resto["owner_id"] in blocked_owner_ids:
            blocked_restaurants += 1
        elif subscription_active(resto):
            active_restaurants += 1

    clients_total = db.execute(
        "SELECT COUNT(*) AS n FROM users WHERE role = 'client'"
    ).fetchone()["n"]
    current_month = _month_key(today)
    previous_month = _previous_month_key(today)
    clients_new_month = db.execute(
        "SELECT COUNT(*) AS n FROM users WHERE role = 'client' AND substr(created_at, 1, 7) = ?",
        (current_month,),
    ).fetchone()["n"]

    payments = _admin_confirmed_payments(db)
    revenue = {
        "current_month": 0,
        "previous_month": 0,
        "total": 0,
        "by_plan": {},
    }
    for payment in payments:
        cents = payment_usd_cents(payment)
        month = str(payment["paid_at"] or "")[:7]
        if month == current_month:
            revenue["current_month"] += cents
        if month == previous_month:
            revenue["previous_month"] += cents
        revenue["total"] += cents
        code = payment["plan_code"] or "standard"
        revenue["by_plan"][code] = revenue["by_plan"].get(code, 0) + cents

    horizon = today + timedelta(days=30)
    upcoming = [
        row for row in rows
        if row["period_end"] is not None and today <= row["period_end"] <= horizon
    ]
    upcoming.sort(key=lambda row: row["period_end"])

    return _admin_render(
        "admin_dashboard.html",
        rows=rows,
        states=states,
        plan_counts=plan_counts,
        plans=get_plans(db),
        restaurants_total=len(restaurants),
        active_restaurants=active_restaurants,
        blocked_restaurants=blocked_restaurants,
        clients_total=clients_total,
        clients_new_month=clients_new_month,
        visitors=_visitors_summary(db, today),
        revenue=revenue,
        today=today,
        upcoming=upcoming,
    )


@app.route("/admin/subscriptions")
@admin_required
def admin_subscriptions():
    """Liste filtrable des proprietaires et de leur abonnement."""
    db = get_db()
    today = local_today()
    rows = _admin_owner_rows(db, today)
    q = request.args.get("q", "").strip().lower()
    state_filter = request.args.get("state", "").strip()
    plan_filter = request.args.get("plan", "").strip()
    if q:
        def matches(row):
            owner = row["owner"]
            haystack = " ".join([
                owner["name"] or "",
                owner["email"] or "",
                owner["phone"] or "",
                " ".join(row["restaurants"]),
            ]).lower()
            return q in haystack
        rows = [row for row in rows if matches(row)]
    if state_filter:
        rows = [row for row in rows if row["state"] == state_filter]
    if plan_filter:
        rows = [row for row in rows if row["plan_code"] == plan_filter]
    return _admin_render(
        "admin_subscriptions.html",
        rows=rows,
        plans=get_plans(db),
        settings=get_admin_settings(db),
        q=q,
        state_filter=state_filter,
        plan_filter=plan_filter,
        today=today,
        selected_owner=request.args.get("owner", type=int),
    )


def _admin_back(default_endpoint="admin_subscriptions"):
    target = safe_next_url(request.form.get("next") or request.args.get("next"))
    if target and target.startswith("/admin"):
        return redirect(target)
    return redirect(url_for(default_endpoint))


@app.route("/admin/subscriptions/<int:owner_id>/payment", methods=["POST"])
@admin_required
def admin_record_payment(owner_id):
    """Enregistre un paiement confirme pour un proprietaire."""
    db = get_db()
    owner = _admin_owner(db, owner_id)
    accept_underpaid = request.form.get("accept_underpaid") in ("1", "on", "true", "yes")
    try:
        payment_id = record_payment(
            owner=owner,
            amount=request.form.get("amount", ""),
            currency=request.form.get("currency", "USD"),
            mode=request.form.get("mode", "mobile_money"),
            reference=request.form.get("reference", ""),
            paid_at=request.form.get("paid_at") or None,
            periods=_as_int(request.form.get("periods"), 1) or 1,
            status="confirmed",
            recorded_by="admin",
            recorded_by_id=current_user()["id"],
            note=request.form.get("note", ""),
            accept_underpaid=accept_underpaid,
            db=db,
        )
        log_admin_action(
            db,
            "enregistrer_paiement",
            owner=owner,
            details={
                "payment_id": payment_id,
                "amount": request.form.get("amount", ""),
                "currency": request.form.get("currency", "USD"),
                "mode": request.form.get("mode", ""),
                "periods": _as_int(request.form.get("periods"), 1) or 1,
                "accept_underpaid": accept_underpaid,
            },
        )
        db.commit()
    except ValueError as exc:
        db.rollback()
        flash(str(exc), "error")
        return _admin_back()
    flash("Paiement enregistré et abonnement prolongé.", "success")
    return _admin_back("admin_payments")


@app.route("/admin/subscriptions/<int:owner_id>/period", methods=["POST"])
@admin_required
def admin_set_period(owner_id):
    """Programme / modifie l'echeance de l'abonnement."""
    db = get_db()
    owner = _admin_owner(db, owner_id)
    new_end = _as_date(request.form.get("period_end"))
    if new_end is None:
        flash("Date d'échéance invalide (AAAA-MM-JJ).", "error")
        return _admin_back()
    sub = ensure_subscription(owner["id"], db)
    old_end = sub["current_period_end"]
    now = now_iso()
    db.execute(
        "UPDATE subscriptions SET current_period_end = ?, updated_at = ? WHERE owner_id = ?",
        (new_end.isoformat(), now, owner["id"]),
    )
    db.execute(
        "UPDATE restaurants SET subscription_current_period_end = ? WHERE owner_id = ?",
        (new_end.isoformat(), owner["id"]),
    )
    log_admin_action(
        db,
        "modifier_echeance",
        owner=owner,
        details={"ancienne": old_end, "nouvelle": new_end.isoformat()},
    )
    db.commit()
    flash(f"Échéance mise à jour : {new_end.isoformat()}.", "success")
    return _admin_back()


@app.route("/admin/subscriptions/<int:owner_id>/extend", methods=["POST"])
@admin_required
def admin_extend_subscription(owner_id):
    """Prolonge l'abonnement de N jours."""
    db = get_db()
    owner = _admin_owner(db, owner_id)
    try:
        days = int(request.form.get("days", "0"))
    except (TypeError, ValueError):
        days = 0
    if days <= 0 or days > 3650:
        flash("Nombre de jours invalide (1 à 3650).", "error")
        return _admin_back()
    sub = ensure_subscription(owner["id"], db)
    today = local_today()
    current_end = _as_date(sub["current_period_end"])
    base = current_end if current_end and current_end >= today else today
    new_end = base + timedelta(days=days)
    now = now_iso()
    db.execute(
        "UPDATE subscriptions SET current_period_end = ?, updated_at = ? WHERE owner_id = ?",
        (new_end.isoformat(), now, owner["id"]),
    )
    db.execute(
        "UPDATE restaurants SET subscription_current_period_end = ? WHERE owner_id = ?",
        (new_end.isoformat(), owner["id"]),
    )
    log_admin_action(
        db,
        "prolonger_abonnement",
        owner=owner,
        details={"jours": days, "nouvelle_echeance": new_end.isoformat()},
    )
    db.commit()
    flash(
        f"Abonnement prolongé de {days} jour(s) : échéance {new_end.isoformat()}.",
        "success",
    )
    return _admin_back()


@app.route("/admin/subscriptions/<int:owner_id>/plan", methods=["POST"])
@admin_required
def admin_change_plan(owner_id):
    """Change la formule ; le nouveau prix s'applique au prochain paiement."""
    db = get_db()
    owner = _admin_owner(db, owner_id)
    plan_code = request.form.get("plan_code", "").strip().lower()
    plan = get_plan(plan_code, db)
    if plan is None:
        flash("Formule invalide.", "error")
        return _admin_back()
    sub = ensure_subscription(owner["id"], db)
    old_plan = sub["plan_code"]
    db.execute(
        "UPDATE subscriptions SET plan_code = ?, updated_at = ? WHERE owner_id = ?",
        (plan["code"], now_iso(), owner["id"]),
    )
    log_admin_action(
        db,
        "changer_formule",
        owner=owner,
        details={"ancienne": old_plan, "nouvelle": plan["code"]},
    )
    db.commit()
    flash(
        f"Formule changée en {plan['name']} (appliquée au prochain paiement, sans recalcul de la période en cours).",
        "success",
    )
    return _admin_back()


@app.route("/admin/subscriptions/<int:owner_id>/grace", methods=["POST"])
@admin_required
def admin_set_grace(owner_id):
    """Regle le delai de grace propre a l'abonne (vide = valeur par defaut)."""
    db = get_db()
    owner = _admin_owner(db, owner_id)
    raw = request.form.get("grace_days", "").strip()
    if raw == "":
        grace = None
    else:
        try:
            grace = int(raw)
        except ValueError:
            flash("Délai de grâce invalide.", "error")
            return _admin_back()
        if grace < 0 or grace > 365:
            flash("Délai de grâce entre 0 et 365 jours.", "error")
            return _admin_back()
    ensure_subscription(owner["id"], db)
    db.execute(
        "UPDATE subscriptions SET grace_days = ?, updated_at = ? WHERE owner_id = ?",
        (grace, now_iso(), owner["id"]),
    )
    log_admin_action(
        db,
        "regler_grace",
        owner=owner,
        details={"grace_days": grace},
    )
    db.commit()
    flash("Délai de grâce enregistré.", "success")
    return _admin_back()


@app.route("/admin/subscriptions/<int:owner_id>/block", methods=["POST"])
@admin_required
def admin_set_manual_block(owner_id):
    """Bloque ou debloque manuellement un abonnement."""
    db = get_db()
    owner = _admin_owner(db, owner_id)
    block = request.form.get("blocked", "1") in ("1", "on", "true", "yes")
    ensure_subscription(owner["id"], db)
    db.execute(
        "UPDATE subscriptions SET manual_block = ?, updated_at = ? WHERE owner_id = ?",
        (1 if block else 0, now_iso(), owner["id"]),
    )
    log_admin_action(
        db,
        "bloquer_manuellement" if block else "debloquer_manuellement",
        owner=owner,
        details={"manual_block": 1 if block else 0},
    )
    db.commit()
    flash(
        "Propriétaire bloqué manuellement." if block else "Blocage manuel levé.",
        "success",
    )
    return _admin_back()


@app.route("/admin/subscriptions/<int:owner_id>/notes", methods=["POST"])
@admin_required
def admin_update_notes(owner_id):
    db = get_db()
    owner = _admin_owner(db, owner_id)
    notes = str(request.form.get("notes", "") or "").strip()[:2000]
    ensure_subscription(owner["id"], db)
    db.execute(
        "UPDATE subscriptions SET notes = ?, updated_at = ? WHERE owner_id = ?",
        (notes or None, now_iso(), owner["id"]),
    )
    log_admin_action(db, "modifier_notes", owner=owner, details={"notes": notes})
    db.commit()
    flash("Notes internes enregistrées.", "success")
    return _admin_back()


@app.route("/admin/payments")
@admin_required
def admin_payments():
    """Journal de tous les paiements + file des declarations en attente."""
    db = get_db()
    payments = db.execute(
        """SELECT p.*, u.name AS owner_name, u.email AS owner_email, u.phone AS owner_phone,
                  u.id AS owner_user_id
           FROM subscription_payments p
           JOIN users u ON u.id = p.owner_id
           ORDER BY p.paid_at DESC, p.id DESC"""
    ).fetchall()
    pending = [p for p in payments if p["status"] == "pending"]
    rows = []
    for payment in payments:
        rows.append({
            "payment": payment,
            "usd_cents": payment_usd_cents(payment),
            "underpaid": payment_is_underpaid(payment),
        })
    return _admin_render(
        "admin_payments.html",
        rows=rows,
        pending=rows_pending(rows),
    )


def rows_pending(rows):
    return [row for row in rows if row["payment"]["status"] == "pending"]


@app.route("/admin/payments/<int:payment_id>/confirm", methods=["POST"])
@admin_required
def admin_confirm_payment(payment_id):
    db = get_db()
    payment = db.execute(
        "SELECT * FROM subscription_payments WHERE id = ?", (payment_id,)
    ).fetchone()
    if payment is None:
        abort(404)
    accept_underpaid = request.form.get("accept_underpaid") in ("1", "on", "true", "yes")
    try:
        end = confirm_payment(
            payment_id,
            admin_id=current_user()["id"],
            accept_underpaid=accept_underpaid,
            db=db,
        )
        log_admin_action(
            db,
            "confirmer_paiement",
            owner=payment["owner_id"],
            details={
                "payment_id": payment_id,
                "accept_underpaid": accept_underpaid,
                "period_end": end.isoformat() if end else None,
            },
        )
        db.commit()
    except ValueError as exc:
        db.rollback()
        flash(str(exc), "error")
        return _admin_back("admin_payments")
    flash(
        f"Paiement confirmé : abonnement actif jusqu'au {end.isoformat()}."
        if end else "Paiement confirmé.",
        "success",
    )
    return _admin_back("admin_payments")


@app.route("/admin/payments/<int:payment_id>/reject", methods=["POST"])
@admin_required
def admin_reject_payment(payment_id):
    db = get_db()
    payment = db.execute(
        "SELECT * FROM subscription_payments WHERE id = ?", (payment_id,)
    ).fetchone()
    if payment is None:
        abort(404)
    reject_payment(payment_id, admin_id=current_user()["id"], db=db)
    log_admin_action(
        db,
        "refuser_paiement",
        owner=payment["owner_id"],
        details={"payment_id": payment_id},
    )
    db.commit()
    flash("Paiement refusé (aucun effet sur l'échéance).", "success")
    return _admin_back("admin_payments")


def _parse_month(value, today):
    value = (value or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}", value):
        year, month = int(value[:4]), int(value[5:7])
        if 1 <= month <= 12 and 2000 <= year <= 2100:
            return date(year, month, 1)
    return today.replace(day=1)


@app.route("/admin/whatsapp-messages")
@admin_required
def admin_whatsapp_messages():
    """Stats WhatsApp/push (sans contenu, sans numéros, sans commandes/factures)."""
    db = get_db()
    settings = get_admin_settings(db)
    rate = float(settings.get("whatsapp_utility_rate_usd") or 0.0046)
    alert_percent = int(settings.get("whatsapp_cost_alert_percent") or 80)
    month_start = _month_start_iso()

    # Agrégats par propriétaire (notification_deliveries uniquement).
    rows = db.execute(
        """SELECT d.owner_id,
                  u.email AS owner_email,
                  COALESCE(u.name, '') AS owner_name,
                  COALESCE(p.code, 'standard') AS plan_code,
                  COALESCE(p.name, 'Standard') AS plan_name,
                  COALESCE(p.price_cents, 0) AS plan_price_cents,
                  SUM(CASE WHEN d.channel='whatsapp' AND d.kind!='subscription_reminder'
                            AND d.status IN ('scheduled','sending','sent','delivered','read','failed') THEN 1 ELSE 0 END) AS wa_total,
                  SUM(CASE WHEN d.channel='whatsapp' AND d.kind='new_order' THEN 1 ELSE 0 END) AS wa_new_order,
                  SUM(CASE WHEN d.channel='whatsapp' AND d.kind='delivery_link' THEN 1 ELSE 0 END) AS wa_delivery_link,
                  SUM(CASE WHEN d.channel='whatsapp' AND d.kind='subscription_reminder' THEN 1 ELSE 0 END) AS wa_reminder,
                  SUM(CASE WHEN d.channel='whatsapp' AND d.status IN ('delivered','read') AND d.kind!='subscription_reminder' THEN 1 ELSE 0 END) AS wa_delivered,
                  SUM(CASE WHEN d.channel='push' AND d.status='sent' THEN 1 ELSE 0 END) AS push_sent
           FROM notification_deliveries d
           JOIN users u ON u.id = d.owner_id
           LEFT JOIN subscriptions s ON s.owner_id = d.owner_id
           LEFT JOIN plans p ON p.code = s.plan_code
           WHERE d.created_at >= ?
           GROUP BY d.owner_id, u.email, u.name, p.code, p.name, p.price_cents
           ORDER BY wa_total DESC, d.owner_id DESC""",
        (month_start,),
    ).fetchall()

    items = []
    total_wa = 0
    total_delivered = 0
    total_push = 0
    total_estimated = 0.0
    for r in rows:
        wa_delivered = int(r["wa_delivered"] or 0)
        est = round(wa_delivered * rate, 4)
        plan_usd = (int(r["plan_price_cents"] or 0) / 100.0)
        threshold = plan_usd * (alert_percent / 100.0)
        over = bool(plan_usd > 0 and est > threshold)
        item = dict(r)
        item["wa_total"] = int(r["wa_total"] or 0)
        item["wa_new_order"] = int(r["wa_new_order"] or 0)
        item["wa_delivery_link"] = int(r["wa_delivery_link"] or 0)
        item["wa_reminder"] = int(r["wa_reminder"] or 0)
        item["wa_delivered"] = wa_delivered
        item["push_sent"] = int(r["push_sent"] or 0)
        item["estimated_usd"] = est
        item["plan_usd"] = plan_usd
        item["over_cost"] = over
        items.append(item)
        total_wa += item["wa_total"]
        total_delivered += wa_delivered
        total_push += item["push_sent"]
        total_estimated += est

    # cout moyen par formule (sur owners actifs ayant un abonnement)
    plan_rows = db.execute(
        """SELECT p.code, p.name, p.price_cents,
                  COUNT(DISTINCT s.owner_id) AS owners
           FROM plans p
           LEFT JOIN subscriptions s ON s.plan_code = p.code
           GROUP BY p.code, p.name, p.price_cents
           ORDER BY p.price_cents"""
    ).fetchall()
    plan_costs = []
    for p in plan_rows:
        delivered = 0
        for it in items:
            if it["plan_code"] == p["code"]:
                delivered += it["wa_delivered"]
        owners = int(p["owners"] or 0)
        est = round(delivered * rate, 4)
        plan_costs.append({
            "name": p["name"],
            "owners": owners,
            "delivered": delivered,
            "estimated_usd": est,
            "avg_usd": round(est / owners, 4) if owners else 0.0,
            "plan_usd": (int(p["price_cents"] or 0) / 100.0),
        })

    return _admin_render(
        "admin_whatsapp_messages.html",
        items=items,
        plan_costs=plan_costs,
        month_start=month_start[:7],
        rate=rate,
        alert_percent=alert_percent,
        total_wa=total_wa,
        total_delivered=total_delivered,
        total_push=total_push,
        total_estimated=round(total_estimated, 4),
    )


@app.route("/admin/calendar")
@admin_required
def admin_calendar():
    """Vue mensuelle des echeances, retards et blocages + liste a relancer."""
    db = get_db()
    today = local_today()
    month_start = _parse_month(request.args.get("month"), today)
    month_end = add_months(month_start, 1)
    prev_month = add_months(month_start, -1)
    next_month = add_months(month_start, 1)
    rows = _admin_owner_rows(db, today)
    settings = get_admin_settings(db)

    events_by_day = {}
    for row in rows:
        end = row["period_end"]
        if end is None:
            continue
        sub = row["subscription"]
        grace = sub["grace_days"] if sub and sub["grace_days"] is not None else settings["default_grace_days"]
        try:
            grace = max(0, int(grace))
        except (TypeError, ValueError):
            grace = 0
        block_day = end + timedelta(days=grace + 1)
        start_day = min(end, month_start)
        day = end
        # Echeance
        events_by_day.setdefault(end, []).append({"type": "echeance", "row": row, "row_kind": "echeance"})
        # Jours de retard (dans le delai de grace)
        for offset in range(1, grace + 1):
            late_day = end + timedelta(days=offset)
            events_by_day.setdefault(late_day, []).append({
                "type": "retard", "row": row, "row_kind": "retard",
            })
        # Blocage prevu
        events_by_day.setdefault(block_day, []).append({
            "type": "blocage", "row": row, "row_kind": "blocage",
        })

    # Grille mensuelle lundi -> dimanche
    first_weekday = month_start.weekday()
    days_in_month = calendar.monthrange(month_start.year, month_start.month)[1]
    cells = []
    total_cells = ((first_weekday + days_in_month + 6) // 7) * 7
    for index in range(total_cells):
        day = month_start + timedelta(days=index - first_weekday)
        cells.append({
            "date": day,
            "in_month": day.month == month_start.month,
            "is_today": day == today,
            "events": events_by_day.get(day, []),
        })

    selected_text = request.args.get("day", "").strip()
    selected_day = _as_date(selected_text)
    if selected_day is None or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", selected_text or ""):
        selected_day = today if month_start.month == today.month else None
    selected_events = events_by_day.get(selected_day, []) if selected_day else []
    selected_rows = []
    seen = set()
    for event in selected_events:
        owner_id = event["row"]["owner"]["id"]
        if owner_id in seen:
            continue
        seen.add(owner_id)
        selected_rows.append(event["row"])
    if selected_day is not None and not selected_rows:
        # Proprietaires actuellement en retard/bloqués ce jour la.
        for row in rows:
            if row["period_end"] is None:
                continue
            sub = row["subscription"]
            grace = sub["grace_days"] if sub and sub["grace_days"] is not None else settings["default_grace_days"]
            grace = max(0, int(grace or 0))
            if row["period_end"] < selected_day <= row["period_end"] + timedelta(days=grace):
                selected_rows.append(row)

    to_relaunch = [
        row for row in rows
        if row["state"] in ("renewal_due", "late", "blocked")
    ]
    to_relaunch.sort(key=lambda row: (row["period_end"] or date.max, row["owner"]["email"] or ""))

    return _admin_render(
        "admin_calendar.html",
        month_start=month_start,
        month_label=month_start.strftime("%m/%Y"),
        prev_month=prev_month.strftime("%Y-%m"),
        next_month=next_month.strftime("%Y-%m"),
        cells=cells,
        rows=rows,
        selected_day=selected_day,
        selected_rows=selected_rows,
        to_relaunch=to_relaunch,
        today=today,
        settings=settings,
    )


@app.route("/admin/settings", methods=["GET", "POST"])
@admin_required
def admin_settings():
    """Reglages : prix formules, delais, instructions, rappels, journal."""
    db = get_db()
    if request.method == "POST":
        changes = {}
        # Prix des formules (saisis en USD, stockes en cents USD).
        for plan in get_plans(db):
            key = f"price_{plan['code']}"
            if key in request.form and request.form.get(key, "").strip() != "":
                try:
                    cents = int(round(float(request.form.get(key).strip().replace(",", ".")) * 100))
                except ValueError:
                    flash(f"Prix invalide pour {plan['name']}.", "error")
                    return redirect(url_for("admin_settings"))
                if cents <= 0:
                    flash(f"Le prix de {plan['name']} doit être positif.", "error")
                    return redirect(url_for("admin_settings"))
                if cents != plan["price_cents"]:
                    db.execute(
                        "UPDATE plans SET price_cents = ?, updated_at = ? WHERE code = ?",
                        (cents, now_iso(), plan["code"]),
                    )
                    changes[f"prix_{plan['code']}"] = cents
        sett_values = {}
        for key in (
            "period_months",
            "default_grace_days",
            "reminder_days",
            "payment_expiry_minutes",
            "payment_max_attempts_per_hour",
        ):
            if key in request.form and str(request.form.get(key, "")).strip() != "":
                sett_values[key] = request.form.get(key)
        if "payment_instructions" in request.form:
            sett_values["payment_instructions"] = request.form.get("payment_instructions", "")
        if "airtel_money_number" in request.form:
            sett_values["airtel_money_number"] = request.form.get("airtel_money_number", "")
        if (
            "subscription_reminders_enabled" in request.form
            or "subscription_reminders_present" in request.form
        ):
            sett_values["subscription_reminders_enabled"] = (
                1
                if request.form.get("subscription_reminders_enabled") in ("1", "on", "true", "yes")
                else 0
            )
        if sett_values:
            before = get_admin_settings(db)
            after = update_admin_settings(db, sett_values)
            for key in (
                "period_months",
                "default_grace_days",
                "reminder_days",
                "payment_instructions",
                "subscription_reminders_enabled",
                "airtel_money_number",
                "payment_expiry_minutes",
                "payment_max_attempts_per_hour",
            ):
                if key in sett_values and str(before.get(key)) != str(after.get(key)):
                    changes[key] = after.get(key)
        log_admin_action(db, "modifier_reglages", details=changes)
        db.commit()
        flash("Réglages enregistrés.", "success")
        return redirect(url_for("admin_settings"))

    plans = get_plans(db)
    settings = get_admin_settings(db)
    audit = db.execute(
        """SELECT a.*, u.name AS owner_name, u.email AS owner_email
           FROM admin_audit_log a
           LEFT JOIN users u ON u.id = a.owner_id
           ORDER BY a.id DESC LIMIT 100"""
    ).fetchall()
    airtel_mode, airtel_mode_message = resolve_airtel_mode()
    return render_template(
        "admin_settings.html",
        plans=plans,
        settings=settings,
        audit_log=audit,
        today=local_today(),
        airtel_mode=get_airtel_mode(),
        airtel_effective_mode=airtel_mode,
        airtel_mode_message=airtel_mode_message,
        airtel_env=get_airtel_env(),
        airtel_country=get_airtel_country(),
        airtel_currency=get_airtel_currency(),
    )


# --- CLI : creation d'un compte administrateur ------------------------------
@app.cli.command("create-admin")
@click.option("--email", prompt="Email de l'administrateur")
@click.option(
    "--password",
    prompt="Mot de passe administrateur",
    hide_input=True,
    confirmation_prompt=True,
)
def create_admin_cli(email, password):
    """Cree un compte administrateur (role admin, mot de passe hache)."""
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        raise click.ClickException("Email invalide.")
    if len(password or "") < 6:
        raise click.ClickException("Mot de passe : 6 caracteres minimum.")
    db = get_db()
    if db.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        raise click.ClickException("Un compte existe deja avec cet email.")
    db.execute(
        """INSERT INTO users (email, password_hash, role, name, created_at)
           VALUES (?, ?, 'admin', ?, ?)""",
        (email, generate_password_hash(password), "Administrateur", now_iso()),
    )
    db.commit()
    click.echo(f"Compte administrateur cree : {email}")


@app.cli.command("whatsapp-test")
@click.argument("phone")
@click.option("--template", "template_name", default=None,
              help="Nom du modele approuve (defaut : WHATSAPP_TEMPLATE_TEST).")
@click.option("--lang", "language", default=None,
              help="Langue du modele (defaut : WHATSAPP_TEMPLATE_LANG).")
@click.option("--param", "params", multiple=True,
              help="Parametre du corps du modele (repetable).")
def whatsapp_test_cli(phone, template_name, language, params):
    """Envoie un modele WhatsApp de test et affiche le resultat (sans jeton)."""
    provider = get_message_provider()
    if not provider.is_configured:
        raise click.ClickException(
            "WhatsApp Cloud API n'est pas configure "
            "(WHATSAPP_ACCESS_TOKEN et WHATSAPP_PHONE_NUMBER_ID requis)."
        )
    template_name = template_name or WHATSAPP_TEMPLATE_TEST
    language = language or WHATSAPP_TEMPLATE_LANG
    params = list(params) or ["Test Lushi Foods"]
    try:
        message_id = provider.send_template(phone, template_name, language, params)
    except (messaging.MessageProviderError, ValueError) as exc:
        code = getattr(exc, "code", None)
        suffix = f" (code {code})" if code else ""
        click.echo(f"Echec de l'envoi WhatsApp{suffix} : {exc}")
        raise click.ClickException("Test WhatsApp echoue.")
    if message_id:
        click.echo(f"Modele '{template_name}' envoye. Identifiant : {message_id}")
    else:
        click.echo(f"Modele '{template_name}' accepte (aucun identifiant retourne).")


@app.cli.command("generate-vapid-keys")
def generate_vapid_keys_cli():
    """Génère une paire de clés VAPID pour le Web Push (à copier dans .env)."""
    try:
        from py_vapid import Vapid
        from cryptography.hazmat.primitives import serialization
    except Exception as exc:
        raise click.ClickException(f"pywebpush/cryptography requis : {exc}")
    vapid = Vapid()
    vapid.generate_keys()
    private = vapid.private_pem().decode("utf-8").strip()
    public = vapid.public_key.public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    import base64 as _b64
    public_b64 = _b64.urlsafe_b64encode(public).decode("utf-8").rstrip("=")
    click.echo("VAPID_PUBLIC_KEY=" + public_b64)
    click.echo("VAPID_PRIVATE_KEY=" + private.replace("\n", "\\n"))
    click.echo("VAPID_SUBJECT=mailto:admin@lushifoods.com")
    click.echo("")
    click.echo("Copiez ces valeurs dans .env (ne les commitez jamais).")


@app.cli.command("notifications-worker")
@click.option("--once", is_flag=True, help="Traite les envois dus puis quitte.")
@click.option("--loop", is_flag=True, help="Boucle en continu (Ctrl+C pour arrêter).")
@click.option("--interval", default=10, show_default=True, type=int,
              help="Secondes entre deux passages en mode --loop.")
def notifications_worker_cli(once, loop, interval):
    """Traite la file notification_deliveries (Web Push / WhatsApp).

    Sur Vercel (serverless) ce worker ne peut pas tourner en continu :
    utilisez un service d'arrière-plan ou une tâche planifiée.
    """
    if not once and not loop:
        once = True
    if once and not loop:
        n = process_due_deliveries(get_db())
        click.echo(f"Notifications traitées : {n}")
        return
    click.echo("Worker notifications démarré (Ctrl+C pour arrêter).")
    while True:
        try:
            n = process_due_deliveries(get_db())
            if n:
                click.echo(f"Notifications traitées : {n}")
        except Exception as exc:  # pragma: no cover - robustesse worker
            app.logger.warning("Worker notifications : %s", exc)
        time.sleep(max(1, int(interval or 10)))


@app.cli.command("send-subscription-reminders")
def send_subscription_reminders_cli():
    """Envoie les rappels d'abonnement par WhatsApp (modele Utility) si actives."""
    db = get_db()
    settings = get_admin_settings(db)
    if not settings.get("subscription_reminders_enabled"):
        click.echo("Rappels d'abonnement désactivés dans les réglages.")
        return
    provider = get_message_provider()
    if not provider.is_configured:
        raise click.ClickException("WhatsApp Cloud API n'est pas configuré.")
    today = local_today()
    sent = 0
    skipped = 0
    failed = 0
    for row in _admin_owner_rows(db, today):
        if row["state"] not in ("renewal_due", "late", "blocked"):
            continue
        owner = row["owner"]
        account = db.execute(
            "SELECT phone, whatsapp_opt_in FROM users WHERE id = ?", (owner["id"],)
        ).fetchone()
        if account is None or not account["whatsapp_opt_in"]:
            skipped += 1
            continue
        phone = account["phone"]
        resto = None
        if not phone:
            resto = db.execute(
                "SELECT name, owner_phone FROM restaurants WHERE owner_id = ? ORDER BY id LIMIT 1",
                (owner["id"],),
            ).fetchone()
            phone = resto["owner_phone"] if resto else None
        if not resto:
            resto = db.execute(
                "SELECT name, owner_phone FROM restaurants WHERE owner_id = ? ORDER BY id LIMIT 1",
                (owner["id"],),
            ).fetchone()
        if not phone:
            skipped += 1
            continue
        restaurant_name = (resto["name"] if resto else (owner["name"] or "Lushi Foods"))
        due_date = row["period_end"].isoformat() if row["period_end"] else "—"
        plan_name = row["plan"]["name"] if row["plan"] else (row["plan_code"] or "Standard")
        params = whatsapp_template_params(
            "subscription_reminder",
            restaurant=restaurant_name,
            due_date=due_date,
            plan=plan_name,
        )
        message_id, code, error_text = send_whatsapp_template(
            provider, phone, WHATSAPP_TEMPLATE_SUBSCRIPTION_REMINDER, params
        )
        if error_text:
            failed += 1
            suffix = f" (code {code})" if code else ""
            click.echo(f"Notification non envoyée{suffix} : {error_text}")
        else:
            sent += 1
    click.echo(
        f"{sent} rappel(s) envoyé(s), {skipped} ignoré(s) (sans consentement ou numéro), "
        f"{failed} échec(s)."
    )


# --- Routes : proprietaire --------------------------------------------------
# --- Web Push / PWA ---------------------------------------------------------

def _push_label(user_agent):
    ua = (user_agent or "").lower()
    if "iphone" in ua or "ipad" in ua:
        return "iPhone/iPad"
    if "android" in ua:
        return "Android"
    if "edg/" in ua:
        return "Edge"
    if "chrome/" in ua:
        return "Chrome"
    if "firefox/" in ua:
        return "Firefox"
    if "safari/" in ua:
        return "Safari"
    return "Appareil"


def _owner_push_subscriptions(db, owner_id):
    return db.execute(
        """SELECT id, endpoint, label, created_at, last_success_at, failure_count, active
           FROM push_subscriptions
           WHERE user_id = ? AND active = 1
           ORDER BY created_at DESC, id DESC""",
        (owner_id,),
    ).fetchall()


_push_test_hits = {}


def _push_test_rate_limited(owner_id, limit=3, window_seconds=3600):
    now = time.time()
    bucket = [t for t in _push_test_hits.get(owner_id, []) if now - t < window_seconds]
    if len(bucket) >= limit:
        _push_test_hits[owner_id] = bucket
        return True
    bucket.append(now)
    _push_test_hits[owner_id] = bucket
    return False


@app.route("/sw.js")
def service_worker():
    response = app.send_static_file("sw.js")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Content-Type"] = "application/javascript; charset=utf-8"
    return response


@app.route("/manifest.webmanifest")
def web_manifest():
    response = app.send_static_file("manifest.webmanifest")
    response.headers["Content-Type"] = "application/manifest+json; charset=utf-8"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/owner/push/subscriptions", methods=["GET"])
@role_required(ROLE_OWNER)
def owner_push_list():
    db = get_db()
    rows = _owner_push_subscriptions(db, current_user()["id"])
    return jsonify({
        "items": [dict(r) for r in rows],
        "push_configured": push_configured(),
        "vapid_public_key": VAPID_PUBLIC_KEY,
    })


@app.route("/owner/push/subscribe", methods=["POST"])
@role_required(ROLE_OWNER)
def owner_push_subscribe():
    db = get_db()
    payload = request.get_json(silent=True) or {}
    sub = payload.get("subscription") or {}
    endpoint = (sub.get("endpoint") or "").strip()
    keys = sub.get("keys") or {}
    p256dh = (keys.get("p256dh") or "").strip()
    auth = (keys.get("auth") or "").strip()
    if not endpoint.lower().startswith("https://") or not p256dh or not auth:
        return jsonify({"ok": False, "error": "Abonnement push invalide."}), 400
    owner_id = current_user()["id"]
    label = _push_label(request.headers.get("User-Agent", ""))[:40]
    now = now_iso()
    existing = db.execute(
        "SELECT id, user_id FROM push_subscriptions WHERE endpoint = ?",
        (endpoint,),
    ).fetchone()
    if existing and existing["user_id"] != owner_id:
        return jsonify({"ok": False, "error": "Cet abonnement appartient à un autre compte."}), 403
    if existing:
        db.execute(
            """UPDATE push_subscriptions
               SET user_id=?, p256dh=?, auth=?, label=?, active=1, failure_count=0
               WHERE id=?""",
            (owner_id, p256dh, auth, label, existing["id"]),
        )
    else:
        db.execute(
            """INSERT INTO push_subscriptions
                   (user_id, endpoint, p256dh, auth, label, created_at, active, failure_count)
               VALUES (?, ?, ?, ?, ?, ?, 1, 0)""",
            (owner_id, endpoint, p256dh, auth, label, now),
        )
    # Max 5 appareils actifs par propriétaire : remplacer le plus ancien.
    rows = db.execute(
        """SELECT id FROM push_subscriptions
           WHERE user_id = ? AND active = 1
           ORDER BY created_at DESC, id DESC""",
        (owner_id,),
    ).fetchall()
    for old in rows[5:]:
        db.execute("UPDATE push_subscriptions SET active = 0 WHERE id = ?", (old["id"],))
    db.commit()
    return jsonify({"ok": True})


@app.route("/owner/push/unsubscribe", methods=["POST"])
@role_required(ROLE_OWNER)
def owner_push_unsubscribe():
    db = get_db()
    payload = request.get_json(silent=True) or {}
    endpoint = (payload.get("endpoint") or "").strip()
    sub_id = payload.get("id")
    owner_id = current_user()["id"]
    if sub_id:
        row = db.execute(
            "SELECT id, user_id FROM push_subscriptions WHERE id = ?", (sub_id,)
        ).fetchone()
    elif endpoint:
        row = db.execute(
            "SELECT id, user_id FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
        ).fetchone()
    else:
        return jsonify({"ok": False, "error": "Abonnement manquant."}), 400
    if row is None or row["user_id"] != owner_id:
        return jsonify({"ok": False, "error": "Abonnement introuvable."}), 404
    db.execute("UPDATE push_subscriptions SET active = 0 WHERE id = ?", (row["id"],))
    db.commit()
    return jsonify({"ok": True})


@app.route("/owner/push/test", methods=["POST"])
@role_required(ROLE_OWNER)
def owner_push_test():
    db = get_db()
    owner_id = current_user()["id"]
    if _push_test_rate_limited(owner_id):
        return jsonify({"ok": False, "error": "Trop de tests. Réessayez plus tard."}), 429
    subs = active_push_subscriptions(db, owner_id)
    if not subs:
        return jsonify({"ok": False, "error": "Aucun appareil actif."}), 400
    if not push_configured():
        return jsonify({"ok": False, "error": "Web Push non configuré (clés VAPID manquantes)."}), 400
    payload = {
        "title": "Test Lushi Foods",
        "body": "Les notifications de commande sont actives sur cet appareil.",
        "tag": "lushi-test",
        "url": "/owner",
    }
    any_sent = False
    for sub in subs:
        ok, should_disable, code, message = send_web_push(sub, payload)
        now = now_iso()
        if ok:
            any_sent = True
            db.execute(
                "UPDATE push_subscriptions SET last_success_at=?, failure_count=0, active=1 WHERE id=?",
                (now, sub["id"]),
            )
        elif should_disable:
            db.execute("UPDATE push_subscriptions SET active=0, failure_count=failure_count+1 WHERE id=?", (sub["id"],))
        else:
            db.execute(
                """UPDATE push_subscriptions
                   SET failure_count=failure_count+1,
                       active=CASE WHEN failure_count+1 >= 5 THEN 0 ELSE active END
                   WHERE id=?""",
                (sub["id"],),
            )
    db.commit()
    if not any_sent:
        return jsonify({"ok": False, "error": "Aucun appareil n'a reçu le test."}), 400
    return jsonify({"ok": True})


@app.route("/owner/orders/<int:order_id>/ack", methods=["POST"])
@role_required(ROLE_OWNER)
def owner_ack_order(order_id):
    db = get_db()
    ok = acknowledge_order(db, order_id, owner_id=current_user()["id"])
    if not ok:
        return jsonify({"ok": False, "error": "Commande introuvable."}), 404
    if request.is_json or request.headers.get("X-Requested-With") == "fetch":
        return jsonify({"ok": True})
    return redirect(url_for("owner_dashboard"))


@app.route("/owner/notifications/status", methods=["GET"])
@role_required(ROLE_OWNER)
def owner_notifications_status():
    db = get_db()
    owner_id = current_user()["id"]
    row = db.execute(
        """SELECT COUNT(*) AS n
           FROM notifications n
           JOIN orders o ON o.id = n.order_id
           JOIN restaurants r ON r.id = o.restaurant_id
           WHERE r.owner_id = ? AND n.read_at IS NULL""",
        (owner_id,),
    ).fetchone()
    return jsonify({"unseen": int(row["n"] or 0)})


@app.route("/owner")
@role_required(ROLE_OWNER)
def owner_dashboard():
    db = get_db()
    uid = current_user()["id"]
    restaurants = db.execute(
        "SELECT * FROM restaurants WHERE owner_id = ? ORDER BY created_at DESC", (uid,)
    ).fetchall()
    orders = db.execute(
        """SELECT o.*, r.name AS restaurant_name
           FROM orders o JOIN restaurants r ON r.id = o.restaurant_id
           WHERE r.owner_id = ?
           ORDER BY o.created_at DESC, o.id DESC LIMIT 50""",
        (uid,),
    ).fetchall()
    notifications = db.execute(
        """SELECT n.*, o.customer_name, o.delivery_address
           FROM notifications n
           JOIN orders o ON o.id = n.order_id
           JOIN restaurants r ON r.id = o.restaurant_id
           WHERE r.owner_id = ?
           ORDER BY n.id DESC LIMIT 20""",
        (uid,),
    ).fetchall()
    unread = db.execute(
        """SELECT COUNT(*) AS n FROM notifications n
           JOIN orders o ON o.id = n.order_id
           JOIN restaurants r ON r.id = o.restaurant_id
           WHERE r.owner_id = ? AND n.read_at IS NULL""",
        (uid,),
    ).fetchone()["n"]
    dishes = db.execute(
        """SELECT m.*, r.name AS restaurant_name
           FROM menu_items m JOIN restaurants r ON r.id = m.restaurant_id
           WHERE r.owner_id = ?
           ORDER BY m.id DESC LIMIT 12""",
        (uid,),
    ).fetchall()
    # Detail des lignes (taille / ingredients) pour les commandes affichees.
    order_lines = {}
    if orders:
        ids = [o["id"] for o in orders]
        marks = ",".join("?" * len(ids))
        for line in db.execute(
            f"SELECT * FROM order_items WHERE order_id IN ({marks}) ORDER BY id", ids
        ).fetchall():
            order_lines.setdefault(line["order_id"], []).append(line)
    sub = ensure_subscription(uid, db)
    db.commit()
    sub_state = subscription_state(uid, db=db)
    sub_plan = get_plan(sub["plan_code"], db) if sub else get_plan("standard", db)
    today = local_today()
    sub_end = _as_date(sub["current_period_end"]) if sub else None
    sub_days_left = (sub_end - today).days if sub_end else None
    max_restaurants = plan_max_restaurants(sub_plan)
    restaurant_count = len(restaurants)
    limit_reached = (
        max_restaurants is not None and restaurant_count >= int(max_restaurants)
    )
    pending_plan = None
    if sub and sub["pending_plan_code"]:
        pending_plan = get_plan(sub["pending_plan_code"], db)
    push_devices = _owner_push_subscriptions(db, uid)
    wa_quota_hit, wa_quota, wa_used = whatsapp_quota_reached(db, uid)
    return render_template(
        "owner_dashboard.html",
        restaurants=restaurants,
        orders=orders,
        notifications=notifications,
        unread_notifications=unread,
        dishes=dishes,
        order_lines=order_lines,
        subscription=sub,
        sub_plan=sub_plan,
        sub_state=sub_state,
        sub_state_label=SUBSCRIPTION_STATE_LABELS.get(sub_state, sub_state),
        sub_end=sub_end,
        sub_days_left=sub_days_left,
        block_date=days_until_block(sub, db=db),
        payment_instructions=get_admin_settings(db).get("payment_instructions", ""),
        today=today,
        max_restaurants=max_restaurants,
        restaurant_count=restaurant_count,
        limit_reached=limit_reached,
        pending_plan=pending_plan,
        push_devices=push_devices,
        push_configured=push_configured(),
        vapid_public_key=VAPID_PUBLIC_KEY,
        wa_quota_hit=wa_quota_hit,
        wa_quota=wa_quota,
        wa_used=wa_used,
    )


@app.route("/owner/whatsapp-consent", methods=["POST"])
@role_required(ROLE_OWNER)
def update_whatsapp_consent():
    """Enregistre le consentement WhatsApp du proprietaire (modifiable)."""
    user = current_user()
    db = get_db()
    opt_in = 1 if request.form.get("whatsapp_opt_in") in ("1", "on", "true", "yes") else 0
    if opt_in:
        if user["whatsapp_opt_in"]:
            db.execute(
                "UPDATE users SET whatsapp_opt_in = 1 WHERE id = ?", (user["id"],)
            )
        else:
            db.execute(
                "UPDATE users SET whatsapp_opt_in = 1, whatsapp_opt_in_at = ? WHERE id = ?",
                (now_iso(), user["id"]),
            )
    else:
        db.execute(
            "UPDATE users SET whatsapp_opt_in = 0, whatsapp_opt_in_at = NULL WHERE id = ?",
            (user["id"],),
        )
    db.commit()
    if opt_in:
        flash("Notifications WhatsApp activées.", "success")
    else:
        flash("Notifications WhatsApp désactivées.", "success")
    return redirect(url_for("owner_dashboard") + "#notifications-commandes")


@app.route("/notifications/read", methods=["POST"])
@role_required(ROLE_OWNER)
def mark_notifications_read():
    """Marque comme lues les notifications du proprietaire (et stoppe l'escalade)."""
    db = get_db()
    owner_id = current_user()["id"]
    order_id = request.form.get("order_id", type=int)
    if order_id:
        acknowledge_order(db, order_id, owner_id=owner_id)
        flash("Commande marquée comme vue.", "success")
    else:
        now = now_iso()
        db.execute(
            """UPDATE notifications SET read_at = ?
               WHERE read_at IS NULL AND order_id IN (
                   SELECT o.id FROM orders o JOIN restaurants r ON r.id = o.restaurant_id
                   WHERE r.owner_id = ?)""",
            (now, owner_id),
        )
        db.execute(
            """UPDATE notification_deliveries
               SET status = 'cancelled', skip_reason = 'acknowledged',
                   acknowledged_at = COALESCE(acknowledged_at, ?), updated_at = ?
               WHERE owner_id = ? AND status = 'scheduled'""",
            (now, now, owner_id),
        )
        db.execute(
            """UPDATE notification_deliveries
               SET acknowledged_at = COALESCE(acknowledged_at, ?), updated_at = ?
               WHERE owner_id = ? AND acknowledged_at IS NULL""",
            (now, now, owner_id),
        )
        db.commit()
        flash("Notifications marquées comme lues.", "success")
    return redirect(url_for("owner_dashboard"))


@app.route("/owner/delete", methods=["GET", "POST"])
@role_required(ROLE_OWNER)
def delete_restaurant_account():
    """Suppression manuelle d'un restaurant, confirmee en saisissant son nom."""
    user = current_user()
    db = get_db()
    restaurants = db.execute(
        "SELECT * FROM restaurants WHERE owner_id = ? ORDER BY created_at DESC",
        (user["id"],),
    ).fetchall()

    if request.method == "POST":
        typed = request.form.get("confirm_name", "").strip()
        target = next((r for r in restaurants if r["name"] == typed), None)
        if target is None:
            flash("Le nom saisi ne correspond à aucun de vos restaurants.", "error")
            return (
                render_template("delete_restaurant.html", restaurants=restaurants),
                400,
            )
        delete_owner_restaurants(user["id"], name=target["name"])
        flash(
            f"Le restaurant « {target['name']} » et ses données ont été supprimés.",
            "success",
        )
        return redirect(url_for("owner_dashboard"))

    return render_template("delete_restaurant.html", restaurants=restaurants)


@app.route("/restaurants/new", methods=["GET", "POST"])
@role_required(ROLE_OWNER)
def create_restaurant():
    user = current_user()
    db = get_db()
    if not has_active_subscription(user["id"], db=db):
        flash(owner_subscription_guard_message(user["id"]), "error")
        return redirect(url_for("subscribe"))
    sub = ensure_subscription(user["id"], db)
    plan = get_plan(sub["plan_code"], db) if sub else get_plan("standard", db)
    max_restaurants = plan_max_restaurants(plan)
    restaurant_count = db.execute(
        "SELECT COUNT(*) AS n FROM restaurants WHERE owner_id = ?", (user["id"],)
    ).fetchone()["n"]
    limit_reached = (
        max_restaurants is not None and int(restaurant_count) >= int(max_restaurants)
    )
    if limit_reached and request.method in ("GET", "POST"):
        message = (
            f"Votre formule {plan['name'] if plan else 'Standard'} permet au maximum "
            f"{max_restaurants} restaurant(s). Passez à Business pour en créer davantage."
        )
        if request.method == "POST":
            flash(message, "error")
        return (
            render_template(
                "create_restaurant.html",
                form=request.form if request.method == "POST" else {
                    "owner_name": user["name"] or "",
                    "owner_phone": user["phone"] or "",
                },
                plan=plan,
                max_restaurants=max_restaurants,
                restaurant_count=restaurant_count,
                limit_reached=True,
            ),
            400 if request.method == "POST" else 200,
        )
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        address = request.form.get("address", "").strip()
        owner_name = request.form.get("owner_name", "").strip()
        owner_phone, phone_error = clean_phone(request.form.get("owner_phone", ""))
        maps_address = request.form.get("maps_address", "").strip()
        if maps_address:
            latitude, longitude, coord_error = parse_maps_location(maps_address)
        else:
            latitude, longitude, coord_error = parse_coordinates(request.form)

        logo = request.files.get("logo")
        has_logo = bool(logo and logo.filename)

        errors = []
        if has_logo:
            _, logo_error = _validate_image_file(logo)
            if logo_error:
                errors.append(logo_error)
        if phone_error:
            errors.append(phone_error)
        if coord_error:
            errors.append(coord_error)
        if not name:
            errors.append("Le nom du restaurant est obligatoire.")
        if not address:
            errors.append("L'adresse du restaurant est obligatoire.")
        if not owner_phone and not phone_error:
            errors.append("Votre numero de telephone (proprietaire) est obligatoire.")

        if errors:
            for e in errors:
                flash(e, "error")
            return (
                render_template(
                    "create_restaurant.html",
                    form=request.form,
                    plan=plan,
                    max_restaurants=max_restaurants,
                    restaurant_count=restaurant_count,
                    limit_reached=False,
                ),
                400,
            )

        logo_filename = None
        if has_logo:
            logo_filename, save_error = save_restaurant_logo(logo)
            if save_error:
                flash(save_error, "error")
                return (
                    render_template(
                        "create_restaurant.html",
                        form=request.form,
                        plan=plan,
                        max_restaurants=max_restaurants,
                        restaurant_count=restaurant_count,
                        limit_reached=False,
                    ),
                    400,
                )

        sub_end = _as_date(sub["current_period_end"]) if sub else None
        initial_status = (
            "active" if sub_end is not None and sub_end >= local_today() else "inactive"
        )
        cur = db.execute(
            """INSERT INTO restaurants
                   (owner_id, name, address, owner_name, owner_phone,
                    latitude, longitude, subscription_price, subscription_status,
                    subscription_current_period_end, logo_filename, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                user["id"],
                name,
                address,
                owner_name or user["name"] or None,
                owner_phone,
                latitude,
                longitude,
                SUBSCRIPTION_PRICE_USD,
                initial_status,
                sub["current_period_end"] if sub else None,
                logo_filename,
                now_iso(),
            ),
        )
        db.commit()
        flash("Restaurant créé. Ajoutez vos plats.", "success")
        return redirect(url_for("restaurant", restaurant_id=cur.lastrowid))

    prefill = {
        "owner_name": user["name"] or "",
        "owner_phone": user["phone"] or "",
        "latitude": user["latitude"] if user["latitude"] is not None else "",
        "longitude": user["longitude"] if user["longitude"] is not None else "",
    }
    return render_template(
        "create_restaurant.html",
        form=prefill,
        plan=plan,
        max_restaurants=max_restaurants,
        restaurant_count=restaurant_count,
        limit_reached=False,
    )


@app.route("/restaurants/<int:restaurant_id>/menu/new", methods=["GET", "POST"])
@role_required(ROLE_OWNER)
def add_menu_item(restaurant_id):
    resto = get_restaurant_or_404(restaurant_id)
    if resto is None:
        flash("Restaurant introuvable.", "error")
        return redirect(url_for("index"))
    guard = require_owner_of(resto)
    if guard is not None:
        return guard

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        category = request.form.get("category", "").strip() or "Plats"
        if category not in MENU_CATEGORIES:
            category = "Autres"
        price_raw = request.form.get("price", "").strip()
        image = request.files.get("image")
        size_rows = _read_sizes_from_form(request.form)
        extra_rows = _read_extras_from_form(request.form, request.files)

        errors = []
        if not name:
            errors.append("Le nom du plat est obligatoire.")
        price_currency = get_currency()
        try:
            price_cents, price_amount = parse_price(price_raw, price_currency)
        except ValueError:
            price_cents, price_amount = 0, 0
            errors.append("Le prix doit etre un nombre (ex. 9.99).")

        image_filename = None
        if image and image.filename:
            original = secure_filename(image.filename)
            ext = original.rsplit(".", 1)[-1].lower() if "." in original else ""
            if ext not in ALLOWED_IMAGE_EXTENSIONS:
                errors.append("Format d'image non supporte (png, jpg, jpeg, webp, gif).")
        for extra in extra_rows:
            fichier = extra["image"]
            if fichier is not None and fichier.filename:
                ext = secure_filename(fichier.filename).rsplit(".", 1)[-1].lower()
                if ext not in ALLOWED_IMAGE_EXTENSIONS:
                    errors.append("Format d'image d'ingrédient non supporté (png, jpg, jpeg, webp, gif).")
                    break

        if errors:
            for e in errors:
                flash(e, "error")
            return render_template(
                "add_menu_item.html", restaurant=resto, form=request.form,
                sizes=option_form_rows(size_rows), extras=option_form_rows(extra_rows),
            ), 400

        if image and image.filename:
            image_filename, image_error = save_menu_image(image)
            if image_error:
                flash(image_error, "error")
                return render_template(
                    "add_menu_item.html", restaurant=resto, form=request.form,
                    sizes=option_form_rows(size_rows), extras=option_form_rows(extra_rows),
                ), 400

        db = get_db()
        cur = db.execute(
            """INSERT INTO menu_items
                   (restaurant_id, name, description, category, price_cents,
                    price_currency, price_amount, image_filename, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                restaurant_id,
                name,
                description or None,
                category,
                price_cents,
                price_currency,
                price_amount,
                image_filename,
                now_iso(),
            ),
        )
        item_id = cur.lastrowid
        _save_sizes(db, item_id, size_rows)
        for message in _save_extras(db, item_id, extra_rows):
            flash(message, "error")
        db.commit()
        flash("Plat ajoute.", "success")
        return redirect(url_for("restaurant", restaurant_id=restaurant_id) + f"#item-{item_id}")

    return render_template("add_menu_item.html", restaurant=resto, form={}, sizes=[], extras=[])


def _price_form_value(item, currency):
    """Prix d'un plat pre-rempli pour un champ de formulaire."""
    minor = item_price_minor(item, currency)
    value = minor / 100 if currency == "USD" else minor
    return f"{value:.2f}" if currency == "USD" else str(int(value))


@app.route("/menu-items/<int:item_id>/edit", methods=["GET", "POST"])
@role_required(ROLE_OWNER)
def edit_menu_item(item_id):
    """Modifie un plat (nom, description, categorie, prix, image)."""
    item = _get_menu_item(item_id)
    if item is None:
        flash("Plat introuvable.", "error")
        return redirect(url_for("owner_dashboard"))
    resto = get_restaurant_or_404(item["restaurant_id"])
    guard = require_owner_of(resto)
    if guard is not None:
        return guard

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        category = request.form.get("category", "").strip() or "Plats"
        if category not in MENU_CATEGORIES:
            category = "Autres"
        price_raw = request.form.get("price", "").strip()
        image = request.files.get("image")
        size_rows = _read_sizes_from_form(request.form)
        extra_rows = _read_extras_from_form(request.form, request.files)

        errors = []
        if not name:
            errors.append("Le nom du plat est obligatoire.")
        price_currency = get_currency()
        try:
            price_cents, price_amount = parse_price(price_raw, price_currency)
        except ValueError:
            price_cents, price_amount = 0, 0
            errors.append("Le prix doit etre un nombre (ex. 9.99).")
        if image and image.filename:
            ext = secure_filename(image.filename).rsplit(".", 1)[-1].lower()
            if ext not in ALLOWED_IMAGE_EXTENSIONS:
                errors.append("Format d'image non supporte (png, jpg, jpeg, webp, gif).")
        for extra in extra_rows:
            fichier = extra["image"]
            if fichier is not None and fichier.filename:
                ext = secure_filename(fichier.filename).rsplit(".", 1)[-1].lower()
                if ext not in ALLOWED_IMAGE_EXTENSIONS:
                    errors.append("Format d'image d'ingrédient non supporté (png, jpg, jpeg, webp, gif).")
                    break

        if errors:
            for e in errors:
                flash(e, "error")
            return render_template(
                "add_menu_item.html",
                restaurant=resto,
                menu_item=item,
                form=request.form,
                sizes=option_form_rows(size_rows),
                extras=option_form_rows(extra_rows),
            ), 400

        image_filename = item["image_filename"]
        if image and image.filename:
            new_filename, image_error = save_menu_image(image)
            if image_error:
                flash(image_error, "error")
                return render_template(
                    "add_menu_item.html",
                    restaurant=resto,
                    menu_item=item,
                    form=request.form,
                    sizes=option_form_rows(size_rows),
                    extras=option_form_rows(extra_rows),
                ), 400
            delete_menu_image(item)
            image_filename = new_filename

        db = get_db()
        db.execute(
            """UPDATE menu_items
               SET name = ?, description = ?, category = ?, price_cents = ?,
                   price_currency = ?, price_amount = ?, image_filename = ?
               WHERE id = ?""",
            (
                name,
                description or None,
                category,
                price_cents,
                price_currency,
                price_amount,
                image_filename,
                item_id,
            ),
        )
        _save_sizes(db, item_id, size_rows)
        for message in _save_extras(db, item_id, extra_rows):
            flash(message, "error")
        db.commit()
        flash("Plat modifie.", "success")
        return redirect(url_for("restaurant", restaurant_id=resto["id"]) + f"#item-{item_id}")

    form = {
        "name": item["name"],
        "description": item["description"] or "",
        "category": item["category"] or "Plats",
        "price": _price_form_value(item, get_currency()),
    }
    return render_template(
        "add_menu_item.html", restaurant=resto, menu_item=item, form=form,
        sizes=option_form_rows(get_item_sizes(item_id)),
        extras=option_form_rows(get_item_extras(item_id)),
    )


@app.route("/menu-items/<int:item_id>/delete", methods=["POST"])
@role_required(ROLE_OWNER)
def delete_menu_item(item_id):
    """Supprime un plat et son image sur disque."""
    item = _get_menu_item(item_id)
    if item is None:
        flash("Plat introuvable.", "error")
        return redirect(url_for("owner_dashboard"))
    resto = get_restaurant_or_404(item["restaurant_id"])
    guard = require_owner_of(resto)
    if guard is not None:
        return guard

    delete_menu_image(item)
    db = get_db()
    for extra in get_item_extras(item_id):
        delete_extra_image(extra)
    db.execute("DELETE FROM menu_items WHERE id = ?", (item_id,))
    db.commit()
    flash("Plat supprime.", "success")
    return redirect(url_for("restaurant", restaurant_id=resto["id"]))


# --- Routes : images des plats (affichage + export) -------------------------
def _get_menu_item(item_id):
    return get_db().execute("SELECT * FROM menu_items WHERE id = ?", (item_id,)).fetchone()


def _menu_item_visible(item):
    """Image d'un plat visible si son restaurant est actif (ou pour son proprietaire)."""
    if item is None:
        return False
    resto = get_restaurant_or_404(item["restaurant_id"])
    if resto is None:
        return False
    viewer = current_user()
    if viewer is not None and resto["owner_id"] == viewer["id"]:
        return True
    return restaurant_publicly_available(resto)


@app.route("/menu-items/<int:item_id>/image")
def menu_item_image(item_id):
    forbid_admin()
    item = _get_menu_item(item_id)
    if not _menu_item_visible(item) or not menu_item_image_exists(item):
        flash("Image introuvable.", "error")
        return redirect(url_for("index"))
    return image_response(item["image_filename"])


@app.route("/menu-items/<int:item_id>/image/download")
def menu_item_image_download(item_id):
    forbid_admin()
    item = _get_menu_item(item_id)
    if not _menu_item_visible(item) or not menu_item_image_exists(item):
        flash("Image introuvable.", "error")
        return redirect(url_for("index"))
    ext = item["image_filename"].rsplit(".", 1)[-1].lower()
    base = secure_filename(item["name"]) or "plat"
    download_name = f"{base}-{item['id']}.{ext}"
    return image_response(
        item["image_filename"], as_attachment=True, download_name=download_name
    )


@app.route("/extras/<int:extra_id>/image")
def menu_extra_image(extra_id):
    """Image d'un ingredient (meme visibilite que les images de plats)."""
    forbid_admin()
    db = get_db()
    extra = db.execute(
        "SELECT * FROM menu_item_extras WHERE id = ?", (extra_id,)
    ).fetchone()
    item = _get_menu_item(extra["menu_item_id"]) if extra is not None else None
    if (
        not _menu_item_visible(item)
        or not extra["image_filename"]
        or not storage.exists(extra["image_filename"], UPLOAD_FOLDER)
    ):
        flash("Image introuvable.", "error")
        return redirect(url_for("index"))
    return image_response(extra["image_filename"])


@app.route("/restaurants/<int:restaurant_id>/images")
@role_required(ROLE_OWNER)
def restaurant_images(restaurant_id):
    resto = get_restaurant_or_404(restaurant_id)
    if resto is None:
        flash("Restaurant introuvable.", "error")
        return redirect(url_for("index"))
    guard = require_owner_of(resto)
    if guard is not None:
        return guard
    items = get_db().execute(
        """SELECT * FROM menu_items
           WHERE restaurant_id = ? AND image_filename IS NOT NULL
           ORDER BY id""",
        (restaurant_id,),
    ).fetchall()
    items = [it for it in items if menu_item_image_exists(it)]
    return render_template("restaurant_images.html", restaurant=resto, items=items)


@app.route("/restaurants/<int:restaurant_id>/images/export.zip")
@role_required(ROLE_OWNER)
def restaurant_images_zip(restaurant_id):
    resto = get_restaurant_or_404(restaurant_id)
    if resto is None:
        flash("Restaurant introuvable.", "error")
        return redirect(url_for("index"))
    guard = require_owner_of(resto)
    if guard is not None:
        return guard

    items = get_db().execute(
        """SELECT * FROM menu_items
           WHERE restaurant_id = ? AND image_filename IS NOT NULL
           ORDER BY id""",
        (restaurant_id,),
    ).fetchall()

    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for it in items:
            data = storage.read(it["image_filename"], UPLOAD_FOLDER)
            if data is None:
                continue
            ext = it["image_filename"].rsplit(".", 1)[-1].lower()
            base = secure_filename(it["name"]) or "plat"
            archive.writestr(f"{it['id']}-{base}.{ext}", data)
    buffer.seek(0)

    resto_slug = secure_filename(resto["name"]) or "restaurant"
    return Response(
        buffer.read(),
        mimetype="application/zip",
        headers={"Content-Disposition": f'attachment; filename="images-{resto_slug}.zip"'},
    )


# --- Routes : restaurant + commande -----------------------------------------
@app.route("/restaurants/<int:restaurant_id>")
def restaurant(restaurant_id):
    forbid_admin()
    resto = get_restaurant_or_404(restaurant_id)
    if resto is None:
        flash("Restaurant introuvable.", "error")
        return redirect(url_for("index"))
    viewer = current_user()
    if (viewer is None or resto["owner_id"] != viewer["id"]) and not restaurant_publicly_available(resto):
        flash("Ce restaurant n'est pas disponible pour le moment.", "error")
        return redirect(url_for("restaurants"))

    db = get_db()
    q = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    sort = request.args.get("sort", "").strip()
    if sort not in SORT_OPTIONS:
        sort = ""

    sql = "SELECT * FROM menu_items WHERE restaurant_id = ?"
    params = [restaurant_id]
    if q:
        like = f"%{q}%"
        sql += " AND (LOWER(name) LIKE LOWER(?) OR LOWER(description) LIKE LOWER(?))"
        params += [like, like]
    if category:
        sql += " AND category = ?"
        params.append(category)
    order_by = {
        "price_asc": "price_cents ASC, name COLLATE NOCASE",
        "price_desc": "price_cents DESC, name COLLATE NOCASE",
        "name": "name COLLATE NOCASE",
    }.get(sort, "id")
    sql += f" ORDER BY {order_by}"
    items = db.execute(sql, params).fetchall()

    categories = [
        row["category"]
        for row in db.execute(
            """SELECT DISTINCT category FROM menu_items
               WHERE restaurant_id = ? AND category IS NOT NULL AND category <> ''
               ORDER BY category""",
            (restaurant_id,),
        ).fetchall()
    ]
    total_items = db.execute(
        "SELECT COUNT(*) AS n FROM menu_items WHERE restaurant_id = ?", (restaurant_id,)
    ).fetchone()["n"]

    user = current_user()
    is_owner = user is not None and resto["owner_id"] == user["id"]
    item_options = item_options_for(items)
    return render_template(
        "restaurant.html",
        restaurant=resto,
        items=items,
        is_owner=is_owner,
        total_items=total_items,
        categories=categories,
        q=q,
        selected_category=category,
        sort=sort,
        item_options=item_options,
        sheet_data=sheet_items_data(items, item_options),
    )


@app.route("/restaurants/<int:restaurant_id>/edit", methods=["GET", "POST"])
@role_required(ROLE_OWNER)
def edit_restaurant(restaurant_id):
    """Modifie les informations d'un restaurant (proprietaire uniquement)."""
    resto = get_restaurant_or_404(restaurant_id)
    if resto is None:
        flash("Restaurant introuvable.", "error")
        return redirect(url_for("index"))
    guard = require_owner_of(resto)
    if guard is not None:
        return guard

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        address = request.form.get("address", "").strip()
        owner_name = request.form.get("owner_name", "").strip()
        owner_phone, phone_error = clean_phone(request.form.get("owner_phone", ""))
        maps_address = request.form.get("maps_address", "").strip()
        if maps_address:
            latitude, longitude, coord_error = parse_maps_location(maps_address)
        else:
            latitude, longitude, coord_error = parse_coordinates(request.form)

        logo = request.files.get("logo")
        has_new_logo = bool(logo and logo.filename)
        remove_logo = request.form.get("remove_logo") == "1"

        errors = []
        if has_new_logo:
            _, logo_error = _validate_image_file(logo)
            if logo_error:
                errors.append(logo_error)
        if phone_error:
            errors.append(phone_error)
        if coord_error:
            errors.append(coord_error)
        if not name:
            errors.append("Le nom du restaurant est obligatoire.")
        if not address:
            errors.append("L'adresse du restaurant est obligatoire.")
        if not owner_phone and not phone_error:
            errors.append("Votre numero de telephone (proprietaire) est obligatoire.")
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("edit_restaurant.html", restaurant=resto, form=request.form), 400

        new_logo_filename = resto["logo_filename"]
        if has_new_logo:
            uploaded_logo, save_error = save_restaurant_logo(logo)
            if save_error:
                flash(save_error, "error")
                return render_template("edit_restaurant.html", restaurant=resto, form=request.form), 400
            new_logo_filename = uploaded_logo
        elif remove_logo:
            new_logo_filename = None

        db = get_db()
        db.execute(
            """UPDATE restaurants
               SET name = ?, address = ?, owner_name = ?, owner_phone = ?,
                   latitude = ?, longitude = ?, logo_filename = ?
               WHERE id = ?""",
            (name, address, owner_name or None, owner_phone, latitude, longitude,
             new_logo_filename, restaurant_id),
        )
        db.commit()
        if new_logo_filename != resto["logo_filename"]:
            delete_restaurant_logo(resto)
        flash("Restaurant modifie.", "success")
        return redirect(url_for("restaurant", restaurant_id=restaurant_id))

    form = {
        "name": resto["name"],
        "address": resto["address"],
        "owner_name": resto["owner_name"] or "",
        "owner_phone": resto["owner_phone"] or "",
        "latitude": resto["latitude"] if resto["latitude"] is not None else "",
        "longitude": resto["longitude"] if resto["longitude"] is not None else "",
    }
    return render_template("edit_restaurant.html", restaurant=resto, form=form)


@app.route("/restaurants/<int:restaurant_id>/logo")
def restaurant_logo(restaurant_id):
    """Logo du restaurant, ou image "assiette" par defaut s'il n'y en a pas."""
    resto = get_restaurant_or_404(restaurant_id)
    if resto is not None and restaurant_logo_available(resto):
        viewer = current_user()
        is_owner = viewer is not None and resto["owner_id"] == viewer["id"]
        if is_owner or restaurant_publicly_available(resto):
            return image_response(resto["logo_filename"])
    return send_from_directory(app.static_folder, FOOD_ICONS["assiette"])


@app.route("/restaurants/<int:restaurant_id>/map")
def restaurant_map(restaurant_id):
    """Affiche la localisation du restaurant sur une carte."""
    forbid_admin()
    resto = get_restaurant_or_404(restaurant_id)
    if resto is None:
        flash("Restaurant introuvable.", "error")
        return redirect(url_for("index"))
    # Meme controle que la page restaurant : pas de fuite d'adresse si
    # l'abonnement est inactif (sauf pour le proprietaire connecte).
    viewer = current_user()
    is_owner = viewer is not None and resto["owner_id"] == viewer["id"]
    if not is_owner and not restaurant_publicly_available(resto):
        flash("Ce restaurant n'est pas disponible pour le moment.", "error")
        return redirect(url_for("restaurants"))
    coords = restaurant_coords(resto)
    query = restaurant_map_query(resto)
    q = quote_plus(query)
    if coords:
        maps_link = f"https://www.google.com/maps/search/?api=1&query={coords[0]},{coords[1]}"
        osm_link = (
            f"https://www.openstreetmap.org/?mlat={coords[0]}&mlon={coords[1]}"
            f"#map=17/{coords[0]}/{coords[1]}"
        )
    else:
        maps_link = f"https://www.google.com/maps/search/?api=1&query={q}"
        osm_link = f"https://www.openstreetmap.org/search?query={q}"
    return render_template(
        "restaurant_map.html",
        restaurant=resto,
        coords=coords,
        map_query=query,
        map_embed_url=f"https://www.google.com/maps?q={q}&output=embed",
        maps_link=maps_link,
        osm_link=osm_link,
    )


def _store_order(
    restaurant_id,
    resto,
    order_items,
    customer_name,
    customer_phone,
    delivery_address=None,
    currency=None,
):
    """Enregistre une commande, ses lignes, et notifie le proprietaire.

    `order_items` : liste de dicts {menu_item_id, name, price_cents, qty,
    price_currency, price_amount, size_label, extras_label} ou price_cents et
    price_amount sont le prix UNITAIRE (plat + options).
    `currency` : devise de la commande (celle de la session au moment de l'achat).
    Retourne l'identifiant de la commande creee.
    """
    db = get_db()
    user = current_user()
    currency = currency or get_currency()
    total_cents = 0
    total_amount = 0
    for it in order_items:
        qty = it["qty"]
        unit_cents = it["price_cents"]
        unit_currency = it["price_currency"] or "USD"
        unit_saved = it["price_amount"] if it["price_amount"] is not None else unit_cents
        unit_amount = convert_minor(unit_saved, unit_currency, currency)
        it["unit_currency"] = currency
        it["unit_amount"] = unit_amount
        total_cents += unit_cents * qty
        total_amount += unit_amount * qty

    cur = db.execute(
        """INSERT INTO orders
               (restaurant_id, customer_user_id, customer_name, customer_phone,
                delivery_address, currency, total_cents, total_amount, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            restaurant_id,
            user["id"],
            customer_name,
            customer_phone,
            delivery_address,
            currency,
            total_cents,
            total_amount,
            now_iso(),
        ),
    )
    order_id = cur.lastrowid

    for it in order_items:
        db.execute(
            """INSERT INTO order_items
                   (order_id, menu_item_id, name, price_cents, price_currency,
                    price_amount, quantity, size_label, extras_label,
                    unit_currency, unit_amount)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                order_id,
                it["menu_item_id"],
                it["name"],
                it["price_cents"],
                it["price_currency"],
                it["price_amount"],
                it["qty"],
                it.get("size_label"),
                it.get("extras_label"),
                it["unit_currency"],
                it["unit_amount"],
            ),
        )

    order = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    saved_items = db.execute(
        "SELECT * FROM order_items WHERE order_id = ? ORDER BY id", (order_id,)
    ).fetchall()

    notify_owner(db, order, resto, saved_items)
    try:
        schedule_order_notifications(db, order, resto)
    except Exception as exc:
        app.logger.warning("Planification notification ignorée : %s", exc)
    db.commit()
    try:
        kick_notifications_dispatch(db)
    except Exception as exc:
        app.logger.warning("Déclenchement notifications ignoré : %s", exc)
    return order_id


# --- Routes : panier --------------------------------------------------------
@app.route("/restaurants/<int:restaurant_id>/cart")
def cart(restaurant_id):
    forbid_admin()
    resto = get_restaurant_or_404(restaurant_id)
    if resto is None:
        flash("Restaurant introuvable.", "error")
        return redirect(url_for("index"))
    if not restaurant_publicly_available(resto):
        flash("Ce restaurant n'est pas disponible pour le moment : panier refusé.", "error")
        return redirect(url_for("restaurants"))
    lines, total, count = cart_lines(restaurant_id)
    return render_template(
        "cart.html",
        restaurant=resto,
        lines=lines,
        total_cents=total,
        total_display=sum(line["display_total"] for line in lines),
        item_count=count,
    )


@app.route("/restaurants/<int:restaurant_id>/cart/add", methods=["POST"])
def cart_add(restaurant_id):
    forbid_admin()
    resto = get_restaurant_or_404(restaurant_id)
    if resto is None:
        flash("Restaurant introuvable.", "error")
        return redirect(url_for("index"))
    if not restaurant_publicly_available(resto):
        message = "Ce restaurant n'est pas disponible pour le moment : commande impossible."
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"ok": False, "message": message}), 409
        flash(message, "error")
        return redirect(url_for("restaurants"))

    item_id = _as_int(request.form.get("item_id"))
    qty = max(1, min(99, _as_int(request.form.get("qty"), 1) or 1))
    db = get_db()
    item = db.execute(
        "SELECT * FROM menu_items WHERE id = ? AND restaurant_id = ?",
        (item_id, restaurant_id),
    ).fetchone()
    if item is None:
        flash("Plat introuvable.", "error")
        return redirect(url_for("restaurant", restaurant_id=restaurant_id))

    # Tailles / ingredients : valides contre la base, jamais contre le navigateur.
    sizes = get_item_sizes(item_id)
    extras = get_item_extras(item_id)
    size_id = _as_int(request.form.get("size_id")) or None
    chosen_extras = sorted({
        _as_int(x) for x in request.form.getlist("extra_ids") if _as_int(x)
    })
    if size_id is not None and size_id not in {s["id"] for s in sizes}:
        flash("Taille invalide pour ce plat.", "error")
        return redirect(url_for("restaurant", restaurant_id=restaurant_id) + "#menu")
    if size_id is None and sizes:
        size_id = next((s["id"] for s in sizes if s["is_default"]), sizes[0]["id"])
    if any(x not in {e["id"] for e in extras} for x in chosen_extras):
        flash("Ingrédient invalide pour ce plat.", "error")
        return redirect(url_for("restaurant", restaurant_id=restaurant_id) + "#menu")

    cart_data = get_cart()
    store = _cart_store(cart_data, restaurant_id)
    if not sizes and not extras:
        # Plat sans options : ancien format conserve ({item_id: quantite}).
        key = str(item_id)
        store[key] = min(99, _as_int(store.get(key)) + qty)
    else:
        key = _line_key(item_id, size_id, chosen_extras)
        existing = _line_data(store.get(key))
        old_qty = existing["qty"] if existing else 0
        store[key] = {
            "item_id": item_id,
            "size_id": size_id,
            "extras": chosen_extras,
            "qty": min(99, old_qty + qty),
        }
    save_cart(cart_data)

    # Le panneau de composition envoie une requete fetch : reponse JSON.
    if request.headers.get("X-Requested-With") == "fetch":
        lines, total, count = cart_lines(restaurant_id)
        line = next((entry for entry in lines if entry["key"] == key), None)
        return jsonify({
            "ok": True,
            "cart_count": cart_count(),
            "item_count": count,
            "total_cents": total,
            "total_display": fmt_amount(
                sum(entry["display_total"] for entry in lines), get_currency()
            ),
            "unit_display": (
                fmt_amount(line["unit_display"], get_currency()) if line else None
            ),
            "line_qty": line["qty"] if line else None,
            "currency": get_currency(),
            "message": f"« {item['name']} » ajouté au panier.",
        })

    flash(f"« {item['name']} » a ete ajoute au panier.", "success")
    return redirect(url_for("restaurant", restaurant_id=restaurant_id) + "#menu")


@app.route("/restaurants/<int:restaurant_id>/cart/update", methods=["POST"])
def cart_update(restaurant_id):
    forbid_admin()
    resto = get_restaurant_or_404(restaurant_id)
    if resto is None:
        flash("Restaurant introuvable.", "error")
        return redirect(url_for("index"))
    if not restaurant_publicly_available(resto):
        flash("Ce restaurant n'est pas disponible pour le moment : panier refusé.", "error")
        return redirect(url_for("restaurants"))

    line_key = request.form.get("line_key", "").strip()
    item_id = _as_int(request.form.get("item_id"))
    qty = _as_int(request.form.get("qty"), 0)
    cart_data = get_cart()
    store = _cart_store(cart_data, restaurant_id)
    target = None
    if line_key:
        target = line_key if line_key in store else None
    elif item_id:
        legacy = str(item_id)
        if legacy in store:
            target = legacy
        else:
            target = next(
                (
                    key for key, value in store.items()
                    if (_line_data(value) or {}).get("item_id") == item_id
                    or _as_int(str(key).split(":")[0]) == item_id
                ),
                None,
            )
    if target is not None:
        if qty <= 0:
            store.pop(target, None)
        else:
            line = _line_data(store.get(target))
            if line:
                line["qty"] = min(99, qty)
                store[target] = line
            else:
                store[target] = min(99, qty)  # ancien format {item_id: qty}
    save_cart(cart_data)
    flash("Panier mis a jour.", "success")
    return redirect(url_for("cart", restaurant_id=restaurant_id))


@app.route("/restaurants/<int:restaurant_id>/cart/clear", methods=["POST"])
def cart_clear(restaurant_id):
    forbid_admin()
    resto = get_restaurant_or_404(restaurant_id)
    if resto is not None and not restaurant_publicly_available(resto):
        flash("Ce restaurant n'est pas disponible pour le moment : panier refusé.", "error")
        return redirect(url_for("restaurants"))
    cart_data = get_cart()
    cart_data.pop(str(restaurant_id), None)
    save_cart(cart_data)
    flash("Panier vide.", "success")
    return redirect(url_for("restaurant", restaurant_id=restaurant_id))


@app.route("/restaurants/<int:restaurant_id>/checkout", methods=["POST"])
@login_required
def checkout(restaurant_id):
    resto = get_restaurant_or_404(restaurant_id)
    if resto is None:
        flash("Restaurant introuvable.", "error")
        return redirect(url_for("index"))

    if not restaurant_publicly_available(resto):
        flash(
            "Ce restaurant n'est pas disponible pour le moment : commande refusée "
            "(abonnement du restaurant suspendu ou expiré).",
            "error",
        )
        return redirect(url_for("restaurants"))

    lines, _total, _count = cart_lines(restaurant_id)
    if not lines:
        flash("Votre panier est vide.", "error")
        return redirect(url_for("cart", restaurant_id=restaurant_id))

    user = current_user()
    if user["role"] == ROLE_OWNER:
        flash("Les comptes propriétaires ne peuvent pas passer de commande.", "error")
        return redirect(url_for("cart", restaurant_id=restaurant_id))

    customer_name = request.form.get("customer_name", "").strip() or user["name"]
    customer_phone, phone_error = clean_phone(
        request.form.get("customer_phone", "").strip() or user["phone"] or ""
    )
    if phone_error:
        flash(phone_error, "error")
        return redirect(url_for("cart", restaurant_id=restaurant_id))
    delivery_address = request.form.get("delivery_address", "").strip()
    if not delivery_address:
        flash("L'adresse de livraison est obligatoire.", "error")
        return redirect(url_for("cart", restaurant_id=restaurant_id))

    order_items = []
    for line in lines:
        item = line["item"]
        price_currency, price_amount = _item_price_fields(item)
        # Supplements ajoutes au prix d'origine, sans perte dans sa devise.
        options = ([line["size"]] if line["size"] is not None else []) + list(line["extras"])
        for option in options:
            cur, amount = _item_price_fields(option)
            price_amount += convert_minor(amount, cur, price_currency)
        order_items.append({
            "menu_item_id": item["id"],
            "name": item["name"],
            "price_cents": line["unit_cents"],
            "qty": line["qty"],
            "price_currency": price_currency,
            "price_amount": price_amount,
            "size_label": line["size_label"],
            "extras_label": line["extras_label"],
        })
    order_id = _store_order(
        restaurant_id,
        resto,
        order_items,
        customer_name,
        customer_phone,
        delivery_address,
        currency=get_currency(),
    )

    cart_data = get_cart()
    cart_data.pop(str(restaurant_id), None)
    save_cart(cart_data)

    flash("Commande confirmée. Le paiement se règle directement auprès du restaurant.", "success")
    return redirect(url_for("invoice", order_id=order_id))


@app.route("/restaurants/<int:restaurant_id>/order", methods=["POST"])
@login_required
def place_order(restaurant_id):
    """Ancien flux direct (formulaire de quantites) : conserve pour compatibilite."""
    db = get_db()
    resto = get_restaurant_or_404(restaurant_id)
    if resto is None:
        flash("Restaurant introuvable.", "error")
        return redirect(url_for("index"))

    if not restaurant_publicly_available(resto):
        flash(
            "Ce restaurant n'est pas disponible pour le moment : commande refusée "
            "(abonnement du restaurant suspendu ou expiré).",
            "error",
        )
        return redirect(url_for("restaurants"))

    user = current_user()
    if user["role"] == ROLE_OWNER:
        flash("Les comptes propriétaires ne peuvent pas passer de commande.", "error")
        return redirect(url_for("restaurant", restaurant_id=restaurant_id))

    items = db.execute(
        "SELECT * FROM menu_items WHERE restaurant_id = ? ORDER BY id", (restaurant_id,)
    ).fetchall()

    order_items = []
    for it in items:
        qty = min(99, _as_int(request.form.get(f"qty_{it['id']}", "0")))
        if qty > 0:
            price_currency, price_amount = _item_price_fields(it)
            order_items.append({
                "menu_item_id": it["id"],
                "name": it["name"],
                "price_cents": it["price_cents"],
                "qty": qty,
                "price_currency": price_currency,
                "price_amount": price_amount,
                "size_label": None,
                "extras_label": None,
            })

    if not order_items:
        flash("Choisissez au moins un plat (quantite >= 1).", "error")
        return redirect(url_for("restaurant", restaurant_id=restaurant_id))

    customer_name = request.form.get("customer_name", "").strip() or user["name"]
    customer_phone, phone_error = clean_phone(
        request.form.get("customer_phone", "").strip() or user["phone"] or ""
    )
    if phone_error:
        flash(phone_error, "error")
        return redirect(url_for("restaurant", restaurant_id=restaurant_id))
    delivery_address = request.form.get("delivery_address", "").strip()
    if not delivery_address:
        flash("L'adresse de livraison est obligatoire.", "error")
        return redirect(url_for("restaurant", restaurant_id=restaurant_id))

    order_id = _store_order(
        restaurant_id,
        resto,
        order_items,
        customer_name,
        customer_phone,
        delivery_address,
        currency=get_currency(),
    )
    flash("Commande enregistree. Votre facture est prete.", "success")
    return redirect(url_for("invoice", order_id=order_id))


# --- Routes : facture -------------------------------------------------------
def _invoice_or_redirect(order_id):
    details = get_order_details(order_id)
    if details is None:
        flash("Commande introuvable.", "error")
        return None, redirect(url_for("index"))
    if not order_access_allowed(details):
        flash("Acces a cette facture refuse.", "error")
        return None, redirect(url_for("index"))
    return details, None


@app.route("/orders/<int:order_id>/invoice")
@login_required
def invoice(order_id):
    details, redir = _invoice_or_redirect(order_id)
    if redir is not None:
        return redir
    user = current_user()
    if user and user["role"] == ROLE_OWNER and details["restaurant"]["owner_id"] == user["id"]:
        acknowledge_order(get_db(), order_id, owner_id=user["id"])
    return render_template(
        "invoice.html",
        **details,
        download=False,
        wa_invoice_url=whatsapp_invoice_url(details),
    )


@app.route("/orders/<int:order_id>/invoice/download")
@login_required
def invoice_download_pdf(order_id):
    details, redir = _invoice_or_redirect(order_id)
    if redir is not None:
        return redir
    pdf = build_invoice_pdf(details)
    filename = f"facture-{details['invoice_number']}.pdf"
    return Response(
        pdf,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/orders/<int:order_id>/invoice/download.html")
@login_required
def invoice_download_html(order_id):
    details, redir = _invoice_or_redirect(order_id)
    if redir is not None:
        return redir
    html = render_template("invoice.html", **details, download=True)
    filename = f"facture-{details['invoice_number']}.html"
    return Response(
        html,
        mimetype="text/html",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --- Routes : suivi des commandes -------------------------------------------
@app.route("/orders")
@login_required
def my_orders():
    """Suivi des commandes du client connecte."""
    user = current_user()
    if user["role"] == ROLE_OWNER:
        return redirect(url_for("owner_dashboard"))
    orders = get_db().execute(
        """SELECT o.*, r.name AS restaurant_name
           FROM orders o JOIN restaurants r ON r.id = o.restaurant_id
           WHERE o.customer_user_id = ?
           ORDER BY o.created_at DESC, o.id DESC""",
        (user["id"],),
    ).fetchall()
    return render_template("orders.html", orders=orders)


@app.route("/orders/<int:order_id>/status", methods=["POST"])
@role_required(ROLE_OWNER)
def update_order_status(order_id):
    """Le proprietaire fait avancer le statut de la commande."""
    details = get_order_details(order_id)
    if details is None:
        flash("Commande introuvable.", "error")
        return redirect(url_for("owner_dashboard"))
    if details["restaurant"]["owner_id"] != current_user()["id"]:
        flash("Acces refuse.", "error")
        return redirect(url_for("owner_dashboard"))

    status = request.form.get("status", "").strip()
    if status not in ORDER_STATUSES:
        flash("Statut invalide.", "error")
        return redirect(url_for("owner_dashboard"))

    db = get_db()
    db.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
    db.commit()
    flash(
        f"Commande F-{order_id:06d} : statut « {ORDER_STATUSES[status]} ».",
        "success",
    )
    return redirect(url_for("owner_dashboard"))


# --- Routes : suivi livreur (lien WhatsApp, sans compte) -------------------
def _owner_order_or_redirect(order_id):
    """Commande + controle d'acces proprietaire ; renvoie (details, redirect)."""
    details = get_order_details(order_id)
    if details is None:
        flash("Commande introuvable.", "error")
        return None, redirect(url_for("owner_dashboard"))
    if details["restaurant"]["owner_id"] != current_user()["id"]:
        flash("Acces refuse.", "error")
        return None, redirect(url_for("owner_dashboard"))
    return details, None


@app.route("/orders/<int:order_id>/delivery-link", methods=["POST"])
@role_required(ROLE_OWNER)
def create_delivery_link(order_id):
    """Genere (si besoin) le lien de suivi partageable avec le livreur."""
    details, redir = _owner_order_or_redirect(order_id)
    if redir is not None:
        return redir
    db = get_db()
    if not details["order"]["delivery_token"]:
        db.execute(
            "UPDATE orders SET delivery_token = ? WHERE id = ?",
            (uuid.uuid4().hex, order_id),
        )
        db.commit()
        flash("Lien de suivi livreur cree.", "success")
    return redirect(url_for("delivery_share", order_id=order_id))


@app.route("/orders/<int:order_id>/delivery")
@role_required(ROLE_OWNER)
def delivery_share(order_id):
    """Page proprietaire : lien de suivi + envoi WhatsApp au livreur."""
    details, redir = _owner_order_or_redirect(order_id)
    if redir is not None:
        return redir
    token = details["order"]["delivery_token"]
    track_url = public_track_url(token) if token else None
    # Jeton de facture separe du suivi livreur. Il expire apres
    # INVOICE_LINK_TTL_DAYS jours : le proprietaire peut le regenerer
    # (formulaire POST ci-dessous, aucune ecriture sur un GET).
    invoice_token = details["order"]["invoice_token"]
    invoice_valid = bool(invoice_token) and invoice_link_valid(details["order"])
    invoice_url = (
        public_url("invoice_pdf_public", token=invoice_token) if invoice_valid else None
    )
    return render_template(
        "delivery_share.html",
        **details,
        track_url=track_url,
        invoice_url=invoice_url,
        invoice_valid=invoice_valid,
        invoice_expires_at=details["order"]["invoice_token_expires_at"],
        invoice_ttl_days=INVOICE_LINK_TTL_DAYS,
    )


@app.route("/orders/<int:order_id>/delivery-link/revoke", methods=["POST"])
@role_required(ROLE_OWNER)
def revoke_delivery_link(order_id):
    """Revoque le lien : l'ancien lien ne donne plus acces au suivi."""
    details, redir = _owner_order_or_redirect(order_id)
    if redir is not None:
        return redir
    db = get_db()
    db.execute("UPDATE orders SET delivery_token = NULL WHERE id = ?", (order_id,))
    db.commit()
    flash("Lien de suivi révoqué : l'ancien lien ne fonctionne plus.", "success")
    return redirect(url_for("delivery_share", order_id=order_id))


@app.route("/orders/<int:order_id>/invoice-link/regenerate", methods=["POST"])
@role_required(ROLE_OWNER)
def regenerate_invoice_link(order_id):
    """Regenere le lien public de facture (proprietaire du restaurant seulement)."""
    details, redir = _owner_order_or_redirect(order_id)
    if redir is not None:
        return redir
    db = get_db()
    issue_invoice_token(db, order_id)
    db.commit()
    flash("Lien de facture régénéré.", "success")
    return redirect(url_for("delivery_share", order_id=order_id))


@app.route("/orders/<int:order_id>/delivery-link/send", methods=["POST"])
@role_required(ROLE_OWNER)
def send_delivery_link(order_id):
    """Envoie le lien de suivi au livreur par WhatsApp (modele Utility)."""
    details, redir = _owner_order_or_redirect(order_id)
    if redir is not None:
        return redir
    token = details["order"]["delivery_token"]
    if not token:
        flash("Créez d'abord le lien de suivi.", "error")
        return redirect(url_for("delivery_share", order_id=order_id))
    phone, phone_error = clean_phone(request.form.get("courier_phone", ""))
    if phone_error:
        flash(phone_error, "error")
        return redirect(url_for("delivery_share", order_id=order_id))
    if not phone:
        flash("Indiquez le numéro WhatsApp du livreur.", "error")
        return redirect(url_for("delivery_share", order_id=order_id))
    if request.form.get("courier_consent") not in ("1", "on", "true", "yes"):
        flash(
            "Cochez « Le livreur accepte de recevoir ce message » pour l'envoi automatique. "
            "Le bouton WhatsApp manuel reste disponible.",
            "error",
        )
        return redirect(url_for("delivery_share", order_id=order_id))

    provider = get_message_provider()
    if not provider.is_configured:
        flash(
            "Aucun envoi automatique configuré (WhatsApp Cloud API) : "
            "utilisez le bouton WhatsApp.",
            "error",
        )
        return redirect(url_for("delivery_share", order_id=order_id))

    db = get_db()
    db.execute("UPDATE orders SET courier_phone = ? WHERE id = ?", (phone, order_id))
    owner_id = details["restaurant"]["owner_id"]
    quota_hit, _quota, _used = whatsapp_quota_reached(db, owner_id)
    row = create_delivery(
        db,
        owner_id=owner_id,
        kind="delivery_link",
        channel="whatsapp",
        order_id=order_id,
        status="skipped" if quota_hit else "scheduled",
        skip_reason="quota_reached" if quota_hit else None,
        scheduled_at=now_iso(),
        reset=True,
    )
    db.commit()
    if not quota_hit:
        process_due_deliveries(db, limit=5, now=now_iso())

    row = find_delivery(db, kind="delivery_link", channel="whatsapp", order_id=order_id)
    if row is not None and row["status"] == "skipped" and row["skip_reason"] == "quota_reached":
        flash(
            "Quota WhatsApp mensuel atteint : message non envoyé. "
            "Le push/in-app continue ; le bouton WhatsApp manuel reste disponible.",
            "error",
        )
        return redirect(url_for("delivery_share", order_id=order_id))
    if row is None or row["status"] == "failed":
        code = row["error_code"] if row is not None else None
        error_text = (
            row["error_message"] if row is not None else "Échec d'envoi de la notification."
        )
        suffix = f" (code {code})" if code else ""
        app.logger.warning(
            "[send_delivery_link] Notification non envoyée%s : %s", suffix, error_text
        )
        flash(
            f"Notification non envoyée{suffix} : {error_text} "
            "Le bouton WhatsApp manuel reste disponible.",
            "error",
        )
        return redirect(url_for("delivery_share", order_id=order_id))
    message_id = row["provider_message_id"] if row is not None else None
    flash(
        f"Lien de suivi envoyé au livreur par WhatsApp"
        + (f" ({message_id})." if message_id else "."),
        "success",
    )
    return redirect(url_for("delivery_share", order_id=order_id))


@app.route("/delivery/<token>")
def delivery_track(token):
    """Page publique du livreur : adresse sur la carte + sa localisation.

    Aucun compte n'est necessaire : le lien (jeton) suffit.
    """
    forbid_admin()
    db = get_db()
    order = db.execute(
        "SELECT * FROM orders WHERE delivery_token = ?", (token,)
    ).fetchone()
    if order is None:
        return render_template("delivery_track.html", order=None), 404
    # Plus d'acces aux donnees du client une fois la livraison terminee : 404.
    if order["status"] in ("delivered", "cancelled"):
        return render_template(
            "delivery_track.html",
            order=None,
            closed="Cette commande est livree ou annulee : le suivi est desactive.",
        ), 404
    restaurant = db.execute(
        "SELECT * FROM restaurants WHERE id = ?", (order["restaurant_id"],)
    ).fetchone()
    if restaurant is None:
        return render_template("delivery_track.html", order=None), 404
    address = order["delivery_address"] or f"{restaurant['name']}, {restaurant['address']}"
    q = quote_plus(address)
    items = db.execute(
        "SELECT * FROM order_items WHERE order_id = ? ORDER BY id", (order["id"],)
    ).fetchall()
    return render_template(
        "delivery_track.html",
        order=order,
        restaurant=restaurant,
        items=items,
        address=address,
        status_label=ORDER_STATUSES.get(order["status"], order["status"]),
        invoice_number=invoice_number(order),
        map_embed_url=f"https://www.google.com/maps?q={q}&output=embed",
        directions_url=f"https://www.google.com/maps/dir/?api=1&destination={q}",
        osm_link=f"https://www.openstreetmap.org/search?query={q}",
        total_label=fmt_amount(order_total_amount(order), order_currency(order)),
    )


@app.route("/invoice/<token>.pdf")
def invoice_pdf_public(token):
    """Facture PDF accessible sans compte via le jeton de facture.

    Jeton distinct du suivi livreur : revoquer l'un ne casse pas l'autre.
    """
    forbid_admin()
    db = get_db()
    order = db.execute(
        "SELECT * FROM orders WHERE invoice_token = ?", (token,)
    ).fetchone()
    details = get_order_details(order["id"]) if order is not None else None
    if details is None:
        return render_template("delivery_track.html", order=None), 404
    if not invoice_link_valid(order):
        return render_template(
            "delivery_track.html",
            order=None,
            closed=f"Ce lien de facture a expire (validite : {INVOICE_LINK_TTL_DAYS} jours).",
        ), 410
    pdf = build_invoice_pdf(details)
    filename = f"facture-{details['invoice_number']}.pdf"
    return Response(
        pdf,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --- Initialisation ---------------------------------------------------------
with app.app_context():
    init_db()


if __name__ == "__main__":
    app.run(debug=DEBUG)
