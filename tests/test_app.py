"""Tests pytest de l'application Lushi Foods.

Couvre : arrondi CDF/USD, acces aux factures par role, suppression manuelle du
restaurant, redirection `next`, CSRF, commande sans adresse et PDF multi-pages.
"""
import io
import os
import re
import sys

os.environ.setdefault("SECRET_KEY", "cle-de-test-pytest")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

import app as lushi  # noqa: E402
import messaging  # noqa: E402

# PNG 1x1 minimal.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c626001000000ffff03000006000557bfabd400000000"
    "49454e44ae426082"
)


@pytest.fixture()
def client(tmp_path):
    """Client de test isole (base et uploads dans un dossier temporaire)."""
    lushi.app.instance_path = str(tmp_path)
    lushi.UPLOAD_FOLDER = os.path.join(str(tmp_path), "uploads")
    os.makedirs(lushi.UPLOAD_FOLDER, exist_ok=True)
    lushi.app.config.update(TESTING=True)
    with lushi.app.app_context():
        lushi.init_db()
    return lushi.app.test_client()


def post(client, url, data=None, token=True, **kwargs):
    """POST avec jeton CSRF valide par defaut."""
    data = dict(data or {})
    if token:
        with client.session_transaction() as sess:
            tok = sess.get("_csrf_token") or "jeton-de-test"
            sess["_csrf_token"] = tok
        data["csrf_token"] = tok
    return client.post(url, data=data, **kwargs)


def activate_subscription(email, period_end=None, plan_code="standard"):
    """Active l'abonnement d'un proprietaire (simule un paiement confirme)."""
    if period_end is None:
        period_end = lushi.local_today() + lushi.timedelta(days=30)
    return set_subscription(
        email,
        period_end=period_end,
        grace_days=0,
        manual_block=0,
        plan_code=plan_code,
    )


def register(client, role, email, name="Utilisateur", password="secret123",
             activate=True):
    resp = post(client, "/register", {
        "role": role, "name": name, "email": email, "password": password,
    })
    if role == "owner" and activate and resp.status_code == 302:
        activate_subscription(email)
    return resp


def create_restaurant(owner, name="Lushi Foods Tunis", activate=True):
    """Cree un restaurant ; par defaut l'abonnement est active (comme apres paiement)."""
    resp = post(owner, "/restaurants/new", {
        "name": name, "address": "12 Avenue Habib Bourguiba, Tunis",
        "owner_name": "Ali", "owner_phone": "+21620000000",
    })
    with lushi.app.app_context():
        db = lushi.get_db()
        row = db.execute("SELECT MAX(id) AS id FROM restaurants").fetchone()
        if row and row["id"]:
            db.execute(
                "UPDATE restaurants SET subscription_status = ? WHERE id = ?",
                ("active" if activate else "inactive", row["id"]),
            )
            db.commit()
    return resp


def pdf_pages(data):
    return len(re.findall(rb"/Type\s*/Page\b(?!s)", data))


# --- Arrondi CDF / USD ------------------------------------------------------
def test_arrondi_cdf_usd(client):
    # 5000 FC reste 5000 FC (aucun aller-retour USD destructif).
    assert lushi.to_minor("5000", "CDF") == 5000
    assert lushi.convert_minor(5000, "CDF", "CDF") == 5000
    assert lushi.fmt_amount(5000, "CDF") == "5 000.00 FC"
    # La reference USD reste exacte : 1 cent USD = 22 FC.
    assert lushi.to_cents("5000", "CDF") == 227
    assert lushi.usd_cents_to_minor(999, "CDF") == 21978
    assert lushi.minor_to_usd_cents(21978, "CDF") == 999
    assert lushi.fmt_money(999) == "9.99 $"

    # Via l'interface : un prix saisi en CDF est stocke tel quel.
    owner = client
    register(owner, "owner", "owner-cdf@test.com", name="O")
    create_restaurant(owner)
    with owner.session_transaction() as sess:
        sess["currency"] = "CDF"
    r = post(owner, "/restaurants/1/menu/new", {
        "name": "Poulet braise", "price": "5000", "category": "Autres",
    })
    assert r.status_code == 302
    with lushi.app.app_context():
        row = lushi.get_db().execute("SELECT * FROM menu_items WHERE id = 1").fetchone()
    assert row["price_currency"] == "CDF"
    assert row["price_amount"] == 5000
    assert row["price_cents"] == 227
    body = owner.get("/restaurants/1").get_data(as_text=True)
    assert "5 000.00 FC" in body


# --- Acces aux factures par role --------------------------------------------
def test_acces_factures_par_role(client):
    owner = client
    register(owner, "owner", "owner-inv@test.com", name="Owner")
    create_restaurant(owner)
    post(owner, "/restaurants/1/menu/new", {"name": "Pizza", "price": "9.99",
                                            "category": "Plats"})

    client_a = lushi.app.test_client()
    register(client_a, "client", "client-a@test.com", name="A")
    post(client_a, "/restaurants/1/cart/add", {"item_id": 1, "qty": 1})
    r = post(client_a, "/restaurants/1/checkout", {"delivery_address": "Rue 1, Tunis"})
    assert r.status_code == 302 and "/orders/1/invoice" in r.headers["Location"]

    # Le client proprietaire de la commande voit sa facture.
    assert client_a.get("/orders/1/invoice").status_code == 200
    # Le proprietaire du restaurant aussi.
    assert owner.get("/orders/1/invoice").status_code == 200
    # Un autre client est refuse.
    client_b = lushi.app.test_client()
    register(client_b, "client", "client-b@test.com", name="B")
    r = client_b.get("/orders/1/invoice")
    assert r.status_code == 302 and r.headers["Location"] == "/"
    # Un anonyme est renvoye vers la connexion.
    anon = lushi.app.test_client()
    r = anon.get("/orders/1/invoice")
    assert r.status_code == 302 and "/login" in r.headers["Location"]


# --- Suppression manuelle du restaurant -------------------------------------
def test_suppression_manuelle_restaurant(client):
    owner = client
    register(owner, "owner", "owner-del@test.com", name="Ali")
    create_restaurant(owner)
    post(owner, "/restaurants/1/menu/new",
         {"name": "Pizza", "price": "9.99", "category": "Plats",
          "image": (io.BytesIO(PNG), "pizza.png")},
         content_type="multipart/form-data")
    with lushi.app.app_context():
        item = lushi.get_db().execute("SELECT * FROM menu_items WHERE id = 1").fetchone()
        image_path = os.path.join(lushi.UPLOAD_FOLDER, item["image_filename"])
    assert os.path.exists(image_path)

    customer = lushi.app.test_client()
    register(customer, "client", "client-del@test.com")
    post(customer, "/restaurants/1/cart/add", {"item_id": 1, "qty": 1})
    post(customer, "/restaurants/1/checkout", {"delivery_address": "Rue 2"})

    # Un autre proprietaire garde son restaurant.
    other = lushi.app.test_client()
    register(other, "owner", "owner-other@test.com", name="Bea")
    create_restaurant(other, "Chez Bea")

    # Nom incorrect : refus, rien n'est supprime.
    r = post(owner, "/owner/delete", {"confirm_name": "mauvais nom"})
    assert r.status_code == 400
    with lushi.app.app_context():
        db = lushi.get_db()
        assert db.execute("SELECT COUNT(*) AS n FROM restaurants").fetchone()["n"] == 2

    # Nom exact : suppression du restaurant cible et de ses donnees.
    r = post(owner, "/owner/delete", {"confirm_name": "Lushi Foods Tunis"})
    assert r.status_code == 302
    with lushi.app.app_context():
        db = lushi.get_db()
        counts = {
            "restaurants": db.execute("SELECT COUNT(*) AS n FROM restaurants").fetchone()["n"],
            "menu_items": db.execute("SELECT COUNT(*) AS n FROM menu_items").fetchone()["n"],
            "orders": db.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"],
            "order_items": db.execute("SELECT COUNT(*) AS n FROM order_items").fetchone()["n"],
            "notifications": db.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"],
            "users": db.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"],
            "restes": [r["name"] for r in db.execute("SELECT name FROM restaurants").fetchall()],
        }
    assert counts["restaurants"] == 1 and counts["restes"] == ["Chez Bea"]
    assert counts["menu_items"] == 0 and counts["orders"] == 0
    assert counts["order_items"] == 0 and counts["notifications"] == 0
    assert counts["users"] == 3  # les comptes sont conserves
    assert not os.path.exists(image_path)


# --- Redirection `next` -----------------------------------------------------
def test_redirection_next(client):
    register(client, "client", "next@test.com", name="N")
    post(client, "/logout")

    r = post(client, "/login?next=/orders", {"email": "next@test.com",
                                            "password": "secret123"})
    assert r.status_code == 302 and r.headers["Location"] == "/orders"

    post(client, "/logout")
    r = post(client, "/login?next=//evil.com", {"email": "next@test.com",
                                               "password": "secret123"})
    assert r.status_code == 302 and r.headers["Location"] == "/"

    post(client, "/logout")
    r = post(client, "/login?next=https://evil.com", {"email": "next@test.com",
                                                     "password": "secret123"})
    assert r.status_code == 302 and r.headers["Location"] == "/"


# --- CSRF -------------------------------------------------------------------
def test_csrf(client):
    assert lushi.app.config["SESSION_COOKIE_SAMESITE"] == "Lax"
    assert lushi.app.config["SESSION_COOKIE_HTTPONLY"] is True

    page = client.get("/settings").get_data(as_text=True)
    # Le lien du menu Parametres reste accessible sans etre connecte.
    assert 'href="/settings">Profil / paramètres</a>' in page
    # Un seul theme : plus de parametre de changement de theme.
    assert 'name="theme"' not in page
    assert 'name="currency"' in page
    assert "theme-dark" not in page
    assert "theme-light" not in page
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)

    # Sans jeton : refuse, la devise ne change pas.
    r = client.post("/settings", data={"currency": "CDF"})
    assert r.status_code == 302
    with client.session_transaction() as sess:
        assert "currency" not in sess

    # Jeton invalide : refuse aussi.
    r = client.post("/settings", data={"currency": "CDF", "csrf_token": "faux"})
    assert r.status_code == 302
    with client.session_transaction() as sess:
        assert "currency" not in sess

    # Jeton valide : accepte.
    r = client.post("/settings", data={"currency": "CDF", "csrf_token": token})
    assert r.status_code == 302
    with client.session_transaction() as sess:
        assert sess["currency"] == "CDF"

    # Un ancien parametre de theme est ignore et aucune classe de theme n'apparait.
    r = client.post("/settings", data={"theme": "light", "csrf_token": token})
    assert r.status_code == 302
    home = client.get("/").get_data(as_text=True)
    assert "theme-light" not in home
    assert "theme-dark" not in home


# --- Commande sans adresse / proprietaire -----------------------------------
def test_commande_sans_adresse(client):
    owner = client
    register(owner, "owner", "owner-cmd@test.com", name="O")
    create_restaurant(owner)
    post(owner, "/restaurants/1/menu/new", {"name": "Pizza", "price": "9.99",
                                            "category": "Plats"})

    customer = lushi.app.test_client()
    register(customer, "client", "client-cmd@test.com")
    post(customer, "/restaurants/1/cart/add", {"item_id": 1, "qty": 1})

    r = post(customer, "/restaurants/1/checkout", {})
    assert r.status_code == 302 and "/restaurants/1/cart" in r.headers["Location"]
    with lushi.app.app_context():
        assert lushi.get_db().execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"] == 0

    # Le proprietaire ne peut pas commander.
    post(owner, "/restaurants/1/cart/add", {"item_id": 1, "qty": 1})
    r = post(owner, "/restaurants/1/checkout", {"delivery_address": "Rue 3"})
    assert r.status_code == 302 and "/cart" in r.headers["Location"]
    with lushi.app.app_context():
        assert lushi.get_db().execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"] == 0

    # Quantites plafonnees a 99.
    post(customer, "/restaurants/1/cart/add", {"item_id": 1, "qty": 150})
    with customer.session_transaction() as sess:
        assert sess["cart"]["1"]["1"] == 99


# --- PDF de plus de 30 lignes ------------------------------------------------
def test_pdf_plus_de_30_lignes(client):
    owner = client
    register(owner, "owner", "owner-pdf@test.com", name="O")
    create_restaurant(owner)

    with lushi.app.app_context():
        db = lushi.get_db()
        cur = db.execute(
            """INSERT INTO orders
                   (restaurant_id, customer_name, delivery_address, currency,
                    status, total_cents, total_amount, created_at)
               VALUES (1, 'Client Test', 'Adresse longue de livraison, quartier, ville',
                       'USD', 'pending', 3500, 3500, ?)""",
            (lushi.now_iso(),),
        )
        order_id = cur.lastrowid
        for i in range(35):
            db.execute(
                """INSERT INTO order_items
                       (order_id, name, price_cents, price_currency, price_amount, quantity)
                   VALUES (?, ?, 100, 'USD', 100, 1)""",
                (order_id, f"Plat tres long numero {i} avec un nom qui depasse la colonne"),
            )
        db.commit()
        details = lushi.get_order_details(order_id)
        pdf = lushi.build_invoice_pdf(details)

    assert pdf[:4] == b"%PDF"
    assert pdf_pages(pdf) >= 2


# --- Modifier / supprimer un plat -------------------------------------------
def test_modifier_et_supprimer_plat(client):
    owner = client
    register(owner, "owner", "owner-plat@test.com", name="O")
    create_restaurant(owner)
    post(owner, "/restaurants/1/menu/new",
         {"name": "Pizza", "price": "9.99", "category": "Plats",
          "image": (io.BytesIO(PNG), "pizza.png")},
         content_type="multipart/form-data")
    with lushi.app.app_context():
        item = lushi.get_db().execute("SELECT * FROM menu_items WHERE id = 1").fetchone()
        image_path = os.path.join(lushi.UPLOAD_FOLDER, item["image_filename"])
    assert os.path.exists(image_path)

    r = post(owner, "/menu-items/1/edit",
             {"name": "Pizza royale", "price": "12.50", "category": "Plats"})
    assert r.status_code == 302
    with lushi.app.app_context():
        item = lushi.get_db().execute("SELECT * FROM menu_items WHERE id = 1").fetchone()
    assert item["name"] == "Pizza royale" and item["price_cents"] == 1250

    r = post(owner, "/menu-items/1/delete")
    assert r.status_code == 302
    with lushi.app.app_context():
        assert lushi.get_db().execute("SELECT COUNT(*) AS n FROM menu_items").fetchone()["n"] == 0
    assert not os.path.exists(image_path)


# --- Modifier un restaurant ------------------------------------------------
def test_modifier_restaurant(client):
    owner = client
    register(owner, "owner", "owner-resto@test.com", name="O")
    create_restaurant(owner)

    r = post(owner, "/restaurants/1/edit",
             {"name": "Nouveau Nom", "address": "Nouvelle adresse",
              "owner_name": "Ali", "owner_phone": "+21620000000"})
    assert r.status_code == 302
    with lushi.app.app_context():
        row = lushi.get_db().execute("SELECT * FROM restaurants WHERE id = 1").fetchone()
    assert row["name"] == "Nouveau Nom" and row["address"] == "Nouvelle adresse"

    # Un client ne peut pas modifier le restaurant.
    other = lushi.app.test_client()
    register(other, "client", "client-resto@test.com")
    r = post(other, "/restaurants/1/edit",
             {"name": "Pirate", "address": "X", "owner_phone": "+1"})
    assert r.status_code == 302
    with lushi.app.app_context():
        row = lushi.get_db().execute("SELECT * FROM restaurants WHERE id = 1").fetchone()
    assert row["name"] == "Nouveau Nom"


# --- Liens publics : expiration --------------------------------------------
def _commande_prete(client, email_client="client-liens@test.com"):
    """Cree restaurant + plat + commande. Retourne (owner, client, order)."""
    owner = client
    register(owner, "owner", "owner-liens@test.com", name="O")
    create_restaurant(owner)
    post(owner, "/restaurants/1/menu/new", {"name": "Pizza", "price": "9.99",
                                            "category": "Plats"})
    customer = lushi.app.test_client()
    register(customer, "client", email_client)
    post(customer, "/restaurants/1/cart/add", {"item_id": 1, "qty": 1})
    post(customer, "/restaurants/1/checkout", {"delivery_address": "Rue 1"})
    with lushi.app.app_context():
        order = lushi.get_db().execute("SELECT * FROM orders WHERE id = 1").fetchone()
    return owner, customer, order


def test_lien_livreur_desactive_apres_livraison(client):
    owner, customer, order = _commande_prete(client)
    post(owner, "/orders/1/delivery-link")
    with lushi.app.app_context():
        token = lushi.get_db().execute(
            "SELECT delivery_token FROM orders WHERE id = 1").fetchone()["delivery_token"]
    assert customer.get(f"/delivery/{token}").status_code == 200

    post(owner, "/orders/1/status", {"status": "delivered"})
    assert customer.get(f"/delivery/{token}").status_code == 404
    # La facture (jeton separe) reste accessible.
    r = customer.get(f"/invoice/{order['invoice_token']}.pdf")
    assert r.status_code == 200

    # Commande annulee : le suivi public est aussi ferme (404).
    post(owner, "/orders/1/status", {"status": "cancelled"})
    assert customer.get(f"/delivery/{token}").status_code == 404


def test_facture_expiree(client):
    owner, customer, order = _commande_prete(client, "client-fact@test.com")
    token = order["invoice_token"]
    assert token
    assert customer.get(f"/invoice/{token}.pdf").status_code == 200
    with lushi.app.app_context():
        db = lushi.get_db()
        db.execute("UPDATE orders SET invoice_token_expires_at = '2020-01-01 00:00:00'")
        db.commit()
    assert customer.get(f"/invoice/{token}.pdf").status_code == 410
    # Anciennes commandes sans invoice_token_expires_at : repli sur la creation.
    with lushi.app.app_context():
        db = lushi.get_db()
        db.execute(
            """UPDATE orders SET invoice_token_expires_at = NULL,
                   invoice_token_created_at = '2020-01-01 00:00:00'"""
        )
        db.commit()
    assert customer.get(f"/invoice/{token}.pdf").status_code == 410
    # La page proprietaire propose la regeneration, sans afficher le lien expire.
    page = owner.get("/orders/1/delivery").get_data(as_text=True)
    assert "Régénérer le lien de facture" in page
    assert f"/invoice/{token}.pdf" not in page


def test_regeneration_lien_facture(client):
    owner, customer, order = _commande_prete(client, "client-regen@test.com")
    old = order["invoice_token"]
    assert customer.get(f"/invoice/{old}.pdf").status_code == 200

    # Un client ne peut pas regenerer le lien d'une commande.
    post(customer, "/orders/1/invoice-link/regenerate")
    with lushi.app.app_context():
        assert lushi.get_db().execute(
            "SELECT invoice_token FROM orders WHERE id = 1").fetchone()["invoice_token"] == old

    # Le proprietaire regenere : l'ancien jeton ne repond plus, le nouveau oui.
    r = post(owner, "/orders/1/invoice-link/regenerate")
    assert r.status_code == 302 and "/orders/1/delivery" in r.headers["Location"]
    with lushi.app.app_context():
        row = lushi.get_db().execute("SELECT * FROM orders WHERE id = 1").fetchone()
    assert row["invoice_token"] and row["invoice_token"] != old
    assert row["invoice_token_expires_at"]
    assert customer.get(f"/invoice/{old}.pdf").status_code == 404
    assert customer.get(f"/invoice/{row['invoice_token']}.pdf").status_code == 200
    # La page de partage affiche le nouveau lien et le bouton de regeneration.
    page = owner.get("/orders/1/delivery").get_data(as_text=True)
    assert "Régénérer le lien de facture" in page
    assert row["invoice_token"] in page


# --- Notifications WhatsApp Cloud API (sans reseau) -------------------------
class FakeWhatsAppProvider(messaging.NullProvider):
    """Faux fournisseur : enregistre les envois, aucune requete reseau."""

    is_configured = True

    def __init__(self, result="wamid.demo", error=None):
        self.calls = []
        self.result = result
        self.error = error

    def send_template(self, to, template_name, language, params):
        self.calls.append((to, template_name, language, list(params)))
        if self.error is not None:
            raise self.error
        return self.result


def _commande_avec_owner(client, email_owner, email_client, opt_in=False,
                         phone="+243812345678"):
    """Inscrit un proprietaire (avec ou sans consentement) puis une commande."""
    resp = post(client, "/register", {
        "role": "owner", "name": "O", "email": email_owner,
        "password": "secret123", "phone": phone,
        "whatsapp_opt_in": "1" if opt_in else "0",
    })
    assert resp.status_code == 302
    activate_subscription(email_owner)
    create_restaurant(client)
    post(client, "/restaurants/1/menu/new", {"name": "Pizza", "price": "9.99",
                                            "category": "Plats"})
    customer = lushi.app.test_client()
    register(customer, "client", email_client)
    post(customer, "/restaurants/1/cart/add", {"item_id": 1, "qty": 1})
    return customer


def test_notification_sans_consentement_aucun_envoi(client, monkeypatch):
    provider = FakeWhatsAppProvider()
    monkeypatch.setattr(lushi, "get_message_provider", lambda: provider)
    customer = _commande_avec_owner(
        client, "owner-sans-optin@test.com", "client-sans-optin@test.com",
        opt_in=False,
    )
    post(customer, "/restaurants/1/checkout", {"delivery_address": "Rue 1"})
    assert provider.calls == []
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT * FROM notifications WHERE order_id = 1").fetchone()
    assert row["status"] == "skipped"
    body = client.get("/owner").get_data(as_text=True)
    assert "Notifications WhatsApp désactivées" in body


def test_notification_whatsapp_modele_avec_consentement(client, monkeypatch):
    provider = FakeWhatsAppProvider()
    monkeypatch.setattr(lushi, "get_message_provider", lambda: provider)
    customer = _commande_avec_owner(
        client, "owner-optin@test.com", "client-optin@test.com", opt_in=True,
    )
    post(customer, "/restaurants/1/checkout", {"delivery_address": "Rue 1"})
    assert len(provider.calls) == 1
    to, template, lang, params = provider.calls[0]
    assert to == "+243812345678"
    assert template == "nouvelle_commande" and lang == "fr"
    assert params[0] == "Lushi Foods Tunis"
    assert params[1] == "F-000001"
    assert "9.99" in params[2]
    assert params[3].endswith("/orders/1/invoice")
    # Aucune donnee personnelle du client, aucun plat dans le modele.
    joined = " ".join(params)
    for private in ("Rue 1", "Utilisateur", "client-optin@test.com", "Pizza"):
        assert private not in joined
    with lushi.app.app_context():
        db = lushi.get_db()
        owner = db.execute(
            "SELECT * FROM users WHERE email = ?", ("owner-optin@test.com",)
        ).fetchone()
        row = db.execute(
            "SELECT * FROM notifications WHERE order_id = 1").fetchone()
    assert owner["whatsapp_opt_in"] == 1 and owner["whatsapp_opt_in_at"]
    assert row["status"] == "sent"
    assert row["channel"] == "whatsapp"
    assert row["provider_message_id"] == "wamid.demo"
    assert row["error_code"] is None


def test_notification_echec_meta_code_sans_secret(client, monkeypatch):
    provider = FakeWhatsAppProvider(error=messaging.MessageProviderError(
        "Jeton d'accès WhatsApp invalide ou expiré.",
        code="190", provider_message="[masque]",
    ))
    monkeypatch.setattr(lushi, "get_message_provider", lambda: provider)
    customer = _commande_avec_owner(
        client, "owner-echec@test.com", "client-echec@test.com", opt_in=True,
    )
    r = post(customer, "/restaurants/1/checkout", {"delivery_address": "Rue 1"})
    assert r.status_code == 302 and "/orders/1/invoice" in r.headers["Location"]
    with lushi.app.app_context():
        db = lushi.get_db()
        assert db.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"] == 1
        row = db.execute(
            "SELECT * FROM notifications WHERE order_id = 1").fetchone()
    assert row["status"] == "failed"
    assert row["error_code"] == "190"
    assert "invalide" in row["error_message"].lower()
    body = client.get("/owner").get_data(as_text=True)
    assert "Notification non envoyée" in body
    assert "code 190" in body


def test_notification_sans_fournisseur_reste_pending(client, monkeypatch):
    monkeypatch.setattr(
        lushi, "get_message_provider", lambda: messaging.NullProvider()
    )
    customer = _commande_avec_owner(
        client, "owner-pending@test.com", "client-pending@test.com", opt_in=True,
    )
    post(customer, "/restaurants/1/checkout", {"delivery_address": "Rue 1"})
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT * FROM notifications WHERE order_id = 1").fetchone()
    assert row["status"] == "pending"
    assert row["provider_message_id"] is None


def test_consentement_whatsapp_modifiable_et_reserve_proprietaire(client):
    register(client, "owner", "owner-consent@test.com", name="O")
    body = client.get("/owner").get_data(as_text=True)
    assert "J'accepte de recevoir mes notifications de commande sur WhatsApp" in body
    assert "Notifications WhatsApp désactivées" in body
    post(client, "/owner/whatsapp-consent", {"whatsapp_opt_in": "1"})
    with lushi.app.app_context():
        user = lushi.get_db().execute(
            "SELECT * FROM users WHERE email = ?", ("owner-consent@test.com",)
        ).fetchone()
    assert user["whatsapp_opt_in"] == 1 and user["whatsapp_opt_in_at"]
    body = client.get("/owner").get_data(as_text=True)
    assert "Notifications WhatsApp désactivées" not in body
    post(client, "/owner/whatsapp-consent", {})
    with lushi.app.app_context():
        user = lushi.get_db().execute(
            "SELECT * FROM users WHERE email = ?", ("owner-consent@test.com",)
        ).fetchone()
    assert user["whatsapp_opt_in"] == 0 and user["whatsapp_opt_in_at"] is None

    # Un client ne peut pas s'inscrire au consentement proprietaire.
    cust = lushi.app.test_client()
    post(cust, "/register", {
        "role": "client", "name": "C", "email": "client-consent@test.com",
        "password": "secret123", "whatsapp_opt_in": "1",
    })
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT * FROM users WHERE email = ?", ("client-consent@test.com",)
        ).fetchone()
    assert row["role"] == "client" and row["whatsapp_opt_in"] == 0
    post(cust, "/owner/whatsapp-consent", {"whatsapp_opt_in": "1"})
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT whatsapp_opt_in FROM users WHERE email = ?",
            ("client-consent@test.com",),
        ).fetchone()
    assert row["whatsapp_opt_in"] == 0


def test_consentement_whatsapp_exige_csrf(client):
    register(client, "owner", "owner-csrf@test.com", name="O")
    r = client.post("/owner/whatsapp-consent", data={"whatsapp_opt_in": "1"})
    assert r.status_code == 302
    with lushi.app.app_context():
        user = lushi.get_db().execute(
            "SELECT whatsapp_opt_in FROM users WHERE email = ?",
            ("owner-csrf@test.com",),
        ).fetchone()
    assert user["whatsapp_opt_in"] == 0


def test_migration_provider_sid_et_consentement(tmp_path):
    old_instance = lushi.app.instance_path
    old_uploads = lushi.UPLOAD_FOLDER
    lushi.app.instance_path = str(tmp_path)
    lushi.UPLOAD_FOLDER = os.path.join(str(tmp_path), "uploads")
    os.makedirs(lushi.UPLOAD_FOLDER, exist_ok=True)
    try:
        legacy_col = "twil" "io_reminders_enabled"
        with lushi.app.app_context():
            lushi.init_db()
            db = lushi.get_db()
            # Simule une ancienne base : provider_sid et ancien nom des rappels.
            db.execute(
                "ALTER TABLE notifications RENAME COLUMN provider_message_id "
                "TO provider_sid"
            )
            db.execute("ALTER TABLE notifications DROP COLUMN error_code")
            db.execute("ALTER TABLE notifications DROP COLUMN error_message")
            db.execute("ALTER TABLE users DROP COLUMN whatsapp_opt_in")
            db.execute("ALTER TABLE users DROP COLUMN whatsapp_opt_in_at")
            db.execute(
                "ALTER TABLE admin_settings RENAME COLUMN "
                f"subscription_reminders_enabled TO {legacy_col}"
            )
            db.execute(
                """INSERT INTO notifications
                       (order_id, recipient_phone, channel, message, status,
                        provider_sid, created_at)
                   VALUES (NULL, '+243812345678', 'whatsapp', 'FACTURE',
                           'sent', 'SM_ancien', '2026-01-01')"""
            )
            db.commit()
        with lushi.app.app_context():
            # Relance idempotente : colonnes renommees, ancienne ligne conservee.
            lushi.init_db()
            lushi.init_db()
            db = lushi.get_db()
            cols = [r["name"] for r in db.execute(
                "PRAGMA table_info(notifications)")]
            assert "provider_message_id" in cols and "provider_sid" not in cols
            assert "error_code" in cols and "error_message" in cols
            row = db.execute("SELECT * FROM notifications").fetchone()
            assert row["provider_message_id"] == "SM_ancien"
            assert row["status"] == "sent"
            user_cols = [r["name"] for r in db.execute("PRAGMA table_info(users)")]
            assert "whatsapp_opt_in" in user_cols and "whatsapp_opt_in_at" in user_cols
            admin_cols = [r["name"] for r in db.execute(
                "PRAGMA table_info(admin_settings)")]
            assert "subscription_reminders_enabled" in admin_cols
            assert legacy_col not in admin_cols
            # Les proprietaires existants ne sont pas consentants par defaut.
            db.execute(
                """INSERT INTO users (email, password_hash, role, created_at)
                   VALUES ('ancien@test.com', 'x', 'owner', '2026-01-01')"""
            )
            db.commit()
            old_user = db.execute(
                "SELECT * FROM users WHERE email = 'ancien@test.com'"
            ).fetchone()
            assert old_user["whatsapp_opt_in"] == 0
    finally:
        lushi.app.instance_path = old_instance
        lushi.UPLOAD_FOLDER = old_uploads


# --- Partage manuel de la facture sur WhatsApp -----------------------------
def test_partage_whatsapp_facture(client):
    owner, customer, order = _commande_prete(client, "client-wa@test.com")
    body = customer.get("/orders/1/invoice").get_data(as_text=True)
    assert "Partager sur WhatsApp" in body
    assert "https://wa.me/?text=" in body
    assert "F-000001" in body
    assert "Facture+PDF" in body
    assert order["invoice_token"] in body


# --- Notification de facture cote proprietaire -----------------------------
def test_notification_facture_proprietaire(client):
    owner, customer, order = _commande_prete(client, "client-notif@test.com")
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT * FROM notifications WHERE order_id = 1").fetchone()
    assert row is not None and "FACTURE" in row["message"]
    assert row["read_at"] is None

    body = owner.get("/owner").get_data(as_text=True)
    assert "Notifications de facture" in body
    assert "F-000001" in body and "is-unread" in body and "icon-badge" in body

    # Un autre proprietaire ne peut pas marquer ces notifications comme lues.
    other = lushi.app.test_client()
    register(other, "owner", "autre-notif@test.com", name="Autre")
    post(other, "/notifications/read")
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT read_at FROM notifications WHERE order_id = 1").fetchone()
    assert row["read_at"] is None

    # Le proprietaire les marque comme lues.
    post(owner, "/notifications/read")
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT read_at FROM notifications WHERE order_id = 1").fetchone()
    assert row["read_at"] is not None
    body = owner.get("/owner").get_data(as_text=True)
    assert "is-unread" not in body and "unread-dot" not in body


# --- Limitation des tentatives de connexion --------------------------------
def test_login_bloque_par_email_puis_debloque(client):
    register(client, "client", "limite@test.com")
    post(client, "/logout")
    for _ in range(lushi.LOGIN_MAX_ATTEMPTS):
        r = post(client, "/login", {"email": "limite@test.com", "password": "mauvais"})
        assert r.status_code == 400
    # Meme avec le bon mot de passe, la connexion est bloquee.
    r = post(client, "/login", {"email": "limite@test.com", "password": "secret123"})
    assert r.status_code == 429
    assert "Trop de tentatives" in r.get_data(as_text=True)

    with lushi.app.app_context():
        db = lushi.get_db()
        assert db.execute(
            "SELECT COUNT(*) AS n FROM login_attempts WHERE email = 'limite@test.com'"
        ).fetchone()["n"] == lushi.LOGIN_MAX_ATTEMPTS
        # Simule l'ecoulement du delai de blocage (10 minutes).
        db.execute(
            "UPDATE login_attempts SET attempted_at = attempted_at - ?",
            (lushi.LOGIN_BLOCK_SECONDS + 1,),
        )
        db.commit()

    # Deblocage automatique : le bon mot de passe repasse.
    r = post(client, "/login", {"email": "limite@test.com", "password": "secret123"})
    assert r.status_code == 302
    with client.session_transaction() as sess:
        assert sess.permanent  # duree de vie de session active
    with lushi.app.app_context():
        assert lushi.get_db().execute(
            "SELECT COUNT(*) AS n FROM login_attempts WHERE email = 'limite@test.com'"
        ).fetchone()["n"] == 0


def test_login_bloque_par_ip(client):
    register(client, "client", "ip@test.com")
    post(client, "/logout")
    # 5 echecs sur 5 emails differents : c'est l'adresse IP qui est bloquee.
    for i in range(lushi.LOGIN_MAX_ATTEMPTS):
        r = post(client, "/login", {"email": f"inconnu{i}@test.com", "password": "x"})
        assert r.status_code == 400
    r = post(client, "/login", {"email": "ip@test.com", "password": "secret123"})
    assert r.status_code == 429
    with lushi.app.app_context():
        db = lushi.get_db()
        db.execute("DELETE FROM login_attempts")
        db.commit()
    assert post(client, "/login", {"email": "ip@test.com",
                                   "password": "secret123"}).status_code == 302


# --- Normalisation des telephones ------------------------------------------
def test_normalisation_telephone(client):
    assert lushi.normalize_phone("0812 345 678") == "+243812345678"
    assert lushi.normalize_phone("+216 20 123 456") == "+21620123456"
    assert lushi.normalize_phone("00243 812 345 678") == "+243812345678"
    assert lushi.normalize_phone("") == ""

    post(client, "/register", {"role": "client", "name": "T", "email": "tel@test.com",
                               "password": "secret123", "phone": "0812 345 678"})
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT phone FROM users WHERE email = 'tel@test.com'").fetchone()
    assert row["phone"] == "+243812345678"


# --- Abonnement : echeance ---------------------------------------------------
def test_abonnement_expire(client):
    owner = client
    register(owner, "owner", "owner-exp@test.com", name="O")
    create_restaurant(owner, "Resto Expire")
    assert "Resto Expire" in client.get("/restaurants").get_data(as_text=True)

    with lushi.app.app_context():
        db = lushi.get_db()
        db.execute(
            "UPDATE restaurants SET subscription_until = '2020-01-01', "
            "subscription_current_period_end = '2020-01-01'"
        )
        db.commit()

    anon = lushi.app.test_client()
    assert "Resto Expire" not in anon.get("/restaurants").get_data(as_text=True)
    r = anon.get("/restaurants/1")
    assert r.status_code == 302
    # La carte est protegee comme la page restaurant (adresse non divulguee).
    assert anon.get("/restaurants/1/map").status_code == 302
    # Le proprietaire garde l'acces a son restaurant.
    assert owner.get("/restaurants/1").status_code == 200
    assert owner.get("/restaurants/1/map").status_code == 200


# --- Abonnement : liste publique --------------------------------------------
def test_liste_publique_abonnement(client):
    owner = client
    register(owner, "owner", "owner-sub@test.com", name="O")
    create_restaurant(owner, "Visible Seulement Si Actif")
    assert "Visible Seulement Si Actif" in client.get("/restaurants").get_data(as_text=True)
    with lushi.app.app_context():
        db = lushi.get_db()
        db.execute("UPDATE restaurants SET subscription_status = 'cancelled'")
        db.commit()
    assert "Visible Seulement Si Actif" not in client.get("/restaurants").get_data(as_text=True)


# --- Telephones : validation E.164 -----------------------------------------
def test_telephones_valides_invalides(client):
    assert lushi.normalize_phone("812 345 678") == "+243812345678"
    assert lushi.normalize_phone("243812345678") == "+243812345678"
    assert lushi.is_valid_phone("+243812345678")
    assert lushi.is_valid_phone("+21620123456")
    assert not lushi.is_valid_phone("+2438123")      # trop court
    assert not lushi.is_valid_phone("+0123456789")   # indicatif a zero
    assert not lushi.is_valid_phone("0812345678")    # non normalise
    assert not lushi.is_valid_phone("abc")
    assert lushi.clean_phone("") == ("", None)
    assert lushi.clean_phone("abc")[0] is None

    # Inscription : numero invalide refuse avec un message clair.
    r = post(client, "/register", {"role": "client", "name": "T",
                                   "email": "tel-bad@test.com",
                                   "password": "secret123", "phone": "abc"})
    assert r.status_code == 400
    assert "Numéro de téléphone invalide" in r.get_data(as_text=True)

    # Inscription : numero local valide normalise en E.164.
    post(client, "/register", {"role": "owner", "name": "O",
                               "email": "tel-ok@test.com",
                               "password": "secret123", "phone": "0812 345 678"})
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT phone FROM users WHERE email = 'tel-ok@test.com'").fetchone()
    assert row["phone"] == "+243812345678"
    activate_subscription("tel-ok@test.com")

    # Restaurant : numero invalide refuse, numero local normalise.
    r = post(client, "/restaurants/new",
             {"name": "R", "address": "A", "owner_phone": "+2431"})
    assert r.status_code == 400
    assert "Numéro de téléphone invalide" in r.get_data(as_text=True)
    post(client, "/restaurants/new",
         {"name": "R", "address": "A", "owner_phone": "0812345678"})
    with lushi.app.app_context():
        db = lushi.get_db()
        # Active l'abonnement pour tester la suite (commande, livreur).
        db.execute("UPDATE restaurants SET subscription_status = 'active' WHERE id = 1")
        db.commit()
        row = db.execute(
            "SELECT owner_phone FROM restaurants WHERE id = 1").fetchone()
    assert row["owner_phone"] == "+243812345678"

    # Commande : telephone invalide refuse (aucune commande creee).
    post(client, "/restaurants/1/menu/new",
         {"name": "Pizza", "price": "5", "category": "Plats"})
    customer = lushi.app.test_client()
    register(customer, "client", "tel-client@test.com")
    post(customer, "/restaurants/1/cart/add", {"item_id": 1, "qty": 1})
    r = post(customer, "/restaurants/1/checkout",
             {"delivery_address": "Rue", "customer_phone": "12"})
    assert r.status_code == 302 and "/cart" in r.headers["Location"]
    with lushi.app.app_context():
        assert lushi.get_db().execute(
            "SELECT COUNT(*) AS n FROM orders").fetchone()["n"] == 0

    # Livreur : numero invalide refuse.
    post(customer, "/restaurants/1/checkout",
         {"delivery_address": "Rue", "customer_phone": "+243812345678"})
    post(client, "/orders/1/delivery-link")
    post(client, "/orders/1/delivery-link/send", {"courier_phone": "abc"})
    with lushi.app.app_context():
        assert lushi.get_db().execute(
            "SELECT courier_phone FROM orders WHERE id = 1").fetchone()["courier_phone"] is None


# --- En-tetes de securite ----------------------------------------------------
def test_entetes_securite(client):
    r = client.get("/")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Referrer-Policy"] == "same-origin"
    assert r.headers["X-Frame-Options"] == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in r.headers["Content-Security-Policy"]

    owner, customer, order = _commande_prete(client, "client-head@test.com")
    post(owner, "/orders/1/delivery-link")
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT delivery_token, invoice_token FROM orders WHERE id = 1").fetchone()

    # Pages a jeton public : aucun referent transmis.
    r = customer.get(f"/delivery/{row['delivery_token']}")
    assert r.status_code == 200
    assert r.headers["Referrer-Policy"] == "no-referrer"
    # La carte Google Maps reste integree : pas de directive frame-src.
    assert "frame-src" not in r.headers["Content-Security-Policy"]
    assert "output=embed" in r.get_data(as_text=True)

    r = customer.get(f"/invoice/{row['invoice_token']}.pdf")
    assert r.status_code == 200
    assert r.headers["Referrer-Policy"] == "no-referrer"


# --- Pages d'erreur propres --------------------------------------------------
def test_pages_erreur_404_500(client, monkeypatch):
    r = client.get("/page-qui-nexiste-pas")
    assert r.status_code == 404
    body = r.get_data(as_text=True)
    assert "Page introuvable" in body
    assert "Traceback" not in body

    # Force une erreur interne sur "/" (sans exposer le detail au navigateur).
    def boom(q=""):
        raise RuntimeError("secret interne")

    monkeypatch.setattr(lushi, "query_restaurants", boom)
    old = lushi.app.config.get("PROPAGATE_EXCEPTIONS")
    lushi.app.config["PROPAGATE_EXCEPTIONS"] = False
    try:
        r = client.get("/")
    finally:
        lushi.app.config["PROPAGATE_EXCEPTIONS"] = old
    assert r.status_code == 500
    body = r.get_data(as_text=True)
    assert "erreur interne" in body.lower()
    assert "secret interne" not in body
    assert "Traceback" not in body and "RuntimeError" not in body


# --- Audit des autorisations ------------------------------------------------
def test_audit_autorisations(client):
    """Un proprietaire n'agit que sur ses propres restaurants, plats et commandes."""
    owner_a = client
    register(owner_a, "owner", "owner-a@test.com", name="A")
    create_restaurant(owner_a, "Resto A")
    post(owner_a, "/restaurants/1/menu/new",
         {"name": "Pizza A", "price": "9.99", "category": "Plats"})

    customer = lushi.app.test_client()
    register(customer, "client", "client-audit@test.com")
    post(customer, "/restaurants/1/cart/add", {"item_id": 1, "qty": 1})
    post(customer, "/restaurants/1/checkout", {"delivery_address": "Rue 1"})
    post(owner_a, "/orders/1/delivery-link")

    owner_b = lushi.app.test_client()
    register(owner_b, "owner", "owner-b@test.com", name="B")
    create_restaurant(owner_b, "Resto B")

    # Modifier / supprimer le plat d'un autre proprietaire : refuse.
    post(owner_b, "/menu-items/1/edit",
         {"name": "Pirate", "price": "1", "category": "Plats"})
    post(owner_b, "/menu-items/1/delete")
    with lushi.app.app_context():
        item = lushi.get_db().execute("SELECT * FROM menu_items WHERE id = 1").fetchone()
    assert item is not None and item["name"] == "Pizza A"

    # Changer le statut d'une commande d'un autre : refuse.
    post(owner_b, "/orders/1/status", {"status": "delivered"})
    # Regenerer le lien de facture d'un autre : refuse.
    with lushi.app.app_context():
        token = lushi.get_db().execute(
            "SELECT invoice_token FROM orders WHERE id = 1").fetchone()["invoice_token"]
    post(owner_b, "/orders/1/invoice-link/regenerate")
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT status, invoice_token FROM orders WHERE id = 1").fetchone()
    assert row["status"] == "pending" and row["invoice_token"] == token

    # Modifier le restaurant d'un autre : refuse.
    post(owner_b, "/restaurants/1/edit",
         {"name": "Pirate", "address": "X", "owner_phone": "+243812345678"})
    with lushi.app.app_context():
        assert lushi.get_db().execute(
            "SELECT name FROM restaurants WHERE id = 1").fetchone()["name"] == "Resto A"


# --- Position du restaurant sur la carte -----------------------------------
def test_position_restaurant_sur_carte(client):
    owner = client
    register(owner, "owner", "owner-map@test.com", name="O")
    create_restaurant(owner)

    # La position s'enregistre avec le restaurant, pas sur la page carte.
    assert "Utiliser ma position actuelle" not in owner.get("/restaurants/1/map").get_data(as_text=True)
    assert "Utiliser ma position actuelle" in owner.get("/restaurants/1/edit").get_data(as_text=True)
    assert "position manquante" in owner.get("/owner").get_data(as_text=True)

    r = post(owner, "/restaurants/1/edit", {
        "name": "Lushi Foods Tunis", "address": "12 Avenue Habib Bourguiba, Tunis",
        "owner_name": "Ali", "owner_phone": "+21620000000",
        "latitude": "-4.327580", "longitude": "15.313570"})
    assert r.status_code == 302
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT latitude, longitude FROM restaurants WHERE id = 1").fetchone()
    assert round(row["latitude"], 6) == -4.32758
    assert round(row["longitude"], 6) == 15.31357

    # La carte (proprietaire et visiteur) utilise les coordonnees GPS.
    assert "-4.327580%2C15.313570" in owner.get("/restaurants/1/map").get_data(as_text=True)
    anon = lushi.app.test_client()
    assert "-4.327580%2C15.313570" in anon.get("/restaurants/1/map").get_data(as_text=True)
    assert "position manquante" not in owner.get("/owner").get_data(as_text=True)

    # Un autre proprietaire ne peut pas modifier la position.
    other = lushi.app.test_client()
    register(other, "owner", "owner-map2@test.com", name="B")
    post(other, "/restaurants/1/edit", {
        "name": "Pirate", "address": "X", "owner_phone": "+243812345678",
        "latitude": "1", "longitude": "2"})
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT name, latitude FROM restaurants WHERE id = 1").fetchone()
    assert row["name"] == "Lushi Foods Tunis"
    assert round(row["latitude"], 6) == -4.32758

    # Coordonnees invalides refusees (le formulaire est reaffiche).
    r = post(owner, "/restaurants/1/edit", {
        "name": "Lushi Foods Tunis", "address": "12 Avenue Habib Bourguiba, Tunis",
        "owner_phone": "+21620000000", "latitude": "999", "longitude": "2"})
    assert r.status_code == 400
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT latitude, longitude FROM restaurants WHERE id = 1").fetchone()
    assert round(row["latitude"], 6) == -4.32758
    assert round(row["longitude"], 6) == 15.31357


def test_inscription_avec_position(client):
    """La localisation est aussi demandee a l'inscription et pre-remplit le restaurant."""
    post(client, "/register", {
        "role": "owner", "name": "O", "email": "pos-user@test.com",
        "password": "secret123", "phone": "0812345678",
        "latitude": "-4.32", "longitude": "15.31"})
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT latitude, longitude FROM users WHERE email = 'pos-user@test.com'").fetchone()
    assert row["latitude"] == -4.32 and row["longitude"] == 15.31
    activate_subscription("pos-user@test.com")
    body = client.get("/restaurants/new").get_data(as_text=True)
    assert "-4.32" in body and "15.31" in body

    # Coordonnees invalides : inscription refusee avec un message clair.
    other = lushi.app.test_client()
    r = post(other, "/register", {
        "role": "client", "name": "T", "email": "pos-bad@test.com",
        "password": "secret123", "latitude": "999", "longitude": "2"})
    assert r.status_code == 400
    assert "Position invalide" in r.get_data(as_text=True)


def test_creation_restaurant_avec_position(client):
    register(client, "owner", "owner-map-create@test.com", name="O")
    r = post(client, "/restaurants/new", {
        "name": "R", "address": "A", "owner_phone": "+243812345678",
        "latitude": "4.3", "longitude": "15.3"})
    assert r.status_code == 302
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT latitude, longitude FROM restaurants WHERE id = 1").fetchone()
    assert row["latitude"] == 4.3 and row["longitude"] == 15.3

    # Position incomplete : creation refusee avec un message clair.
    r = post(client, "/restaurants/new", {
        "name": "R2", "address": "A2", "owner_phone": "+243812345678",
        "latitude": "4.3"})
    assert r.status_code == 400
    assert "Position incomplète" in r.get_data(as_text=True)


def test_adresse_google_maps(client, monkeypatch):
    """Le proprietaire peut fournir l'adresse Google Maps existante du restaurant."""
    # Lecture des liens Google Maps (et coordonnees brutes).
    url = "https://www.google.com/maps/place/Chez+Lushi/@-4.327580,15.313570,17z"
    assert lushi.parse_maps_location(url)[:2] == (-4.32758, 15.31357)
    assert lushi.parse_maps_location(
        "https://www.google.com/maps?q=-4.32,15.31")[:2] == (-4.32, 15.31)
    assert lushi.parse_maps_location(
        "https://maps.google.com/?ll=-4.32,15.31")[:2] == (-4.32, 15.31)
    assert lushi.parse_maps_location(
        "https://www.google.com/maps/place/X/data=!3d-4.32!4d15.31")[:2] == (-4.32, 15.31)
    assert lushi.parse_maps_location("-4.327580, 15.313570")[:2] == (-4.32758, 15.31357)

    # Lien court : resolution simulee (aucun acces reseau dans les tests).
    monkeypatch.setattr(
        lushi, "_resolve_maps_short_link",
        lambda url: ("https://www.google.com/maps/place/X/@4.3,15.3,17z", None),
    )
    assert lushi.parse_maps_location("https://maps.app.goo.gl/abc")[:2] == (4.3, 15.3)
    monkeypatch.setattr(
        lushi, "_resolve_maps_short_link",
        lambda url: (None, "Lien court impossible à résoudre."),
    )
    assert lushi.parse_maps_location("https://maps.app.goo.gl/abc")[2]

    # Lien non Google / texte / coordonnees hors bornes : erreur claire.
    assert lushi.parse_maps_location("https://example.com/@1,2")[2]
    assert lushi.parse_maps_location("abc")[2]
    assert lushi.parse_maps_location("999,2")[2]

    # Enregistrement avec le restaurant, en collant un lien Google Maps.
    register(client, "owner", "owner-gmaps@test.com", name="O")
    create_restaurant(client)
    r = post(client, "/restaurants/1/edit", {
        "name": "Lushi Foods Tunis", "address": "12 Avenue Habib Bourguiba, Tunis",
        "owner_name": "Ali", "owner_phone": "+21620000000",
        "maps_address": "https://www.google.com/maps/place/X/@-4.327580,15.313570,17z"})
    assert r.status_code == 302
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT latitude, longitude FROM restaurants WHERE id = 1").fetchone()
    assert round(row["latitude"], 6) == -4.32758
    assert round(row["longitude"], 6) == 15.31357

    # Un lien invalide ne modifie pas la position enregistree (formulaire refuse).
    r = post(client, "/restaurants/1/edit", {
        "name": "Lushi Foods Tunis", "address": "12 Avenue Habib Bourguiba, Tunis",
        "owner_phone": "+21620000000", "maps_address": "https://example.com/xyz"})
    assert r.status_code == 400
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT latitude FROM restaurants WHERE id = 1").fetchone()
    assert round(row["latitude"], 6) == -4.32758


# --- Tailles et ingredients -------------------------------------------------
def _plat_avec_options(client):
    """Cree un restaurant actif + un plat avec 2 tailles et 2 ingredients."""
    register(client, "owner", "owner-options@test.com", name="O")
    create_restaurant(client)
    r = post(client, "/restaurants/1/menu/new", {
        "name": "Pizza Options", "category": "Plats", "price": "10",
        "size_label": ["Petite", "Grande"],
        "size_detail": ["26 cm", "40 cm"],
        "size_price": ["0", "2"],
        "size_price_currency": ["USD", "USD"],
        "extra_name": ["Fromage", "Olives"],
        "extra_price": ["1", "0.5"],
        "extra_price_currency": ["USD", "USD"],
    })
    assert r.status_code == 302
    with lushi.app.app_context():
        db = lushi.get_db()
        sizes = db.execute("SELECT * FROM menu_item_sizes ORDER BY id").fetchall()
        extras = db.execute("SELECT * FROM menu_item_extras ORDER BY id").fetchall()
    return sizes, extras


def test_tailles_ingredients_prix_serveur(client):
    sizes, extras = _plat_avec_options(client)
    assert [s["label"] for s in sizes] == ["Petite", "Grande"]
    assert sizes[0]["is_default"] == 1
    assert [e["name"] for e in extras] == ["Fromage", "Olives"]

    customer = lushi.app.test_client()
    register(customer, "client", "client-options@test.com")
    post(customer, "/restaurants/1/cart/add", {
        "item_id": 1, "size_id": sizes[1]["id"],
        "extra_ids": [extras[0]["id"], extras[1]["id"]], "qty": 2,
    })
    with customer.session_transaction() as sess:
        ligne = next(
            v for v in sess["cart"]["1"].values()
            if isinstance(v, dict) and v["size_id"] == sizes[1]["id"]
        )
    assert ligne["qty"] == 2
    assert sorted(ligne["extras"]) == [extras[0]["id"], extras[1]["id"]]
    body = customer.get("/restaurants/1/cart").get_data(as_text=True)
    # 10 USD + 2 + 1 + 0.5 = 13.50 USD par unite, x2 = 27.00 USD.
    assert "13.50 $" in body and "27.00 $" in body
    assert "Taille : Grande" in body and "Ingrédients : Fromage, Olives" in body

    # Ajout identique : fusion (plafond 99) ; choix different : ligne separee.
    post(customer, "/restaurants/1/cart/add", {
        "item_id": 1, "size_id": sizes[1]["id"],
        "extra_ids": [extras[0]["id"], extras[1]["id"]], "qty": 1,
    })
    post(customer, "/restaurants/1/cart/add", {
        "item_id": 1, "size_id": sizes[0]["id"], "qty": 1,
    })
    post(customer, "/restaurants/1/cart/add", {
        "item_id": 1, "size_id": sizes[1]["id"],
        "extra_ids": [extras[0]["id"], extras[1]["id"]], "qty": 200,
    })
    with customer.session_transaction() as sess:
        lignes = [v for v in sess["cart"]["1"].values() if isinstance(v, dict)]
    par_taille = {
        "Petite" if ligne["size_id"] == sizes[0]["id"] else "Grande": ligne["qty"]
        for ligne in lignes
    }
    assert par_taille == {"Petite": 1, "Grande": 99}
    assert len(lignes) == 2

    # Commande : instantane des options dans order_items + facture.
    r = post(customer, "/restaurants/1/checkout", {
        "delivery_address": "Rue Options, Kinshasa"})
    assert r.status_code == 302 and "/orders/1/invoice" in r.headers["Location"]
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT * FROM order_items WHERE size_label = 'Grande'").fetchone()
    assert row["size_label"] == "Grande"
    assert row["extras_label"] == "Fromage, Olives"
    assert row["unit_amount"] == 1350 and row["unit_currency"] == "USD"
    body = customer.get("/orders/1/invoice").get_data(as_text=True)
    assert "Taille : Grande" in body and "Ingrédients : Fromage, Olives" in body
    # Le PDF dessine le meme texte de facture (taille + ingredients).
    with lushi.app.app_context():
        details = lushi.get_order_details(1)
        texte = lushi.build_invoice_text(
            details["restaurant"], details["order"], details["items"])
    assert "Taille : Grande" in texte and "Ingrédients : Fromage, Olives" in texte


def test_taille_ingredient_invalide(client):
    sizes, extras = _plat_avec_options(client)
    # Deuxieme plat sans options.
    post(client, "/restaurants/1/menu/new", {
        "name": "Salade simple", "category": "Entrées", "price": "5"})
    with lushi.app.app_context():
        autre_taille = lushi.get_db().execute(
            "INSERT INTO menu_item_sizes (menu_item_id, label, price_cents, price_currency, price_amount, position) "
            "VALUES (2, 'Geante', 0, 'USD', 0, 0) RETURNING id").fetchone()["id"]
        lushi.get_db().commit()
    customer = lushi.app.test_client()
    register(customer, "client", "client-invalid@test.com")
    # Taille d'un autre plat : refus.
    r = post(customer, "/restaurants/1/cart/add", {
        "item_id": 1, "size_id": autre_taille, "qty": 1})
    assert r.status_code == 302
    with customer.session_transaction() as sess:
        assert not sess.get("cart")
    # Ingredient d'un autre plat : refus.
    with lushi.app.app_context():
        db = lushi.get_db()
        cur = db.execute(
            "INSERT INTO menu_item_extras (menu_item_id, name, price_cents, price_currency, price_amount, position) "
            "VALUES (2, 'Menthe', 0, 'USD', 0, 0)")
        autre_extra = cur.lastrowid
        db.commit()
    post(customer, "/restaurants/1/cart/add", {
        "item_id": 1, "extra_ids": [autre_extra], "qty": 1})
    with customer.session_transaction() as sess:
        assert not sess.get("cart")


def test_devise_supplement_cdf_exacte(client):
    register(client, "owner", "owner-opt-cdf@test.com", name="O")
    create_restaurant(client)
    with client.session_transaction() as sess:
        sess["currency"] = "CDF"
    post(client, "/restaurants/1/menu/new", {
        "name": "Poulet CDF", "category": "Plats", "price": "5000",
        "size_label": ["Grande"], "size_price": ["1000"],
        "size_price_currency": ["CDF"],
        "extra_name": ["Pili-pili"], "extra_price": ["500"],
        "extra_price_currency": ["CDF"],
    })
    with lushi.app.app_context():
        size = lushi.get_db().execute("SELECT * FROM menu_item_sizes").fetchone()
        extra = lushi.get_db().execute("SELECT * FROM menu_item_extras").fetchone()
    assert size["price_currency"] == "CDF" and size["price_amount"] == 1000
    assert extra["price_currency"] == "CDF" and extra["price_amount"] == 500
    customer = lushi.app.test_client()
    register(customer, "client", "client-cdf-opt@test.com")
    with customer.session_transaction() as sess:
        sess["currency"] = "CDF"
    post(customer, "/restaurants/1/cart/add", {
        "item_id": 1, "size_id": size["id"], "extra_ids": [extra["id"]], "qty": 1})
    body = customer.get("/restaurants/1/cart").get_data(as_text=True)
    assert "6 500.00 FC" in body  # 5000 + 1000 + 500, exact en CDF


def test_suppression_cascade_options(client):
    sizes, extras = _plat_avec_options(client)
    with lushi.app.app_context():
        db = lushi.get_db()
        db.execute(
            "UPDATE menu_item_extras SET image_filename = 'ingredient.png' WHERE id = 1")
        db.commit()
    image_path = os.path.join(lushi.UPLOAD_FOLDER, "ingredient.png")
    with open(image_path, "wb") as handle:
        handle.write(PNG)
    post(client, "/menu-items/1/delete")
    with lushi.app.app_context():
        db = lushi.get_db()
        assert db.execute("SELECT COUNT(*) FROM menu_item_sizes").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM menu_item_extras").fetchone()[0] == 0
    assert not os.path.exists(image_path)


def test_plat_sans_options_inchange(client):
    register(client, "owner", "owner-sans-options@test.com", name="O")
    create_restaurant(client)
    post(client, "/restaurants/1/menu/new", {
        "name": "Simple", "category": "Plats", "price": "5"})
    customer = lushi.app.test_client()
    register(customer, "client", "client-simple@test.com")
    post(customer, "/restaurants/1/cart/add", {"item_id": 1, "qty": 3})
    with customer.session_transaction() as sess:
        assert sess["cart"]["1"]["1"] == 3  # ancien format conserve
    body = customer.get("/restaurants/1/cart").get_data(as_text=True)
    assert "Simple" in body
    post(customer, "/restaurants/1/checkout", {"delivery_address": "Rue simple"})
    with lushi.app.app_context():
        ligne = lushi.get_db().execute(
            "SELECT * FROM order_items WHERE order_id = 1").fetchone()
    assert ligne["size_label"] is None
    assert ligne["extras_label"] is None
    assert ligne["quantity"] == 3



def test_abonnement_sans_paiement_en_ligne(client):
    register(client, "owner", "owner-direct@test.com", name="O")
    create_restaurant(client, activate=False)
    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.update_admin_settings(db, {"airtel_money_number": "+243800000001"})
        db.commit()

    body = client.get("/subscribe").get_data(as_text=True)
    assert "Airtel Money" in body
    assert "15 USD" in body and "30 USD" in body
    assert "Stripe" not in body

    # Le paiement passe par l'etape Airtel Money (mode manuel par defaut).
    r = post(client, "/subscribe", {"action": "pay_airtel", "msisdn": "+243812345678"})
    assert r.status_code == 302 and "step=manual" in r.headers["Location"]
    body = client.get(r.headers["Location"]).get_data(as_text=True)
    assert "+243800000001" in body
    assert "Payer avec Airtel Money" in body
    # L'ancien portail de facturation renvoie vers la page d'abonnement.
    r = client.get("/billing/portal")
    assert r.status_code == 302 and r.headers["Location"].endswith("/subscribe")
    assert "stripe" not in {rule.rule for rule in lushi.app.url_map.iter_rules()}


def test_client_ne_peut_pas_s_abonner(client):
    customer = lushi.app.test_client()
    register(customer, "client", "client-direct@test.com")
    r = post(customer, "/subscribe", {"restaurant_id": 1})
    assert r.status_code == 302 and r.headers["Location"].endswith("/subscribe")


def create_admin(email="admin@test.com", password="admin1234", name="Admin"):
    """Cree un compte administrateur (role admin dans users)."""
    with lushi.app.app_context():
        db = lushi.get_db()
        cur = db.execute(
            "INSERT INTO users (email, password_hash, role, name, created_at) "
            "VALUES (?, ?, 'admin', ?, ?)",
            (email, lushi.generate_password_hash(password), name, lushi.now_iso()),
        )
        db.commit()
        return cur.lastrowid


def login_admin(client, email="admin@test.com", password="admin1234"):
    return post(client, "/login", {"email": email, "password": password})


def owner_id_of(email):
    with lushi.app.app_context():
        return lushi.get_db().execute(
            "SELECT id FROM users WHERE email = ?", (email,)
        ).fetchone()["id"]


def set_subscription(email, period_end=None, grace_days=None, manual_block=0,
                     plan_code=None):
    with lushi.app.app_context():
        db = lushi.get_db()
        owner = db.execute(
            "SELECT id FROM users WHERE email = ?", (email,)
        ).fetchone()
        lushi.ensure_subscription(owner["id"], db)
        fields = ["current_period_end = ?", "grace_days = ?", "manual_block = ?"]
        values = [
            period_end.isoformat() if hasattr(period_end, "isoformat") else period_end,
            grace_days,
            1 if manual_block else 0,
        ]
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


def test_acces_espace_admin_reserve(client):
    owner = client
    register(owner, "owner", "owner-admin1@test.com", name="O")
    create_restaurant(owner, activate=False)

    # Un proprietaire ou un client connecte recoit un 403 sur l'espace admin.
    r = owner.get("/admin")
    assert r.status_code == 403
    r = post(owner, "/admin/subscriptions/1/block", {"blocked": "1"})
    assert r.status_code == 403
    customer = lushi.app.test_client()
    register(customer, "client", "client-admin1@test.com")
    r = customer.get("/admin")
    assert r.status_code == 403

    # Non connecte : redirection vers /login (pas de page /admin/login).
    anon = lushi.app.test_client()
    r = anon.get("/admin")
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    assert anon.get("/admin/login").headers["Location"].endswith("/login")

    # Aucune route d'activation directe par restaurant n'existe plus.
    rules = {rule.rule for rule in lushi.app.url_map.iter_rules()}
    assert "/admin/restaurants/<int:restaurant_id>/activate" not in rules
    assert "/admin/restaurants/<int:restaurant_id>/deactivate" not in rules
    assert "/admin/restaurants/<int:restaurant_id>/activate" not in rules

    # Le role admin est refuse a l'inscription, meme falsifie.
    fake = post(anon, "/register", {
        "role": "admin", "name": "Pirate", "email": "pirate-admin@test.com",
        "password": "secret123",
    })
    assert fake.status_code == 400
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT * FROM users WHERE email = 'pirate-admin@test.com'"
        ).fetchone()
    assert row is None

    # Aucun lien /admin dans l'interface publique.
    home = anon.get("/").get_data(as_text=True)
    assert "/admin" not in home

    # Mauvais mot de passe refuse.
    create_admin()
    r = post(anon, "/login", {"email": "admin@test.com", "password": "mauvais"})
    assert r.status_code == 400
    r = login_admin(anon)
    assert r.status_code == 302 and r.headers["Location"].endswith("/admin")
    assert anon.get("/admin").status_code == 200


def test_admin_actions_et_aucun_acces_client(client, monkeypatch):
    owner, customer, order = _commande_prete(client)
    other_owner = lushi.app.test_client()
    register(other_owner, "owner", "owner-admin2@test.com", name="Nouveau")
    create_restaurant(other_owner, name="Nouveau Resto", activate=False)
    other_id = owner_id_of("owner-admin2@test.com")
    owner_id = owner_id_of("owner-liens@test.com")

    with lushi.app.app_context():
        token_row = lushi.get_db().execute(
            "SELECT delivery_token, invoice_token FROM orders WHERE id = 1"
        ).fetchone()
        delivery_token = token_row["delivery_token"]
        invoice_token = token_row["invoice_token"]

    create_admin()
    admin = lushi.app.test_client()
    login_admin(admin)

    # Toutes les pages admin s'affichent et n'interrogent jamais les tables
    # de commandes, factures, notifications ou plats.
    queries = []
    real_get_db = lushi.get_db

    def traced_get_db():
        db = real_get_db()
        db.set_trace_callback(queries.append)
        return db

    monkeypatch.setattr(lushi, "get_db", traced_get_db)

    pages = [
        "/admin",
        "/admin/subscriptions",
        "/admin/payments",
        "/admin/calendar",
        "/admin/settings",
    ]
    for url in pages:
        resp = admin.get(url)
        assert resp.status_code == 200, url
        body = resp.get_data(as_text=True)
        assert "F-000001" not in body
        assert "Rue 1" not in body
        assert "client-liens@test.com" not in body
    sql = "\n".join(queries).lower()
    for table in ("orders", "order_items", "notifications", "menu_items"):
        pattern = r"\b" + table + r"\b"
        assert re.search(pattern, sql) is None, (table, sql[:500])

    # L'admin voit les proprietaires, contacts et restaurants (abonnements).
    html = admin.get("/admin/subscriptions").get_data(as_text=True)
    assert "Nouveau Resto" in html and "Lushi Foods Tunis" in html
    assert "owner-admin2@test.com" in html

    # L'admin ne voit ni commandes, ni factures, ni suivi, ni panier, ni plats.
    forbidden_gets = [
        "/orders/1/invoice",
        "/orders/1/invoice/download",
        f"/invoice/{invoice_token}.pdf",
        f"/delivery/{delivery_token}",
        "/orders",
        "/owner",
        "/restaurants/1",
        "/restaurants/1/map",
        "/restaurants/1/cart",
    ]
    for url in forbidden_gets:
        resp = admin.get(url)
        assert resp.status_code == 403, (url, resp.status_code)
    assert post(admin, "/orders/1/status", {"status": "delivered"}).status_code == 403
    assert post(admin, "/orders/1/delivery-link").status_code == 403
    assert post(admin, "/restaurants/1/cart/add", {"item_id": 1, "qty": 1}).status_code == 403
    assert post(admin, "/restaurants/1/checkout", {"delivery_address": "X"}).status_code == 403
    assert post(admin, "/notifications/read").status_code == 403

    # Enregistrement d'un paiement de 3 mois : prolonge et reactive.
    r = post(admin, f"/admin/subscriptions/{other_id}/payment", {
        "amount": "45", "currency": "USD", "mode": "mobile_money",
        "periods": "3", "reference": "MM-001", "note": "Mobile money",
        "paid_at": lushi.local_today().isoformat(),
    })
    assert r.status_code == 302
    with lushi.app.app_context():
        db = lushi.get_db()
        sub = db.execute(
            "SELECT * FROM subscriptions WHERE owner_id = ?", (other_id,)
        ).fetchone()
        assert sub["current_period_end"]
        pay = db.execute(
            "SELECT * FROM subscription_payments WHERE owner_id = ? ORDER BY id DESC",
            (other_id,),
        ).fetchone()
        assert pay["status"] == "confirmed"
        assert pay["amount_minor"] == 4500 and pay["currency"] == "USD"
        assert pay["periods"] == 3 and pay["plan_code"] == "standard"
        assert pay["reference"] == "MM-001" and pay["note"] == "Mobile money"
        assert pay["recorded_by"] == "admin"
        log = db.execute(
            "SELECT * FROM admin_audit_log WHERE action = 'enregistrer_paiement' ORDER BY id DESC"
        ).fetchone()
        assert log["admin_email"] == "admin@test.com"
        assert log["owner_id"] == other_id and log["subscription_id"] == sub["id"]

    anon = lushi.app.test_client()
    assert "Nouveau Resto" in anon.get("/restaurants").get_data(as_text=True)

    # Montant insuffisant : refuse sans case "accepter quand meme".
    with lushi.app.app_context():
        count_before = lushi.get_db().execute(
            "SELECT COUNT(*) FROM subscription_payments WHERE owner_id = ?",
            (other_id,),
        ).fetchone()[0]
    r = post(admin, f"/admin/subscriptions/{other_id}/payment", {
        "amount": "10", "currency": "USD", "periods": "1",
        "paid_at": lushi.local_today().isoformat(),
    })
    assert r.status_code == 302
    with lushi.app.app_context():
        db = lushi.get_db()
        assert db.execute(
            "SELECT COUNT(*) FROM subscription_payments WHERE owner_id = ?",
            (other_id,),
        ).fetchone()[0] == count_before
        assert db.execute(
            "SELECT COUNT(*) FROM subscription_payments WHERE amount_minor = 1000"
        ).fetchone()[0] == 0

    # Avec la case explicite, le paiement incomplet est accepte.
    r = post(admin, f"/admin/subscriptions/{other_id}/payment", {
        "amount": "10", "currency": "USD", "periods": "1",
        "paid_at": lushi.local_today().isoformat(), "accept_underpaid": "1",
    })
    assert r.status_code == 302
    with lushi.app.app_context():
        row = lushi.get_db().execute(
            "SELECT * FROM subscription_payments WHERE amount_minor = 1000"
        ).fetchone()
        assert row is not None and row["status"] == "confirmed"

    # Programmer une echeance, prolonger de N jours, changer de formule.
    r = post(admin, f"/admin/subscriptions/{other_id}/period", {
        "period_end": "2030-01-15",
    })
    assert r.status_code == 302
    r = post(admin, f"/admin/subscriptions/{other_id}/extend", {"days": "10"})
    assert r.status_code == 302
    with lushi.app.app_context():
        db = lushi.get_db()
        sub = db.execute(
            "SELECT * FROM subscriptions WHERE owner_id = ?", (other_id,)
        ).fetchone()
        assert sub["current_period_end"] == "2030-01-25"
        resto = db.execute(
            "SELECT * FROM restaurants WHERE owner_id = ?", (other_id,)
        ).fetchone()
        assert resto["subscription_current_period_end"] == "2030-01-25"

    r = post(admin, f"/admin/subscriptions/{other_id}/plan", {"plan_code": "business"})
    assert r.status_code == 302
    with lushi.app.app_context():
        db = lushi.get_db()
        sub = db.execute(
            "SELECT * FROM subscriptions WHERE owner_id = ?", (other_id,)
        ).fetchone()
        assert sub["plan_code"] == "business"
        assert sub["current_period_end"] == "2030-01-25"

    # Le nouveau prix (30 USD) s'applique au prochain paiement, pas avant.
    r = post(admin, f"/admin/subscriptions/{other_id}/payment", {
        "amount": "15", "currency": "USD", "periods": "1",
        "paid_at": "2030-01-10",
    })
    assert r.status_code == 302
    with lushi.app.app_context():
        db = lushi.get_db()
        assert db.execute(
            "SELECT COUNT(*) FROM subscription_payments WHERE owner_id = ? AND amount_minor = 1500 AND paid_at = '2030-01-10'",
            (other_id,),
        ).fetchone()[0] == 0
    r = post(admin, f"/admin/subscriptions/{other_id}/payment", {
        "amount": "66000", "currency": "CDF", "periods": "1",
        "paid_at": "2030-01-10",
    })
    assert r.status_code == 302
    with lushi.app.app_context():
        db = lushi.get_db()
        pay = db.execute(
            "SELECT * FROM subscription_payments WHERE owner_id = ? ORDER BY id DESC",
            (other_id,),
        ).fetchone()
        assert pay["plan_code"] == "business"
        assert pay["currency"] == "CDF" and pay["amount_minor"] == 66000
        assert pay["reference_amount_cents"] == 3000
        assert pay["status"] == "confirmed"
        sub = db.execute(
            "SELECT * FROM subscriptions WHERE owner_id = ?", (other_id,)
        ).fetchone()
        assert sub["current_period_end"] == "2030-02-25"

    # Grace propre, notes internes, blocage/deblocage manuel avec audit.
    assert post(admin, f"/admin/subscriptions/{other_id}/grace", {
        "grace_days": "5",
    }).status_code == 302
    assert post(admin, f"/admin/subscriptions/{other_id}/notes", {
        "notes": "Client fidele, payer par mobile money",
    }).status_code == 302
    assert post(admin, f"/admin/subscriptions/{other_id}/block", {
        "blocked": "1",
    }).status_code == 302
    with lushi.app.app_context():
        db = lushi.get_db()
        sub = db.execute(
            "SELECT * FROM subscriptions WHERE owner_id = ?", (other_id,)
        ).fetchone()
        assert sub["grace_days"] == 5
        assert "Client fidele" in sub["notes"]
        assert sub["manual_block"] == 1
        assert lushi.subscription_state(other_id, db=db) == "blocked"
    assert "Nouveau Resto" not in anon.get("/restaurants").get_data(as_text=True)
    html = admin.get("/admin/subscriptions?state=blocked").get_data(as_text=True)
    assert "owner-admin2@test.com" in html
    html = admin.get("/admin/subscriptions?q=owner-admin2@test.com").get_data(as_text=True)
    assert "owner-admin2@test.com" in html
    assert "Nouveau Resto" in html
    html = admin.get(f"/admin/subscriptions?q=owner-admin2@test.com&plan=business").get_data(as_text=True)
    assert "Nouveau Resto" in html
    assert post(admin, f"/admin/subscriptions/{other_id}/block", {
        "blocked": "0",
    }).status_code == 302
    assert "Nouveau Resto" in anon.get("/restaurants").get_data(as_text=True)

    # Le journal contient toutes les actions (qui, quoi, quand, abonnement).
    with lushi.app.app_context():
        actions = {
            row["action"] for row in lushi.get_db().execute(
                "SELECT action FROM admin_audit_log WHERE admin_email = 'admin@test.com'"
            ).fetchall()
        }
    for expected in (
        "enregistrer_paiement", "modifier_echeance", "prolonger_abonnement",
        "changer_formule", "regler_grace", "modifier_notes",
        "bloquer_manuellement", "debloquer_manuellement",
    ):
        assert expected in actions

    # Calendrier : navigation mensuelle, jour selectionne, a relancer.
    set_subscription("owner-admin2@test.com", period_end="2030-01-15", grace_days=5)
    set_subscription("owner-liens@test.com", period_end="2029-12-01", grace_days=0)
    cal = admin.get("/admin/calendar?month=2030-01&day=2030-01-15")
    assert cal.status_code == 200
    cal_html = cal.get_data(as_text=True)
    assert "2030" in cal_html and "Nouveau Resto" in cal_html
    assert "Échéances et blocages" in cal_html
    assert "À relancer" in cal_html
    assert admin.get("/admin/calendar?month=2030-02").status_code == 200
    assert admin.get("/admin/calendar?month=2029-12").status_code == 200

    # File des paiements pending : Confirmer / Refuser.
    today = lushi.local_today()
    with lushi.app.app_context():
        db = lushi.get_db()
        pid_confirm = lushi.record_payment(
            owner_id=other_id, amount="30", currency="USD", mode="cash",
            paid_at=today.isoformat(), periods=1, status="pending",
            recorded_by="owner", recorded_by_id=other_id, db=db,
        )
        pid_reject = lushi.record_payment(
            owner_id=other_id, amount="30", currency="USD", mode="cash",
            paid_at=today.isoformat(), periods=1, status="pending",
            recorded_by="owner", recorded_by_id=other_id, db=db,
        )
        db.commit()
        end_before = db.execute(
            "SELECT current_period_end FROM subscriptions WHERE owner_id = ?",
            (other_id,),
        ).fetchone()["current_period_end"]
    html = admin.get("/admin/payments").get_data(as_text=True)
    assert "Déclarations en attente" in html
    assert post(admin, f"/admin/payments/{pid_reject}/reject").status_code == 302
    with lushi.app.app_context():
        db = lushi.get_db()
        assert db.execute(
            "SELECT current_period_end FROM subscriptions WHERE owner_id = ?",
            (other_id,),
        ).fetchone()["current_period_end"] == end_before
    assert post(admin, f"/admin/payments/{pid_confirm}/confirm").status_code == 302
    with lushi.app.app_context():
        db = lushi.get_db()
        assert db.execute(
            "SELECT status FROM subscription_payments WHERE id = ?", (pid_reject,)
        ).fetchone()["status"] == "rejected"
        assert db.execute(
            "SELECT status, period_end FROM subscription_payments WHERE id = ?",
            (pid_confirm,),
        ).fetchone()["status"] == "confirmed"
        assert db.execute(
            "SELECT current_period_end FROM subscriptions WHERE owner_id = ?",
            (other_id,),
        ).fetchone()["current_period_end"] != end_before

    # Reglages : prix, delais, instructions, rappels WhatsApp desactives par defaut.
    with lushi.app.app_context():
        settings = lushi.get_admin_settings()
        assert settings["subscription_reminders_enabled"] == 0
    r = post(admin, "/admin/settings", {
        "price_standard": "20", "price_business": "40",
        "period_months": "1", "default_grace_days": "4",
        "reminder_days": "10", "payment_instructions": "Payez via Airtel Money 0999",
        "subscription_reminders_present": "1",
    })
    assert r.status_code == 302
    with lushi.app.app_context():
        db = lushi.get_db()
        plans = {
            row["code"]: row["price_cents"]
            for row in db.execute("SELECT * FROM plans").fetchall()
        }
        assert plans["standard"] == 2000 and plans["business"] == 4000
        settings = lushi.get_admin_settings()
        assert settings["default_grace_days"] == 4
        assert settings["reminder_days"] == 10
        assert "Airtel Money" in settings["payment_instructions"]
        assert settings["subscription_reminders_enabled"] == 0
    sub_html = other_owner.get("/subscribe").get_data(as_text=True)
    assert "20 USD" in sub_html and "40 USD" in sub_html
    r = post(other_owner, "/subscribe", {"action": "pay_airtel"})
    assert r.status_code == 302 and "step=manual" in r.headers["Location"]
    manual_html = other_owner.get(r.headers["Location"]).get_data(as_text=True)
    assert "Airtel Money 0999" in manual_html

    # Le formulaire admin est protege par CSRF : sans jeton, aucune action.
    raw = admin.post(f"/admin/subscriptions/{other_id}/block", data={"blocked": "1"})
    assert raw.status_code == 302
    with lushi.app.app_context():
        sub = lushi.get_subscription(other_id)
        assert sub["manual_block"] == 0


def test_admin_dashboard_indicateurs(client):
    owner = client
    register(owner, "owner", "owner-dash@test.com", name="Dash Owner")
    create_restaurant(owner, name="Resto Dash")
    owner_id = owner_id_of("owner-dash@test.com")
    today = lushi.local_today()
    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.ensure_subscription(owner_id, db)
        lushi.record_payment(
            owner_id=owner_id, amount="15", currency="USD", mode="cash",
            paid_at=today.isoformat(), periods=1, status="confirmed",
            recorded_by="admin", recorded_by_id=1, db=db,
        )
        db.execute(
            "UPDATE subscriptions SET current_period_end = ? WHERE owner_id = ?",
            ((today + lushi.timedelta(days=5)).isoformat(), owner_id),
        )
        db.execute(
            "INSERT INTO site_stats_daily (day, unique_visitors, page_views) VALUES (?, 3, 8)",
            (today.isoformat(),),
        )
        db.execute(
            "INSERT INTO site_stats_daily (day, unique_visitors, page_views) VALUES (?, 2, 5)",
            ((today - lushi.timedelta(days=1)).isoformat(),),
        )
        db.commit()
    admin = lushi.app.test_client()
    create_admin()
    login_admin(admin)
    body = admin.get("/admin").get_data(as_text=True)
    assert "Restaurants actifs" in body
    assert "Tableau de bord" in body
    assert "15.00 USD" in body
    assert "33 000.00 FC" in body
    assert "Resto Dash" in body  # echeance dans les 30 prochains jours
    assert "Visiteurs aujourd'hui" in body


def test_etats_abonnement_et_record_payment(client):
    from datetime import date
    register(client, "owner", "owner-etats@test.com", name="Etats")
    owner_id = owner_id_of("owner-etats@test.com")
    today = date(2026, 6, 10)
    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.ensure_subscription(owner_id, db)
        db.execute(
            "UPDATE subscriptions SET current_period_end = ?, grace_days = NULL, manual_block = 0 WHERE owner_id = ?",
            (date(2026, 7, 10).isoformat(), owner_id),
        )
        db.commit()
        # active
        assert lushi.subscription_state(owner_id, today, db) == "active"
        # renewal_due : echeance dans le preavis (7 jours par defaut)
        db.execute("UPDATE subscriptions SET current_period_end = ? WHERE owner_id = ?",
                   (date(2026, 6, 13).isoformat(), owner_id))
        db.commit()
        assert lushi.subscription_state(owner_id, today, db) == "renewal_due"
        # late : echeance depassee dans la grace
        db.execute("UPDATE subscriptions SET current_period_end = ? WHERE owner_id = ?",
                   (date(2026, 6, 9).isoformat(), owner_id))
        db.commit()
        assert lushi.subscription_state(owner_id, today, db) == "late"
        # blocked : echeance + grace depassees
        db.execute("UPDATE subscriptions SET current_period_end = ? WHERE owner_id = ?",
                   (date(2026, 6, 5).isoformat(), owner_id))
        db.commit()
        assert lushi.subscription_state(owner_id, today, db) == "blocked"
        # paiement pending : payment_pending, sans effet sur les dates ; bloque
        # reste bloque.
        pending_id = lushi.record_payment(
            owner_id=owner_id, amount="15", currency="USD", mode="mobile_money",
            paid_at=today.isoformat(), status="pending", recorded_by="owner",
            recorded_by_id=owner_id, db=db,
        )
        db.commit()
        assert lushi.subscription_state(owner_id, today, db) == "blocked"
        db.execute("UPDATE subscriptions SET current_period_end = ? WHERE owner_id = ?",
                   (date(2026, 7, 10).isoformat(), owner_id))
        db.commit()
        assert lushi.subscription_state(owner_id, today, db) == "payment_pending"
        sub = lushi.get_subscription(owner_id, db)
        assert sub["current_period_end"] == "2026-07-10"
        # rejet : aucun effet, retour a l'etat actif
        lushi.reject_payment(pending_id, admin_id=1, db=db)
        db.commit()
        assert lushi.subscription_state(owner_id, today, db) == "active"
        # confirme : prolonge l'echeance non depassee
        lushi.record_payment(
            owner_id=owner_id, amount="15", currency="USD", mode="cash",
            paid_at="2026-06-10", periods=1, status="confirmed",
            recorded_by="admin", recorded_by_id=1, db=db,
        )
        assert lushi.get_subscription(owner_id, db)["current_period_end"] == "2026-08-10"
        # confirme apres echeance : part de la date de paiement
        db.execute("UPDATE subscriptions SET current_period_end = ? WHERE owner_id = ?",
                   (date(2026, 5, 1).isoformat(), owner_id))
        db.commit()
        lushi.record_payment(
            owner_id=owner_id, amount="33000", currency="CDF", mode="bank",
            paid_at="2026-06-10", periods=1, status="confirmed",
            recorded_by="admin", recorded_by_id=1, db=db,
        )
        assert lushi.get_subscription(owner_id, db)["current_period_end"] == "2026-07-10"
        pay = db.execute(
            "SELECT * FROM subscription_payments WHERE owner_id = ? ORDER BY id DESC",
            (owner_id,),
        ).fetchone()
        assert pay["currency"] == "CDF" and pay["amount_minor"] == 33000
        assert lushi.payment_usd_cents(pay) == 1500
        assert lushi.get_subscription(owner_id, db)["current_period_end"] == "2026-07-10"
        # montant insuffisant refuse sauf acceptation explicite
        with pytest.raises(ValueError):
            lushi.record_payment(
                owner_id=owner_id, amount="5", currency="USD", mode="cash",
                paid_at="2026-06-10", status="confirmed",
                recorded_by="admin", recorded_by_id=1, db=db,
            )
        db.rollback()
        lushi.record_payment(
            owner_id=owner_id, amount="5", currency="USD", mode="cash",
            paid_at="2026-06-10", status="confirmed", recorded_by="admin",
            recorded_by_id=1, accept_underpaid=True, db=db,
        )
        # blocage manuel : prioritaire, jamais leve par un paiement
        db.execute(
            "UPDATE subscriptions SET current_period_end = ?, manual_block = 1 WHERE owner_id = ?",
            ((today + lushi.timedelta(days=60)).isoformat(), owner_id),
        )
        db.commit()
        assert lushi.subscription_state(owner_id, today, db) == "blocked"
        lushi.record_payment(
            owner_id=owner_id, amount="15", currency="USD", mode="cash",
            paid_at="2026-06-10", status="confirmed", recorded_by="admin",
            recorded_by_id=1, db=db,
        )
        assert lushi.subscription_state(owner_id, today, db) == "blocked"
        db.execute("UPDATE subscriptions SET manual_block = 0 WHERE owner_id = ?", (owner_id,))
        db.commit()
        assert lushi.subscription_state(owner_id, today, db) == "active"


def test_blocage_proprietaire_et_client(client):
    owner, customer, order = _commande_prete(client, "client-bloque@test.com")
    other_owner = lushi.app.test_client()
    register(other_owner, "owner", "owner-autre-ok@test.com", name="Autre OK")
    create_restaurant(other_owner, name="Autre Resto Actif")
    today = lushi.local_today()
    owner_id = set_subscription(
        "owner-liens@test.com", period_end=today - lushi.timedelta(days=10),
        grace_days=0,
    )

    # Le proprietaire bloque peut se connecter et n'accede qu'a subscribe,
    # logout, settings, share.
    assert owner.get("/owner").status_code == 302
    r = owner.get("/restaurants/new")
    assert r.status_code == 302 and "/subscribe" in r.headers["Location"]
    r = owner.get("/subscribe")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "Votre abonnement est suspendu" in body
    assert "veuillez payer pour continuer" in body
    assert "15 USD" in body
    assert "J'ai payé" in body
    assert "Échéance dépassée" in body
    assert owner.get("/settings").status_code == 200
    assert owner.get("/share").status_code == 200

    # Restaurant masque des listes/recherches ; commandes refusees.
    anon = lushi.app.test_client()
    listing = anon.get("/restaurants").get_data(as_text=True)
    assert "Lushi Foods Tunis" not in listing
    assert "Autre Resto Actif" in listing
    assert anon.get("/restaurants/1").status_code == 302
    with lushi.app.app_context():
        before = lushi.get_db().execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    assert post(customer, "/restaurants/1/cart/add", {"item_id": 1, "qty": 1}).status_code == 302
    assert post(customer, "/restaurants/1/checkout", {"delivery_address": "Rue"}).status_code == 302
    assert post(customer, "/restaurants/1/order", {"item_id": 1, "qty": 1}).status_code == 302
    with lushi.app.app_context():
        db = lushi.get_db()
        assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == before
    # Les commandes passees restent visibles par le client concerne.
    orders_page = customer.get("/orders").get_data(as_text=True)
    assert "F-000001" in orders_page
    assert customer.get("/orders/1/invoice").status_code == 200

    # Declaration "J'ai paye" : pending sans effet sur les dates.
    r = post(owner, "/subscribe", {
        "action": "declare_payment", "amount": "15", "currency": "USD",
        "mode": "mobile_money", "reference": "MOMO-123",
        "paid_at": today.isoformat(),
    })
    assert r.status_code == 302 and r.headers["Location"].endswith("/subscribe")
    with lushi.app.app_context():
        db = lushi.get_db()
        pay = db.execute(
            "SELECT * FROM subscription_payments WHERE owner_id = ? ORDER BY id DESC",
            (owner_id,),
        ).fetchone()
        assert pay["status"] == "pending" and pay["recorded_by"] == "owner"
        assert pay["reference"] == "MOMO-123"
        assert lushi.subscription_state(owner_id, db=db) == "blocked"
        assert owner.get("/owner").status_code == 302

    # Confirmation par l'admin : prolonge depuis la date de paiement, debloque.
    admin = lushi.app.test_client()
    create_admin()
    login_admin(admin)
    assert post(admin, f"/admin/payments/{pay['id']}/confirm").status_code == 302
    with lushi.app.app_context():
        sub = lushi.get_subscription(owner_id)
        assert sub["current_period_end"] == lushi.add_months(today, 1).isoformat()
        assert lushi.subscription_state(owner_id) == "active"
    assert owner.get("/owner").status_code == 200
    assert "Lushi Foods Tunis" in anon.get("/restaurants").get_data(as_text=True)

    # Blocage manuel : un paiement confirme ne le leve pas, seul l'admin leve.
    assert post(admin, f"/admin/subscriptions/{owner_id}/block", {"blocked": "1"}).status_code == 302
    assert owner.get("/owner").status_code == 302
    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.record_payment(
            owner_id=owner_id, amount="15", currency="USD", mode="cash",
            paid_at=today.isoformat(), status="confirmed", recorded_by="admin",
            recorded_by_id=1, db=db,
        )
        db.commit()
        assert lushi.subscription_state(owner_id) == "blocked"
    assert owner.get("/owner").status_code == 302
    assert post(admin, f"/admin/subscriptions/{owner_id}/block", {"blocked": "0"}).status_code == 302
    assert owner.get("/owner").status_code == 200

    # Deconnexion autorisee pour un proprietaire bloque.
    set_subscription("owner-liens@test.com", period_end=today - lushi.timedelta(days=10), grace_days=0)
    assert owner.get("/owner").status_code == 302
    assert post(owner, "/logout").status_code == 302
    assert owner.get("/owner").status_code == 302


def test_bandeau_renouvellement_proprietaire(client):
    owner = client
    register(owner, "owner", "owner-bandeau@test.com", name="Bandeau")
    create_restaurant(owner, name="Resto Bandeau")
    today = lushi.local_today()
    set_subscription("owner-bandeau@test.com", period_end=today + lushi.timedelta(days=3))
    body = owner.get("/owner").get_data(as_text=True)
    assert "Abonnement à renouveler dans 3 jour(s)" in body
    set_subscription("owner-bandeau@test.com", period_end=today - lushi.timedelta(days=1), grace_days=5)
    # En retard mais encore dans la grace : acces autorise, bandeau avec date.
    body = owner.get("/owner").get_data(as_text=True)
    assert "En retard, blocage le" in body


def test_visites_anonymes(client):
    owner = client
    register(owner, "owner", "owner-stats@test.com", name="Stats")
    create_restaurant(owner, name="Resto Stats")
    UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"}
    anon = lushi.app.test_client()

    r = anon.get("/", headers=UA)
    assert r.status_code == 200
    vid = anon.get_cookie("lushi_vid").value
    assert re.fullmatch(r"[0-9a-f]{32}", vid)
    r2 = anon.get("/restaurants", headers=UA)
    r3 = anon.get("/restaurants/1", headers=UA)
    assert r2.status_code == 200 and r3.status_code == 200
    with lushi.app.app_context():
        db = lushi.get_db()
        today = lushi.local_today().isoformat()
        row = db.execute("SELECT * FROM site_stats_daily WHERE day = ?", (today,)).fetchone()
        assert row["unique_visitors"] == 1 and row["page_views"] == 3
        # Le cookie n'est jamais stocke en clair : seul un hachage HMAC par jour.
        hashes = [r["visitor_hash"] for r in db.execute("SELECT * FROM site_stats_visitors").fetchall()]
        assert len(hashes) == 1
        assert hashes[0] != vid and len(hashes[0]) == 64
        cols = {r["name"] for r in db.execute("PRAGMA table_info(site_stats_visitors)").fetchall()}
        assert cols == {"day", "visitor_hash"}
        cols = {r["name"] for r in db.execute("PRAGMA table_info(site_stats_daily)").fetchall()}
        assert cols == {"day", "unique_visitors", "page_views"}

    # Un autre visiteur : unique +1.
    other = lushi.app.test_client()
    other.get("/", headers=UA)
    # DNT / Sec-GPC et robots exclus.
    other.get("/", headers={**UA, "DNT": "1"})
    other.get("/", headers={**UA, "Sec-GPC": "1"})
    bot = lushi.app.test_client()
    bot.get("/", headers={"User-Agent": "Googlebot/2.1"})
    bot.get("/", headers={"User-Agent": ""})
    # POST, pages privees, jetons et admin exclus.
    post(other, "/login", {"email": "inconnu@test.com", "password": "x"}, token=False)
    other.get("/login", headers=UA)  # GET hors endpoints suivis
    owner.get("/owner", headers=UA)
    admin = lushi.app.test_client()
    create_admin()
    login_admin(admin)
    admin.get("/", headers=UA)
    with lushi.app.app_context():
        db = lushi.get_db()
        row = db.execute("SELECT * FROM site_stats_daily WHERE day = ?", (today,)).fetchone()
        assert row["unique_visitors"] == 2 and row["page_views"] == 4
        # Purge des hachages au-dela de 2 jours, agregats conserves.
        old_day = (lushi.local_today() - lushi.timedelta(days=3)).isoformat()
        db.execute(
            "INSERT INTO site_stats_visitors (day, visitor_hash) VALUES (?, ?)",
            (old_day, "a" * 64),
        )
        db.execute(
            "INSERT INTO site_stats_daily (day, unique_visitors, page_views) VALUES (?, 9, 9)",
            (old_day,),
        )
        db.commit()
        lushi.prune_visitor_hashes(db)
        db.commit()
        assert db.execute(
            "SELECT COUNT(*) FROM site_stats_visitors WHERE day = ?", (old_day,)
        ).fetchone()[0] == 0
        assert db.execute(
            "SELECT COUNT(*) FROM site_stats_daily WHERE day = ?", (old_day,)
        ).fetchone()[0] == 1
    # Aucun script tiers d'analytics dans les pages publiques.
    home = anon.get("/", headers=UA).get_data(as_text=True)
    assert "google-analytics" not in home.lower()
    assert "googletagmanager" not in home.lower()
    assert "facebook.net" not in home.lower()


def test_migration_proprietaires_et_admins(client, monkeypatch):
    owner = client
    register(owner, "owner", "owner-migre@test.com", name="Ancien")
    create_restaurant(owner, name="Resto Migre", activate=False)
    owner_id = owner_id_of("owner-migre@test.com")
    with lushi.app.app_context():
        db = lushi.get_db()
        # Simule un proprietaire existant sans abonnement (avant migration).
        db.execute("DELETE FROM subscriptions WHERE owner_id = ?", (owner_id,))
        db.commit()
    monkeypatch.setattr(lushi, "EXISTING_OWNER_START_DATE", None)
    monkeypatch.setattr(lushi, "EXISTING_OWNER_START_DAYS", 30)
    expected = (lushi.local_today() + lushi.timedelta(days=30)).isoformat()
    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.init_db()
        sub = lushi.get_subscription(owner_id, db)
        assert sub is not None and sub["plan_code"] == "standard"
        assert sub["current_period_end"] == expected
        assert sub["manual_block"] == 0
        resto = db.execute(
            "SELECT * FROM restaurants WHERE owner_id = ?", (owner_id,)
        ).fetchone()
        assert resto["subscription_status"] == "active"
        logs = db.execute(
            "SELECT COUNT(*) FROM admin_audit_log WHERE action = 'migration_owner_subscription' AND owner_id = ?",
            (owner_id,),
        ).fetchone()[0]
        assert logs == 1
        # Idempotence : aucune duplication au second passage.
        lushi.init_db()
        assert db.execute(
            "SELECT COUNT(*) FROM subscriptions WHERE owner_id = ?", (owner_id,)
        ).fetchone()[0] == 1
        assert db.execute(
            "SELECT COUNT(*) FROM admin_audit_log WHERE action = 'migration_owner_subscription' AND owner_id = ?",
            (owner_id,),
        ).fetchone()[0] == 1

    # Date de depart explicite configurable.
    with lushi.app.app_context():
        db = lushi.get_db()
        db.execute("DELETE FROM subscriptions WHERE owner_id = ?", (owner_id,))
        db.commit()
    monkeypatch.setattr(lushi, "EXISTING_OWNER_START_DATE", "2031-05-01")
    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.init_db()
        assert lushi.get_subscription(owner_id, db)["current_period_end"] == "2031-05-01"


def test_migration_tables_legacy(client):
    # Ancienne table admins -> users role admin ; ancienne table
    # subscription_payments (restaurant_id) -> *_legacy + nouveau schema.
    with lushi.app.app_context():
        db = lushi.get_db()
        db.execute("DROP TABLE subscription_payments")
        db.execute(
            "CREATE TABLE subscription_payments (id INTEGER PRIMARY KEY, restaurant_id INTEGER, amount_usd REAL, months INTEGER, admin_id INTEGER, paid_at TEXT, period_end TEXT, note TEXT)"
        )
        db.execute(
            "CREATE TABLE admins (id INTEGER PRIMARY KEY, email TEXT, password_hash TEXT, name TEXT, created_at TEXT)"
        )
        pw = lushi.generate_password_hash("legacy1234")
        db.execute(
            "INSERT INTO admins (email, password_hash, name, created_at) VALUES (?, ?, ?, ?)",
            ("legacy-admin@test.com", pw, "Ancien Admin", lushi.now_iso()),
        )
        db.commit()
        lushi.init_db()
        assert lushi._table_exists(db, "subscription_payments_legacy")
        cols = {r["name"] for r in db.execute("PRAGMA table_info(subscription_payments)").fetchall()}
        assert "owner_id" in cols and "restaurant_id" not in cols
        row = db.execute(
            "SELECT * FROM users WHERE email = 'legacy-admin@test.com'"
        ).fetchone()
        assert row is not None and row["role"] == "admin"
    # L'ancien compte admin peut se connecter via /login.
    legacy = lushi.app.test_client()
    r = post(legacy, "/login", {"email": "legacy-admin@test.com", "password": "legacy1234"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/admin")
    assert legacy.get("/admin").status_code == 200


def test_cli_create_admin(client):
    with lushi.app.app_context():
        runner = lushi.app.test_cli_runner()
        result = runner.invoke(
            args=["create-admin"],
            input="cli-admin@test.com\ncli-secret\ncli-secret\n",
        )
        assert result.exit_code == 0, result.output
        db = lushi.get_db()
        row = db.execute(
            "SELECT * FROM users WHERE email = 'cli-admin@test.com'"
        ).fetchone()
        assert row is not None and row["role"] == "admin"
        assert row["password_hash"] != "cli-secret"
        assert lushi.check_password_hash(row["password_hash"], "cli-secret")
        # Un second compte avec le meme email est refuse.
        result = runner.invoke(
            args=["create-admin"],
            input="cli-admin@test.com\ncli-secret\ncli-secret\n",
        )
        assert result.exit_code != 0
    cli = lushi.app.test_client()
    r = post(cli, "/login", {"email": "cli-admin@test.com", "password": "cli-secret"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/admin")
    assert cli.get("/admin").status_code == 200



def test_restaurant_inactif_masque_et_commande_refusee(client):
    owner = client
    register(owner, "owner", "owner-inactif@test.com", name="O")
    create_restaurant(owner, activate=False)
    post(owner, "/restaurants/1/menu/new",
         {"name": "Pizza", "price": "5", "category": "Plats"})

    anon = lushi.app.test_client()
    assert "Lushi Foods Tunis" not in anon.get("/restaurants").get_data(as_text=True)
    assert anon.get("/restaurants/1").status_code == 302

    customer = lushi.app.test_client()
    register(customer, "client", "client-inactif@test.com")
    post(customer, "/restaurants/1/cart/add", {"item_id": 1, "qty": 1})
    r = post(customer, "/restaurants/1/checkout", {"delivery_address": "Rue"})
    assert r.status_code == 302
    with lushi.app.app_context():
        assert lushi.get_db().execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    # Le proprietaire garde l'acces a son espace et a sa facturation.
    assert owner.get("/owner").status_code == 200


def test_nouveau_restaurant_actif_apres_abonnement(client):
    register(client, "owner", "owner-defaut@test.com", name="O")
    post(client, "/restaurants/new", {
        "name": "Nouveau", "address": "A", "owner_phone": "+243812345678"})
    with lushi.app.app_context():
        row = lushi.get_db().execute("SELECT * FROM restaurants WHERE id = 1").fetchone()
    # Un restaurant ne peut etre cree que si l'abonnement est deja actif : il
    # demarre donc actif (plus de restaurant cree inactif en attente de paiement).
    assert row["subscription_status"] == "active"


def test_nouveau_restaurant_refuse_sans_abonnement(client):
    register(client, "owner", "owner-sans-abonnement@test.com", name="O", activate=False)
    r = post(client, "/restaurants/new", {
        "name": "Interdit", "address": "A", "owner_phone": "+243812345678"})
    assert r.status_code == 302 and "/subscribe" in r.headers["Location"]
    with lushi.app.app_context():
        assert lushi.get_db().execute("SELECT COUNT(*) FROM restaurants").fetchone()[0] == 0


# --- Jetons publics : revocation ------------------------------------------
def test_lien_livreur_revoque(client):
    owner, customer, order = _commande_prete(client, "client-revoke@test.com")
    post(owner, "/orders/1/delivery-link")
    with lushi.app.app_context():
        token = lushi.get_db().execute(
            "SELECT delivery_token FROM orders WHERE id = 1").fetchone()["delivery_token"]
    assert customer.get(f"/delivery/{token}").status_code == 200
    post(owner, "/orders/1/delivery-link/revoke")
    assert customer.get(f"/delivery/{token}").status_code == 404
    # Jeton de facture independant : toujours accessible.
    assert customer.get(f"/invoice/{order['invoice_token']}.pdf").status_code == 200


# --- Autorisations : client -------------------------------------------------
def test_client_ne_change_pas_statut(client):
    owner, customer, order = _commande_prete(client, "client-statut@test.com")
    r = post(customer, "/orders/1/status", {"status": "delivered"})
    assert r.status_code == 302
    with lushi.app.app_context():
        assert lushi.get_db().execute(
            "SELECT status FROM orders WHERE id = 1").fetchone()["status"] == "pending"


# --- Notifications : echec inattendu et lien livreur ------------------------
def test_echec_inattendu_whatsapp_garde_la_commande(client, monkeypatch):
    class BrokenProvider:
        @property
        def is_configured(self):
            raise RuntimeError("panne simulee")

    monkeypatch.setattr(lushi, "get_message_provider", lambda: BrokenProvider())
    customer = _commande_avec_owner(
        client, "owner-panne@test.com", "client-panne@test.com", opt_in=True,
    )
    r = post(customer, "/restaurants/1/checkout", {"delivery_address": "Rue"})
    assert r.status_code == 302 and "/orders/1/invoice" in r.headers["Location"]
    with lushi.app.app_context():
        db = lushi.get_db()
        assert db.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"] == 1
        row = db.execute(
            "SELECT * FROM notifications WHERE order_id = 1").fetchone()
        delivery = db.execute(
            """SELECT status, skip_reason FROM notification_deliveries
               WHERE order_id = 1 AND channel = 'whatsapp' AND kind = 'new_order'"""
        ).fetchone()
    # La commande est enregistrée malgré la panne ; aucun envoi n'est tenté.
    assert row["status"] in ("pending", "failed", "skipped")
    assert delivery is not None
    assert delivery["status"] in ("skipped", "failed")


def test_lien_livreur_modele_et_consentement(client, monkeypatch):
    provider = FakeWhatsAppProvider(result="wamid.livreur")
    monkeypatch.setattr(lushi, "get_message_provider", lambda: provider)
    owner, customer, order = _commande_prete(client, "client-livreur-wa@test.com")
    post(owner, "/orders/1/delivery-link")

    # Sans la case de consentement du livreur : refus, aucun envoi.
    r = post(owner, "/orders/1/delivery-link/send",
             {"courier_phone": "+243812345678"})
    assert r.status_code == 302
    assert provider.calls == []
    page = owner.get("/orders/1/delivery").get_data(as_text=True)
    assert "Le livreur accepte de recevoir ce message" in page
    assert "wa.me/?text=" in page  # bouton manuel toujours present

    # Avec la case : envoi du modele lien_livreur (commande + lien de suivi).
    post(owner, "/orders/1/delivery-link/send",
         {"courier_phone": "+243812345678", "courier_consent": "1"})
    assert len(provider.calls) == 1
    to, template, lang, params = provider.calls[0]
    assert to == "+243812345678"
    assert template == "lien_livreur" and lang == "fr"
    assert params[0] == "F-000001"
    assert "/delivery/" in params[1]
    with lushi.app.app_context():
        saved = lushi.get_db().execute(
            "SELECT courier_phone FROM orders WHERE id = 1").fetchone()
    assert saved["courier_phone"] == "+243812345678"


def test_rappel_abonnement_modele_et_consentement(client, monkeypatch):
    provider = FakeWhatsAppProvider(result="wamid.rappel")
    monkeypatch.setattr(lushi, "get_message_provider", lambda: provider)
    post(client, "/register", {
        "role": "owner", "name": "O", "email": "owner-rappel@test.com",
        "password": "secret123", "phone": "+243812345678",
        "whatsapp_opt_in": "1",
    })
    activate_subscription("owner-rappel@test.com")
    create_restaurant(client)
    set_subscription(
        "owner-rappel@test.com",
        period_end=lushi.local_today() - lushi.timedelta(days=10),
        grace_days=0,
        manual_block=0,
    )
    with lushi.app.app_context():
        db = lushi.get_db()
        settings = lushi.get_admin_settings()
        assert settings["subscription_reminders_enabled"] == 0
    runner = lushi.app.test_cli_runner()
    result = runner.invoke(lushi.send_subscription_reminders_cli)
    assert result.exit_code == 0
    assert "désactivés" in result.output
    assert provider.calls == []

    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.update_admin_settings(db, {"subscription_reminders_enabled": 1})
        db.commit()
    result = runner.invoke(lushi.send_subscription_reminders_cli)
    assert result.exit_code == 0, result.output
    assert len(provider.calls) == 1
    to, template, lang, params = provider.calls[0]
    assert to == "+243812345678"
    assert template == "rappel_abonnement" and lang == "fr"
    assert params[0] == "Lushi Foods Tunis"
    assert params[1]  # echeance formulee
    assert params[2] == "Standard"

    # Sans consentement : rappel ignore (aucun nouvel envoi).
    provider.calls.clear()
    with lushi.app.app_context():
        db = lushi.get_db()
        db.execute(
            "UPDATE users SET whatsapp_opt_in = 0 WHERE email = ?",
            ("owner-rappel@test.com",),
        )
        db.commit()
    result = runner.invoke(lushi.send_subscription_reminders_cli)
    assert result.exit_code == 0, result.output
    assert provider.calls == []
    assert "ignoré" in result.output or "ignore" in result.output

# --- Logo du restaurant -----------------------------------------------------
def _default_assiette_bytes():
    path = os.path.join(lushi.app.static_folder, lushi.FOOD_ICONS["assiette"])
    with open(path, "rb") as handle:
        return handle.read()


def test_logo_restaurant_upload_creation_et_affichage(client):
    owner = client
    register(owner, "owner", "owner-logo@test.com", name="Logo")
    form_page = owner.get("/restaurants/new").get_data(as_text=True)
    assert 'enctype="multipart/form-data"' in form_page and 'name="logo"' in form_page

    r = post(owner, "/restaurants/new", {
        "name": "Chez Logo", "address": "1 Rue Logo, Tunis",
        "owner_name": "Ali", "owner_phone": "+21620000000",
        "logo": (io.BytesIO(PNG), "logo.png"),
    }, content_type="multipart/form-data")
    assert r.status_code == 302
    with lushi.app.app_context():
        resto = lushi.get_db().execute("SELECT * FROM restaurants").fetchone()
        resto_id = resto["id"]
        logo_name = resto["logo_filename"]
    assert logo_name and logo_name.endswith(".png")
    logo_path = os.path.join(lushi.UPLOAD_FOLDER, logo_name)
    assert os.path.exists(logo_path)

    with client.get(f"/restaurants/{resto_id}/logo") as resp:
        assert resp.status_code == 200 and resp.data == PNG

    for url in ("/", "/restaurants", f"/restaurants/{resto_id}"):
        body = client.get(url).get_data(as_text=True)
        assert f"/restaurants/{resto_id}/logo" in body

    # Suppression du restaurant : le logo est efface du stockage.
    r = post(owner, "/owner/delete", {"confirm_name": "Chez Logo"})
    assert r.status_code == 302
    assert not os.path.exists(logo_path)
    with client.get(f"/restaurants/{resto_id}/logo") as resp:
        assert resp.data == _default_assiette_bytes()


def test_logo_restaurant_fallback_assiette(client):
    owner = client
    register(owner, "owner", "owner-logo-def@test.com", name="Logo")
    create_restaurant(owner)

    with client.get("/restaurants/1/logo") as resp:
        assert resp.status_code == 200
        assert resp.data == _default_assiette_bytes()

    body = client.get("/restaurants").get_data(as_text=True)
    assert lushi.FOOD_ICONS["assiette"] in body
    assert "/restaurants/1/logo" not in body


def test_logo_restaurant_modification_remplacement_suppression(client):
    owner = client
    register(owner, "owner", "owner-logo-edit@test.com", name="Logo")
    create_restaurant(owner)
    base = {
        "name": "Lushi Foods Tunis",
        "address": "12 Avenue Habib Bourguiba, Tunis",
        "owner_name": "Ali",
        "owner_phone": "+21620000000",
    }

    # Depot d'un logo depuis le formulaire de modification.
    r = post(owner, "/restaurants/1/edit", {
        **base, "logo": (io.BytesIO(PNG), "logo.png"),
    }, content_type="multipart/form-data")
    assert r.status_code == 302
    with lushi.app.app_context():
        first = lushi.get_db().execute(
            "SELECT logo_filename FROM restaurants WHERE id = 1"
        ).fetchone()["logo_filename"]
    first_path = os.path.join(lushi.UPLOAD_FOLDER, first)
    assert os.path.exists(first_path)
    with client.get("/restaurants/1/logo") as resp:
        assert resp.data == PNG

    # Format invalide : refuse, logo actuel conserve.
    r = post(owner, "/restaurants/1/edit", {
        **base, "logo": (io.BytesIO(b"pas une image"), "logo.txt"),
    }, content_type="multipart/form-data")
    assert r.status_code == 400
    with lushi.app.app_context():
        still = lushi.get_db().execute(
            "SELECT logo_filename FROM restaurants WHERE id = 1"
        ).fetchone()["logo_filename"]
    assert still == first and os.path.exists(first_path)

    # Remplacement : nouveau fichier, ancien efface.
    r = post(owner, "/restaurants/1/edit", {
        **base, "logo": (io.BytesIO(PNG), "nouveau-logo.jpg"),
    }, content_type="multipart/form-data")
    assert r.status_code == 302
    with lushi.app.app_context():
        second = lushi.get_db().execute(
            "SELECT logo_filename FROM restaurants WHERE id = 1"
        ).fetchone()["logo_filename"]
    assert second != first and second.endswith(".jpg")
    assert not os.path.exists(first_path)
    assert os.path.exists(os.path.join(lushi.UPLOAD_FOLDER, second))

    # Retrait du logo : retour a l'image assiette par defaut.
    r = post(owner, "/restaurants/1/edit", {**base, "remove_logo": "1"})
    assert r.status_code == 302
    with lushi.app.app_context():
        removed = lushi.get_db().execute(
            "SELECT logo_filename FROM restaurants WHERE id = 1"
        ).fetchone()["logo_filename"]
    assert removed is None
    assert not os.path.exists(os.path.join(lushi.UPLOAD_FOLDER, second))
    with client.get("/restaurants/1/logo") as resp:
        assert resp.data == _default_assiette_bytes()


def test_logo_restaurant_creation_format_invalide(client):
    owner = client
    register(owner, "owner", "owner-logo-bad@test.com", name="Logo")
    r = post(owner, "/restaurants/new", {
        "name": "Chez Bad", "address": "1 Rue Bad, Tunis",
        "owner_name": "Ali", "owner_phone": "+21620000000",
        "logo": (io.BytesIO(b"pas une image"), "logo.txt"),
    }, content_type="multipart/form-data")
    assert r.status_code == 400
    with lushi.app.app_context():
        assert lushi.get_db().execute(
            "SELECT COUNT(*) AS n FROM restaurants"
        ).fetchone()["n"] == 0


def test_migration_logo_restaurant_sqlite(client):
    """Une base existante sans colonne logo_filename est migree par init_db()."""
    with lushi.app.app_context():
        db = lushi.get_db()
        db.execute("DROP TABLE restaurants")
        db.execute(
            """CREATE TABLE restaurants (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                   name TEXT NOT NULL,
                   address TEXT NOT NULL,
                   owner_name TEXT,
                   owner_phone TEXT NOT NULL,
                   latitude REAL,
                   longitude REAL,
                   subscription_price INTEGER NOT NULL DEFAULT 15,
                   subscription_status TEXT NOT NULL DEFAULT 'active',
                   subscription_until TEXT,
                   subscription_current_period_end TEXT,
                   created_at TEXT NOT NULL
               )"""
        )
        db.commit()
        assert "logo_filename" not in lushi._table_columns(db, "restaurants")
        lushi.init_db()
        assert "logo_filename" in lushi._table_columns(db, "restaurants")


def test_file_notifications_planifie_et_worker_envoie(client, monkeypatch):
    provider = FakeWhatsAppProvider(result="wamid.file1")
    monkeypatch.setattr(lushi, "get_message_provider", lambda: provider)
    customer = _commande_avec_owner(
        client, "owner-file@test.com", "client-file@test.com", opt_in=True,
    )
    post(customer, "/restaurants/1/checkout", {"delivery_address": "Rue"})
    with lushi.app.app_context():
        db = lushi.get_db()
        rows = db.execute(
            '''SELECT kind, channel, status, skip_reason, dedupe_key
               FROM notification_deliveries WHERE order_id = 1 ORDER BY channel, kind'''
        ).fetchall()
    by_channel = {(r["channel"], r["kind"]): dict(r) for r in rows}
    assert by_channel[("push", "new_order")]["status"] == "skipped"
    assert by_channel[("push", "new_order")]["skip_reason"] == "no_push_device"
    assert by_channel[("whatsapp", "new_order")]["status"] == "sent"
    assert len(provider.calls) == 1
    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.process_due_deliveries(db)
    assert len(provider.calls) == 1


def test_escalade_whatsapp_annulee_si_commande_vue(client, monkeypatch):
    provider = FakeWhatsAppProvider(result="wamid.esc")
    monkeypatch.setattr(lushi, "get_message_provider", lambda: provider)
    owner, customer, _order = _commande_prete(client, "client-esc@test.com")
    with lushi.app.app_context():
        db = lushi.get_db()
        owner_id = db.execute("SELECT owner_id FROM restaurants WHERE id = 1").fetchone()["owner_id"]
        db.execute("UPDATE users SET whatsapp_opt_in = 1, whatsapp_opt_in_at = ?, phone = ? WHERE id = ?",
                   (lushi.now_iso(), "+243812345678", owner_id))
        db.execute(
            """INSERT INTO push_subscriptions
                   (user_id, endpoint, p256dh, auth, label, created_at, active)
               VALUES (?, ?, ?, ?, ?, ?, 1)""",
            (owner_id, "https://push.example.test/sub/1", "p256", "auth", "tel", lushi.now_iso()),
        )
        order = db.execute("SELECT * FROM orders LIMIT 1").fetchone()
        # Pas de commande encore; on en crée une.
        db.commit()
    post(customer, "/restaurants/1/checkout", {"delivery_address": "Rue"})
    with lushi.app.app_context():
        db = lushi.get_db()
        # Force l'état "escalade en attente" (push actif + whatsapp différé)
        # pour valider l'annulation sur accusé.
        db.execute(
            """UPDATE notification_deliveries
               SET status='scheduled', skip_reason=NULL, scheduled_at=?, sent_at=NULL,
                   provider_message_id=NULL, error_code=NULL, error_message=NULL,
                   acknowledged_at=NULL, updated_at=?
               WHERE order_id = 1 AND channel = 'whatsapp' AND kind = 'new_order'""",
            (lushi.now_iso_after(30), lushi.now_iso()),
        )
        db.execute(
            """UPDATE notification_deliveries
               SET status='scheduled', skip_reason=NULL, updated_at=?
               WHERE order_id = 1 AND channel = 'push' AND kind = 'new_order'""",
            (lushi.now_iso(),),
        )
        db.commit()
    # Le propriétaire consulte la facture => accusé, escalade annulée.
    owner.get("/orders/1/invoice")
    with lushi.app.app_context():
        db = lushi.get_db()
        wa2 = db.execute(
            """SELECT status, skip_reason, acknowledged_at FROM notification_deliveries
               WHERE order_id = 1 AND channel = 'whatsapp' AND kind = 'new_order' """
        ).fetchone()
    assert wa2["status"] == "cancelled"
    assert wa2["skip_reason"] == "acknowledged"
    assert wa2["acknowledged_at"]
    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.process_due_deliveries(db, now="9999-01-01 00:00:00 UTC")
    # Aucun envoi WhatsApp (l'escalade a été annulée).
    assert len(provider.calls) == 0


def test_notifications_worker_once_commande(client, monkeypatch):
    provider = FakeWhatsAppProvider(result="wamid.worker")
    monkeypatch.setattr(lushi, "get_message_provider", lambda: provider)
    customer = _commande_avec_owner(
        client, "owner-worker@test.com", "client-worker@test.com", opt_in=True,
    )
    monkeypatch.setattr(lushi, "kick_notifications_dispatch", lambda db=None: None)
    post(customer, "/restaurants/1/checkout", {"delivery_address": "Rue"})
    assert provider.calls == []
    runner = lushi.app.test_cli_runner()
    result = runner.invoke(args=["notifications-worker", "--once"])
    assert result.exit_code == 0
    assert "Notifications trait" in result.output
    assert len(provider.calls) == 1


def _push_sub_payload(endpoint="https://push.example.test/sub/1"):
    return {
        "subscription": {
            "endpoint": endpoint,
            "keys": {"p256dh": "p256dh-test-key", "auth": "auth-test-key"},
        }
    }


def _csrf(client):
    with client.session_transaction() as sess:
        tok = sess.get("_csrf_token") or "jeton-de-test"
        sess["_csrf_token"] = tok
    return tok


def test_push_routes_owner_only_and_csrf(client):
    register(client, "owner", "owner-push-csrf@test.com")
    payload = _push_sub_payload()
    # CSRF manquant
    r = client.post("/owner/push/subscribe", json=payload)
    assert r.status_code in (302, 400)
    # Client refusé
    cust = lushi.app.test_client()
    register(cust, "client", "client-push2@test.com")
    r = cust.post("/owner/push/subscribe", json=payload,
                  headers={"X-CSRFToken": _csrf(cust)})
    assert r.status_code == 302  # redirigé (rôle non owner)


def test_push_subscribe_list_unsubscribe_and_max_5(client):
    register(client, "owner", "owner-push-max@test.com")
    token = _csrf(client)
    for i in range(6):
        r = client.post("/owner/push/subscribe", json=_push_sub_payload(f"https://push.example.test/max/{i}"),
                        headers={"X-CSRFToken": token})
        assert r.status_code == 200
    listed = client.get("/owner/push/subscriptions")
    data = listed.get_json()
    assert len(data["items"]) == 5
    endpoints = {it["endpoint"] for it in data["items"]}
    assert "https://push.example.test/max/0" not in endpoints
    # Retrait
    first = data["items"][0]
    r = client.post("/owner/push/unsubscribe", json={"id": first["id"]},
                    headers={"X-CSRFToken": token})
    assert r.status_code == 200
    listed2 = client.get("/owner/push/subscriptions").get_json()
    assert len(listed2["items"]) == 4


def test_push_test_rate_limit_and_no_personal_data(client, monkeypatch):
    register(client, "owner", "owner-push-test@test.com")
    token = _csrf(client)
    client.post("/owner/push/subscribe", json=_push_sub_payload("https://push.example.test/test/1"),
                headers={"X-CSRFToken": token})
    sent = []

    def fake_send(sub, payload):
        sent.append(payload)
        return True, False, None, None

    monkeypatch.setattr(lushi, "send_web_push", fake_send)
    monkeypatch.setattr(lushi, "push_configured", lambda: True)
    # 3 tests autorisés puis rate limit
    for _ in range(3):
        r = client.post("/owner/push/test", json={}, headers={"X-CSRFToken": token})
        assert r.status_code == 200
    r = client.post("/owner/push/test", json={}, headers={"X-CSRFToken": token})
    assert r.status_code == 429
    assert sent
    body = str(sent[0]).lower()
    assert "nom client" not in body
    assert "adresse" not in body
    assert "telephone" not in body


def test_push_delivery_disables_on_410(client, monkeypatch):
    register(client, "owner", "owner-410@test.com")
    create_restaurant(client, name="R410")
    with lushi.app.app_context():
        db = lushi.get_db()
        owner_id = db.execute("SELECT id FROM users WHERE email='owner-410@test.com'").fetchone()["id"]
        resto_id = db.execute("SELECT id FROM restaurants WHERE owner_id=?", (owner_id,)).fetchone()["id"]
        db.execute("UPDATE users SET whatsapp_opt_in = 0 WHERE id=?", (owner_id,))
        db.execute(
            """INSERT INTO push_subscriptions
                   (user_id, endpoint, p256dh, auth, label, created_at, active, failure_count)
               VALUES (?, ?, ?, ?, ?, ?, 1, 0)""",
            (owner_id, "https://push.example.test/gone", "p", "a", "Tel", lushi.now_iso()),
        )
        db.execute("""INSERT INTO menu_items (restaurant_id,name,description,category,price_cents,price_currency,price_amount,image_filename,created_at)
                      VALUES (?,?,?,?,?,?,?,?,?)""",
                   (resto_id, "Plat", "d", "Plats", 1000, "USD", 10.0, None, lushi.now_iso()))
        db.execute("""INSERT INTO orders (restaurant_id,customer_user_id,customer_name,customer_phone,delivery_address,currency,total_cents,total_amount,created_at)
                      VALUES (?,?,?,?,?,?,?,?,?)""",
                   (resto_id, None, "Client", "+243000", "Rue", "USD", 1000, 10.0, lushi.now_iso()))
        order = db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 1").fetchone()
        resto = db.execute("SELECT * FROM restaurants WHERE id=?", (resto_id,)).fetchone()
        lushi.schedule_order_notifications(db, order, resto)
        db.commit()

    monkeypatch.setattr(lushi, "push_configured", lambda: True)
    monkeypatch.setattr(lushi, "send_web_push", lambda sub, payload: (False, True, "gone", "Abonnement push expiré."))
    monkeypatch.setattr(lushi, "get_message_provider", lambda: FakeWhatsAppProvider())

    with lushi.app.app_context():
        db = lushi.get_db()
        lushi.process_due_deliveries(db)
        delivery = db.execute(
            "SELECT status FROM notification_deliveries WHERE channel='push' AND kind='new_order' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        sub = db.execute("SELECT active, failure_count FROM push_subscriptions WHERE endpoint='https://push.example.test/gone'").fetchone()
    assert sub["active"] == 0
    assert delivery["status"] == "failed"


def test_sw_and_manifest_served(client):
    sw = client.get("/sw.js")
    assert sw.status_code == 200
    assert b"showNotification" in sw.data
    assert "no-cache" in (sw.headers.get("Cache-Control") or "").lower()
    man = client.get("/manifest.webmanifest")
    assert man.status_code == 200
    assert b"Lushi Foods" in man.data

