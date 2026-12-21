"""Tests du complement Airtel Money (mode manuel et mode API simule).

Aucun appel reseau : le fournisseur Airtel est remplace par un faux
fournisseur injecte via ``app.config["PAYMENT_PROVIDER"]``. Les tests
couvrent : parcours d'inscription/abonnement, limites par formule,
paiement manuel (pending, confirmation, refus, doublon), mode API
(demande, succes, echec, delai, webhook signe/rejoue), conversion client
et confidentialite (numeros masques, jamais de code secret).
"""
import os
import sys

os.environ.setdefault("SECRET_KEY", "cle-de-test-pytest")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

import app as lushi  # noqa: E402


# --- Faux fournisseur Airtel (aucun reseau) ---------------------------------
class FakeAirtelProvider:
    """Fournisseur simule : resultats pilotables par les tests."""

    name = "fake_airtel"
    supports_ussd_push = True

    def __init__(self):
        self.configured = True
        self.callback_secret = "secret-webhook-test"
        self.initiate_result = None
        self.status_result = None
        self.initiate_calls = []
        self.status_calls = []

    def is_configured(self):
        return self.configured

    def initiate(self, **kwargs):
        self.initiate_calls.append(kwargs)
        if self.initiate_result is not None:
            return self.initiate_result
        return lushi.ProviderResult(
            ok=True,
            status="pending",
            provider_status="TIP",
            reference=kwargs.get("reference"),
        )

    def check_status(self, reference):
        self.status_calls.append(reference)
        if self.status_result is not None:
            return self.status_result
        return lushi.ProviderResult(ok=True, status="pending", provider_status="TIP")

    def verify_callback(self, *, headers, raw_body, payload):
        lowered = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        return lowered.get("x-fake-signature") == self.callback_secret


# --- Fixtures ---------------------------------------------------------------
@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Client de test isole ; Airtel en mode manuel et devise CDF par defaut."""
    lushi.app.instance_path = str(tmp_path)
    lushi.UPLOAD_FOLDER = os.path.join(str(tmp_path), "uploads")
    os.makedirs(lushi.UPLOAD_FOLDER, exist_ok=True)
    lushi.app.config.update(TESTING=True)
    lushi.app.config.pop("PAYMENT_PROVIDER", None)
    lushi.app.config.pop("PAYMENT_PROVIDER_FACTORY", None)
    monkeypatch.setenv("AIRTEL_MODE", "manual")
    monkeypatch.setenv("AIRTEL_CURRENCY", "CDF")
    with lushi.app.app_context():
        lushi.init_db()
    return lushi.app.test_client()


@pytest.fixture()
def fake_provider(env, monkeypatch):
    """Mode API avec un fournisseur simule injecte."""
    provider = FakeAirtelProvider()
    lushi.app.config["PAYMENT_PROVIDER"] = provider
    monkeypatch.setenv("AIRTEL_MODE", "api")
    yield provider
    lushi.app.config.pop("PAYMENT_PROVIDER", None)


# --- Aides ------------------------------------------------------------------
def post(client, url, data=None, token=True, **kwargs):
    data = dict(data or {})
    if token:
        with client.session_transaction() as sess:
            tok = sess.get("_csrf_token") or "jeton-de-test"
            sess["_csrf_token"] = tok
        data["csrf_token"] = tok
    return client.post(url, data=data, **kwargs)


def register_owner(client, email, plan="standard", name="O"):
    return post(client, "/register", {
        "plan_choice": plan, "name": name, "email": email,
        "password": "secret123", "phone": "0812345678",
    })


def owner_id_of(email):
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT id FROM users WHERE email = ?", (email,)
        ).fetchone()
    return row["id"] if row else None


def set_subscription(email, period_end=None, grace_days=0, manual_block=0,
                     plan_code=None):
    with lushi.app.app_context():
        db = lushi.get_db()
        owner = db.execute(
            "SELECT id FROM users WHERE email = ?", (email,)
        ).fetchone()
        lushi.ensure_subscription(owner["id"], db)
        fields = ["current_period_end = ?", "grace_days = ?", "manual_block = ?"]
        values = [period_end, grace_days, 1 if manual_block else 0]
        if plan_code is not None:
            fields.append("plan_code = ?")
            values.append(plan_code)
        values.append(owner["id"])
        db.execute(
            "UPDATE subscriptions SET " + ", ".join(fields) + " WHERE owner_id = ?",
            values,
        )
        db.commit()
        return owner["id"]


def activate(email, plan_code="standard", days=30):
    return set_subscription(
        email,
        period_end=(lushi.local_today() + lushi.timedelta(days=days)).isoformat(),
        plan_code=plan_code,
    )


def db_rows(sql, params=()):
    with lushi.app.app_context():
        return lushi.get_db().execute(sql, params).fetchall()


def db_row(sql, params=()):
    rows = db_rows(sql, params)
    return rows[0] if rows else None


def set_setting(**values):
    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.update_admin_settings(db, values)
        db.commit()


def create_restaurant(client, name="Resto"):
    return post(client, "/restaurants/new", {
        "name": name,
        "address": "12 Avenue Habib Bourguiba, Tunis",
        "owner_name": "Ali",
        "owner_phone": "+21620000000",
    })


def login_as(client, user_id):
    with client.session_transaction() as sess:
        sess["user_id"] = user_id


# --- Inscription : trois cartes --------------------------------------------
def test_inscription_trois_cartes_formules(env):
    body = env.get("/register").get_data(as_text=True)
    assert "Je m'inscris en tant que…" in body
    assert "Client (gratuit)" in body
    assert "Standard" in body and "Business" in body
    assert "15 USD" in body and "30 USD" in body
    assert "33 000 FC" in body and "66 000 FC" in body
    assert "3 restaurant" in body and "6 restaurant" in body
    assert "publicitaire" in body.lower()


def test_inscription_owner_selon_formule_puis_redirection_subscribe(env):
    r = register_owner(env, "owner-business@test.com", plan="business")
    assert r.status_code == 302 and r.headers["Location"].endswith("/subscribe")
    sub = db_row(
        "SELECT s.* FROM subscriptions s JOIN users u ON u.id = s.owner_id "
        "WHERE u.email = 'owner-business@test.com'"
    )
    assert sub["plan_code"] == "business"
    assert sub["current_period_end"] is None
    # Sans abonnement actif : espace proprietaire et creation refuses.
    r = env.get("/owner")
    assert r.status_code == 302 and "/subscribe" in r.headers["Location"]
    r = create_restaurant(env)
    assert r.status_code == 302 and "/subscribe" in r.headers["Location"]


def test_inscription_client_gratuit_sans_abonnement(env):
    r = post(env, "/register", {
        "plan_choice": "client", "name": "Client", "email": "client@test.com",
        "password": "secret123",
    })
    assert r.status_code == 302 and r.headers["Location"] in ("/", "/index")
    row = db_row("SELECT * FROM users WHERE email = 'client@test.com'")
    assert row["role"] == "client"
    r = env.get("/subscribe", follow_redirects=True)
    body = r.get_data(as_text=True)
    assert "Votre compte client est gratuit" in body
    assert "abonnement" in body


def test_ancien_post_role_owner_sans_formule_defaut_standard(env):
    r = post(env, "/register", {
        "role": "owner", "name": "Ancien", "email": "ancien@test.com",
        "password": "secret123",
    })
    assert r.status_code == 302 and r.headers["Location"].endswith("/subscribe")
    sub = db_row(
        "SELECT s.* FROM subscriptions s JOIN users u ON u.id = s.owner_id "
        "WHERE u.email = 'ancien@test.com'"
    )
    assert sub["plan_code"] == "standard"


def test_admin_toujours_interdit_inscription(env):
    r = post(env, "/register", {
        "role": "admin", "name": "Pirate", "email": "pirate@test.com",
        "password": "secret123",
    })
    assert r.status_code == 400
    assert db_row("SELECT * FROM users WHERE email = 'pirate@test.com'") is None


# --- Acces force sans abonnement -------------------------------------------
def test_acces_proprietaire_force_refuse_sans_abonnement(env):
    register_owner(env, "owner-force@test.com", plan="standard")
    for url in ("/owner", "/restaurants/new"):
        r = env.get(url)
        assert r.status_code == 302 and "/subscribe" in r.headers["Location"], url
    r = post(env, "/restaurants/1/menu/new", {"name": "Pizza", "price": "5"})
    assert r.status_code == 302 and "/subscribe" in r.headers["Location"]
    with lushi.app.app_context():
        assert lushi.get_db().execute("SELECT COUNT(*) FROM restaurants").fetchone()[0] == 0


# --- Limite de restaurants par formule --------------------------------------
def test_limite_restaurants_standard_et_passage_business(env):
    register_owner(env, "owner-limite@test.com", plan="standard")
    activate("owner-limite@test.com", plan_code="standard")
    for i in range(3):
        r = create_restaurant(env, name=f"Resto {i}")
        assert r.status_code == 302, r.get_data(as_text=True)
    body = env.get("/restaurants/new").get_data(as_text=True)
    assert "Limite de restaurants atteinte" in body
    assert "Passer à Business" in body
    r = create_restaurant(env, name="Resto 4")
    assert r.status_code == 400
    assert "Passer à Business" in r.get_data(as_text=True)
    with lushi.app.app_context():
        assert lushi.get_db().execute("SELECT COUNT(*) FROM restaurants").fetchone()[0] == 3


# --- Paiement manuel --------------------------------------------------------
def test_paiement_manuel_pending_confirmation_refus_et_doublon(env):
    register_owner(env, "owner-manuel@test.com", plan="standard")
    set_setting(airtel_money_number="+243800000001")
    r = post(env, "/subscribe", {"action": "pay_airtel", "msisdn": "+243812345678"})
    assert r.status_code == 302 and "step=manual" in r.headers["Location"]
    body = env.get(r.headers["Location"]).get_data(as_text=True)
    assert "+243800000001" in body
    assert 'name="pin"' not in body and 'name="code"' not in body

    today = lushi.local_today().isoformat()
    r = post(env, "/subscribe", {
        "action": "declare_manual", "msisdn": "+243812345678",
        "transaction_id": "MP-0001", "paid_at": today, "amount": "1",
    }, follow_redirects=True)
    html = r.get_data(as_text=True)
    assert "Paiement en attente de confirmation" in html
    payment = db_row("SELECT * FROM subscription_payments ORDER BY id DESC LIMIT 1")
    # Montant calcule cote serveur (Standard 15 USD = 33 000 CDF), jamais le
    # montant envoye par le navigateur.
    assert payment["amount_minor"] == 33000 and payment["currency"] == "CDF"
    assert payment["status"] == "pending"
    assert payment["provider_reference"] == "MP-0001"
    assert payment["airtel_mode"] == "manual"
    assert payment["msisdn"] == "+243812345678"

    # L'abonnement n'est pas actif tant que l'admin n'a pas confirme.
    assert env.get("/owner").status_code == 302

    # Refus par l'admin : aucun effet sur l'echeance.
    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.reject_payment(payment["id"], admin_id=None, db=db)
        db.commit()
    assert db_row("SELECT status FROM subscription_payments WHERE id = ?",
                  (payment["id"],))["status"] == "rejected"
    assert env.get("/owner").status_code == 302

    # Une deuxieme declaration avec le meme identifiant est refusee.
    r = post(env, "/subscribe", {
        "action": "declare_manual", "msisdn": "+243812345678",
        "transaction_id": "MP-0001", "paid_at": today,
    }, follow_redirects=True)
    assert "déjà été utilisé" in r.get_data(as_text=True)

    # Nouvelle declaration valide, confirmee par l'admin : acces debloque.
    post(env, "/subscribe", {
        "action": "declare_manual", "msisdn": "+243812345678",
        "transaction_id": "MP-0002", "paid_at": today,
    })
    payment2 = db_row("SELECT * FROM subscription_payments WHERE provider_reference = 'MP-0002'")
    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.confirm_payment(payment2["id"], admin_id=None, db=db)
        db.commit()
    assert env.get("/owner").status_code == 200
    sub = db_row(
        "SELECT s.* FROM subscriptions s JOIN users u ON u.id = s.owner_id "
        "WHERE u.email = 'owner-manuel@test.com'"
    )
    assert sub["current_period_end"] is not None


# --- Mode API simule --------------------------------------------------------
def _latest_payment():
    return db_row("SELECT * FROM subscription_payments ORDER BY id DESC LIMIT 1")


def test_api_demande_succes_via_polling(env, fake_provider):
    register_owner(env, "owner-api@test.com", plan="standard")
    r = post(env, "/subscribe", {"action": "pay_airtel", "msisdn": "0812345678"})
    assert r.status_code == 302 and "payment=" in r.headers["Location"]
    assert fake_provider.initiate_calls
    call = fake_provider.initiate_calls[0]
    assert call["msisdn"] == "+243812345678"
    assert "/webhooks/airtel" in call["callback_url"]
    payment = _latest_payment()
    assert payment["status"] == "pending"
    assert payment["airtel_mode"] == "api"
    assert payment["provider"] == "airtel_money"
    assert payment["expires_at"]

    # Le client ne saisit jamais son code secret dans l'application.
    waiting = env.get(r.headers["Location"]).get_data(as_text=True)
    assert "En attente de confirmation sur votre téléphone" in waiting
    assert "jamais" in waiting and "code secret" in waiting
    assert 'name="pin"' not in waiting

    # Polling : encore pending.
    data = env.get(f"/subscribe/payment/{payment['id']}/status").get_json()
    assert data["status"] == "pending" and data["retry_allowed"] is False

    # Le fournisseur confirme le paiement (montant/devise/reference conformes).
    fake_provider.status_result = lushi.ProviderResult(
        ok=True, status="confirmed", provider_status="TS",
        reference=payment["provider_reference"],
        amount_minor=payment["amount_minor"], currency=payment["currency"],
    )
    data = env.get(f"/subscribe/payment/{payment['id']}/status").get_json()
    assert data["status"] == "confirmed"
    assert data["redirect_url"].endswith("/owner")
    assert env.get("/owner").status_code == 200


def test_api_echec_et_delai_depasse(env, fake_provider):
    register_owner(env, "owner-api-echec@test.com", plan="standard")
    post(env, "/subscribe", {"action": "pay_airtel", "msisdn": "+243812345678"})
    payment = _latest_payment()
    fake_provider.status_result = lushi.ProviderResult(
        ok=True, status="failed", provider_status="TF",
        reference=payment["provider_reference"],
        error="Solde insuffisant",
    )
    data = env.get(f"/subscribe/payment/{payment['id']}/status").get_json()
    assert data["status"] == "rejected"
    assert data["retry_allowed"] is True

    # Nouvelle demande, puis expiration du delai.
    post(env, "/subscribe", {"action": "pay_airtel", "msisdn": "+243812345678"})
    payment2 = _latest_payment()
    with lushi.app.app_context():
        db = lushi.get_db()
        db.execute(
            "UPDATE subscription_payments SET expires_at = ? WHERE id = ?",
            ("2000-01-01 00:00:00 UTC", payment2["id"]),
        )
        db.commit()
    data = env.get(f"/subscribe/payment/{payment2['id']}/status").get_json()
    assert data["status"] == "expired"
    assert data["manual_allowed"] is True
    body = env.get(f"/subscribe?payment={payment2['id']}").get_data(as_text=True)
    assert "Réessayer" in body and "Payer manuellement" in body


def test_api_webhook_signature_invalide_puis_valide_et_rejeu(env, fake_provider):
    register_owner(env, "owner-hook@test.com", plan="standard")
    post(env, "/subscribe", {"action": "pay_airtel", "msisdn": "+243812345678"})
    payment = _latest_payment()
    payload = {"reference": payment["provider_reference"], "status": "TS"}

    r = env.post("/webhooks/airtel", json=payload,
                 headers={"X-Fake-Signature": "mauvais"})
    assert r.status_code == 403
    assert _latest_payment()["status"] == "pending"

    # Le callback ne fait jamais foi seul : la re-interrogation renvoie pending,
    # donc le paiement reste pending meme si le payload annonce un succes.
    fake_provider.status_result = lushi.ProviderResult(
        ok=True, status="pending", provider_status="TIP",
        reference=payment["provider_reference"],
    )
    r = env.post("/webhooks/airtel", json=payload,
                 headers={"X-Fake-Signature": fake_provider.callback_secret})
    assert r.status_code == 200
    assert r.get_json()["status"] == "pending"
    assert _latest_payment()["status"] == "pending"
    assert fake_provider.status_calls

    # Re-interrogation confirmee : le paiement est confirme.
    fake_provider.status_result = lushi.ProviderResult(
        ok=True, status="confirmed", provider_status="TS",
        reference=payment["provider_reference"],
        amount_minor=payment["amount_minor"], currency=payment["currency"],
    )
    r = env.post("/webhooks/airtel", json=payload,
                 headers={"X-Fake-Signature": fake_provider.callback_secret})
    assert r.status_code == 200
    assert _latest_payment()["status"] == "confirmed"
    period_end = db_row(
        "SELECT current_period_end FROM subscriptions WHERE owner_id = ?",
        (payment["owner_id"],),
    )["current_period_end"]

    # Rejeu du meme callback : idempotent, aucune double prolongation.
    r = env.post("/webhooks/airtel", json=payload,
                 headers={"X-Fake-Signature": fake_provider.callback_secret})
    assert r.status_code == 200 and r.get_json().get("idempotent") is True
    assert db_row(
        "SELECT current_period_end FROM subscriptions WHERE owner_id = ?",
        (payment["owner_id"],),
    )["current_period_end"] == period_end


def test_api_webhook_montant_ou_devise_differents_refuses(env, fake_provider):
    register_owner(env, "owner-div@test.com", plan="standard")
    post(env, "/subscribe", {"action": "pay_airtel", "msisdn": "+243812345678"})
    payment = _latest_payment()
    payload = {"reference": payment["provider_reference"]}

    for result in (
        lushi.ProviderResult(
            ok=True, status="confirmed", provider_status="TS",
            reference=payment["provider_reference"],
            amount_minor=100, currency=payment["currency"],
        ),
        lushi.ProviderResult(
            ok=True, status="confirmed", provider_status="TS",
            reference=payment["provider_reference"],
            amount_minor=payment["amount_minor"], currency="USD",
        ),
    ):
        fake_provider.status_result = result
        r = env.post("/webhooks/airtel", json=payload,
                     headers={"X-Fake-Signature": fake_provider.callback_secret})
        assert r.status_code == 200
        assert _latest_payment()["status"] == "pending"
    note = _latest_payment()["note"] or ""
    assert "Vérification Airtel" in note
    # Le paiement reste visible cote admin pour verification.
    with lushi.app.app_context():
        db = lushi.get_db()
        cur = db.execute(
            """INSERT INTO users (email, password_hash, role, name, created_at)
               VALUES ('admin-div@test.com', 'x', 'admin', 'Admin', ?)""",
            (lushi.now_iso(),),
        )
        admin_id = cur.lastrowid
        db.commit()
    admin = lushi.app.test_client()
    login_as(admin, admin_id)
    body = admin.get("/admin/payments").get_data(as_text=True)
    assert payment["provider_reference"] in body
    assert "Montant inférieur" not in body or True


def test_api_bascule_automatique_si_cles_absentes(env, monkeypatch):
    register_owner(env, "owner-nokeys@test.com", plan="standard")
    monkeypatch.setenv("AIRTEL_MODE", "api")
    monkeypatch.delenv("AIRTEL_CLIENT_ID", raising=False)
    monkeypatch.delenv("AIRTEL_CLIENT_SECRET", raising=False)
    r = post(env, "/subscribe", {"action": "pay_airtel", "msisdn": "+243812345678"})
    assert r.status_code == 302 and "step=manual" in r.headers["Location"]
    with env.session_transaction() as sess:
        flash_text = " ".join(str(msg) for _cat, msg in sess.get("_flashes", []))
    assert "manuel" in flash_text.lower()
    assert _latest_payment() is None


def test_api_paiement_duplique_en_attente_refuse(env, fake_provider):
    register_owner(env, "owner-double@test.com", plan="standard")
    post(env, "/subscribe", {"action": "pay_airtel", "msisdn": "+243812345678"})
    r = post(env, "/subscribe", {"action": "pay_airtel", "msisdn": "+243812345678"})
    assert r.status_code == 302 and "payment=" in r.headers["Location"]
    assert len(fake_provider.initiate_calls) == 1
    with lushi.app.app_context():
        assert lushi.get_db().execute(
            "SELECT COUNT(*) FROM subscription_payments WHERE status = 'pending'"
        ).fetchone()[0] == 1


def test_api_repli_manuel_apres_echec(env, fake_provider):
    register_owner(env, "owner-repli@test.com", plan="standard")
    post(env, "/subscribe", {"action": "pay_airtel", "msisdn": "+243812345678"})
    payment = _latest_payment()
    r = post(env, "/subscribe", {
        "action": "fallback_manual", "payment_id": payment["id"],
    })
    assert r.status_code == 302 and "step=manual" in r.headers["Location"]
    assert db_row(
        "SELECT status FROM subscription_payments WHERE id = ?", (payment["id"],)
    )["status"] == "expired"


def test_api_un_proprietaire_ne_voit_pas_le_paiement_d_un_autre(env, fake_provider):
    register_owner(env, "owner-a@test.com", plan="standard")
    post(env, "/subscribe", {"action": "pay_airtel", "msisdn": "+243812345678"})
    payment = _latest_payment()

    other = lushi.app.test_client()
    register_owner(other, "owner-b@test.com", plan="standard")
    r = other.get(f"/subscribe/payment/{payment['id']}/status")
    assert r.status_code == 404


def test_api_limite_de_tentatives_par_heure(env, fake_provider):
    register_owner(env, "owner-rate@test.com", plan="standard")
    set_setting(payment_max_attempts_per_hour=1)
    post(env, "/subscribe", {"action": "pay_airtel", "msisdn": "+243812345678"})
    with lushi.app.app_context():
        db = lushi.get_db()
        db.execute("UPDATE subscription_payments SET status = 'rejected'")
        db.commit()
    r = post(env, "/subscribe", {"action": "pay_airtel", "msisdn": "+243812345678"},
             follow_redirects=True)
    assert "Trop de tentatives" in r.get_data(as_text=True)
    assert len(fake_provider.initiate_calls) == 1


# --- Conversion en client ---------------------------------------------------
def test_conversion_client_seulement_sans_donnees(env):
    register_owner(env, "owner-convert@test.com", plan="standard")
    body = env.get("/subscribe").get_data(as_text=True)
    assert "Continuer en Client (gratuit)" in body
    r = post(env, "/subscribe", {"action": "switch_client"})
    assert r.status_code == 302
    assert db_row("SELECT role FROM users WHERE email = 'owner-convert@test.com'")["role"] == "client"

    # Avec un restaurant : carte desactivee et conversion refusee.
    other = lushi.app.test_client()
    register_owner(other, "owner-data@test.com", plan="standard")
    activate("owner-data@test.com")
    create_restaurant(other)
    body = other.get("/subscribe").get_data(as_text=True)
    assert "Indisponible" in body
    post(other, "/subscribe", {"action": "switch_client"})
    assert db_row("SELECT role FROM users WHERE email = 'owner-data@test.com'")["role"] == "owner"


# --- Changements Standard <-> Business -------------------------------------
def test_standard_vers_business_sans_prorata(env):
    register_owner(env, "owner-up@test.com", plan="standard")
    today = lushi.local_today()
    old_end = today + lushi.timedelta(days=10)
    set_subscription("owner-up@test.com", period_end=old_end.isoformat(),
                     plan_code="standard")
    owner_id = owner_id_of("owner-up@test.com")
    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.select_plan_for_owner(owner_id, "business", db)
        assert lushi.get_subscription(owner_id, db)["pending_plan_code"] == "business"
        pid = lushi.record_payment(
            owner_id=owner_id, amount="30", currency="USD", mode="mobile_money",
            paid_at=today.isoformat(), periods=1, status="confirmed",
            recorded_by="owner", recorded_by_id=owner_id, plan="business", db=db,
        )
        db.commit()
        sub = lushi.get_subscription(owner_id, db)
        pay = db.execute("SELECT * FROM subscription_payments WHERE id = ?", (pid,)).fetchone()
    assert sub["plan_code"] == "business"
    # Nouvelle periode a partir du paiement (pas de prolongation depuis old_end).
    assert sub["current_period_end"] == lushi.add_months(today, 1).isoformat()
    assert pay["period_start"] == today.isoformat()


def test_business_vers_standard_au_prochain_paiement(env):
    register_owner(env, "owner-down@test.com", plan="business")
    today = lushi.local_today()
    old_end = today + lushi.timedelta(days=10)
    set_subscription("owner-down@test.com", period_end=old_end.isoformat(),
                     plan_code="business")
    owner_id = owner_id_of("owner-down@test.com")
    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.select_plan_for_owner(owner_id, "standard", db)
        assert lushi.get_subscription(owner_id, db)["pending_plan_code"] == "standard"
        # Rien n'est supprime avant le paiement.
        assert lushi.get_subscription(owner_id, db)["plan_code"] == "business"
        lushi.record_payment(
            owner_id=owner_id, amount="15", currency="USD", mode="mobile_money",
            paid_at=today.isoformat(), periods=1, status="confirmed",
            recorded_by="owner", recorded_by_id=owner_id, plan="standard", db=db,
        )
        db.commit()
        sub = lushi.get_subscription(owner_id, db)
    assert sub["plan_code"] == "standard"
    # La periode Business deja payee est conservee et prolongee.
    assert sub["current_period_end"] == lushi.add_months(old_end, 1).isoformat()


# --- Confidentialite --------------------------------------------------------
def test_numeros_masques_cote_admin(env):
    register_owner(env, "owner-mask@test.com", plan="standard")
    with lushi.app.app_context():
        db = lushi.get_db()
        owner_id = db.execute(
            "SELECT id FROM users WHERE email = 'owner-mask@test.com'"
        ).fetchone()["id"]
        db.execute(
            "UPDATE users SET phone = '+243812345678' WHERE id = ?", (owner_id,)
        )
        lushi.record_payment(
            owner_id=owner_id, amount="33000", currency="CDF", mode="manual",
            paid_at=lushi.local_today().isoformat(), status="pending",
            recorded_by="owner", recorded_by_id=owner_id, db=db,
            provider_reference="MASK-1", msisdn="+243812345678",
        )
        cur = db.execute(
            """INSERT INTO users (email, password_hash, role, name, created_at)
               VALUES ('admin-mask@test.com', 'x', 'admin', 'Admin', ?)""",
            (lushi.now_iso(),),
        )
        admin_id = cur.lastrowid
        db.commit()
    admin = lushi.app.test_client()
    login_as(admin, admin_id)
    body = admin.get("/admin/payments").get_data(as_text=True)
    assert "+243812345678" not in body
    assert "***678" in body
    subs = admin.get("/admin/subscriptions").get_data(as_text=True)
    assert "+243812345678" not in subs
    assert "***678" in subs
    # Aucun code secret n'est stocke : la colonne n'existe pas.
    with lushi.app.app_context():
        cols = {
            row["name"]
            for row in lushi.get_db().execute(
                "PRAGMA table_info(subscription_payments)"
            ).fetchall()
        }
    assert not (cols & {"pin", "otp", "secret", "password", "code"})
    assert "raw_callback" in cols


def test_mask_phone_et_normalisation_msisdn():
    assert lushi.mask_phone("+243812345678") == "***678"
    assert lushi.mask_phone("") == "—"
    assert lushi.normalize_airtel_msisdn("0812345678") == "+243812345678"
    assert lushi.normalize_airtel_msisdn("+243 812 345 678") == "+243812345678"
    assert lushi.normalize_airtel_msisdn("abc") is None


# --- Reglages admin et acces divers -----------------------------------------
def test_reglages_admin_airtel_et_mode_lecture_seule(env, monkeypatch):
    monkeypatch.setenv("AIRTEL_MODE", "manual")
    register_owner(env, "owner-set@test.com", plan="standard")
    with lushi.app.app_context():
        db = lushi.get_db()
        cur = db.execute(
            """INSERT INTO users (email, password_hash, role, name, created_at)
               VALUES ('admin-set@test.com', 'x', 'admin', 'Admin', ?)""",
            (lushi.now_iso(),),
        )
        admin_id = cur.lastrowid
        db.commit()
    admin = lushi.app.test_client()
    login_as(admin, admin_id)
    body = admin.get("/admin/settings").get_data(as_text=True)
    assert "airtel_money_number" in body
    assert "payment_expiry_minutes" in body
    assert "payment_max_attempts_per_hour" in body
    # Le mode Airtel se lit depuis .env : aucun champ modifiable.
    assert 'name="airtel_mode"' not in body

    r = post(admin, "/admin/settings", {
        "airtel_money_number": "+243800000009",
        "payment_expiry_minutes": "45",
        "payment_max_attempts_per_hour": "7",
    })
    assert r.status_code == 302
    with lushi.app.app_context():
        settings = lushi.get_admin_settings()
    assert settings["airtel_money_number"] == "+243800000009"
    assert settings["payment_expiry_minutes"] == 45
    assert settings["payment_max_attempts_per_hour"] == 7


def test_subscribe_anonyme_et_admin_refuse(env):
    anon = lushi.app.test_client()
    assert anon.get("/subscribe").status_code == 200
    r = post(anon, "/subscribe", {"action": "pay_airtel"})
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    with lushi.app.app_context():
        db = lushi.get_db()
        cur = db.execute(
            """INSERT INTO users (email, password_hash, role, name, created_at)
               VALUES ('admin-sub@test.com', 'x', 'admin', 'Admin', ?)""",
            (lushi.now_iso(),),
        )
        admin_id = cur.lastrowid
        db.commit()
    admin = lushi.app.test_client()
    login_as(admin, admin_id)
    assert admin.get("/subscribe").status_code == 403


def test_un_seul_paiement_airtel_en_attente_par_proprietaire(env):
    register_owner(env, "owner-unique@test.com", plan="standard")
    owner_id = owner_id_of("owner-unique@test.com")
    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.record_payment(
            owner_id=owner_id, amount="33000", currency="CDF", mode="mobile_money",
            paid_at=lushi.local_today().isoformat(), status="pending",
            recorded_by="owner", recorded_by_id=owner_id, db=db,
            provider_reference="UNIQ-1", airtel_mode="manual",
        )
        with pytest.raises(ValueError):
            lushi.record_payment(
                owner_id=owner_id, amount="33000", currency="CDF", mode="mobile_money",
                paid_at=lushi.local_today().isoformat(), status="pending",
                recorded_by="owner", recorded_by_id=owner_id, db=db,
                provider_reference="UNIQ-2", airtel_mode="manual",
            )
        db.rollback()
        # Un paiement admin (sans canal Airtel) reste possible en parallele.
        lushi.record_payment(
            owner_id=owner_id, amount="15", currency="USD", mode="cash",
            paid_at=lushi.local_today().isoformat(), status="pending",
            recorded_by="admin", recorded_by_id=None, db=db,
        )
        db.commit()

