"""Genere le guide PDF des fonctionnalites de Lushi Foods.

Usage :
    python scripts/generate_guide_pdf.py [sortie.pdf]

Par defaut : docs/Guide_nouveautes_Lushi_Foods.pdf
"""
import os
import sys

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(BASE_DIR, "docs", "Guide_nouveautes_Lushi_Foods.pdf")

PRIMARY = colors.HexColor("#f26a1b")
PRIMARY_DARK = colors.HexColor("#d9530c")
INK = colors.HexColor("#241a12")
MUTED = colors.HexColor("#7a6754")
CREAM = colors.HexColor("#fdf8f1")
BORDER = colors.HexColor("#eadccb")

# --- Contenu -----------------------------------------------------------------
SECTIONS = [
    (
        "1. Suivi de livraison et facture",
        [
            "b|Depuis son espace proprietaire (/owner), le proprietaire clique sur « Suivi livreur » pour une commande : un lien de suivi est cree pour cette commande.",
            "b|Le lien peut etre envoye au livreur par WhatsApp : bouton wa.me (aucun compte requis) ou envoi automatique via WhatsApp Cloud API (Meta) avec l'accord du livreur.",
            "b|Page publique du livreur (/delivery/<jeton>) : adresse de livraison sur la carte, bouton « Activer ma localisation » (invite du navigateur, position en direct), itineraire Google Maps et facture PDF.",
            "b|La localisation du navigateur exige HTTPS (ou localhost) : renseignez PUBLIC_BASE_URL pour des liens utilisables depuis un telephone.",
            "b|Le jeton de FACTURE (/invoice/<jeton>.pdf) est separe du jeton de SUIVI livreur : revoquer l'un ne casse pas l'autre.",
            "b|Le proprietaire peut revoquer le lien de suivi a tout moment depuis la page de partage.",
            "b|Le suivi repond 404 des que la commande est « Livree » ou « Annulee » ; le lien de facture expire apres 30 jours (INVOICE_LINK_TTL_DAYS) et peut etre regenere depuis la page « Suivi livreur ».",
        ],
    ),
    (
        "2. Commandes et factures",
        [
            "b|La commande se fait depuis le panier (/restaurants/<id>/cart) : quantites modifiables, retirees ou plafonnees a 99.",
            "b|L'adresse de livraison est obligatoire (panier et ancien flux /order).",
            "b|Seuls les comptes CLIENT peuvent commander ; les comptes proprietaire sont refuses.",
            "b|La validation genere une facture consultable (/orders/<id>/invoice), telechargeable en PDF et en HTML.",
            "b|Le PDF gere plusieurs pages si la commande est longue (en-tete de colonnes repete, noms et adresses enroules).",
            "b|La facture reste consultable dans l'espace proprietaire ; les notifications de commande passent par Web Push et WhatsApp Cloud API (Meta).",
        ],
    ),
    (
        "3. Prix et devises (CDF / USD)",
        [
            "b|Taux fixe : 1 USD = 2 200 CDF. Le choix de devise dans Parametres ne change que l'affichage.",
            "b|Chaque prix est enregistre avec sa devise de saisie : un prix saisi en CDF n'est jamais arrondi par un aller-retour USD (5 000 FC reste 5 000 FC).",
            "b|Chaque commande memorise sa devise : les factures HTML/PDF, le SMS au proprietaire et la page livreur affichent les montants dans cette devise.",
            "b|Un montant de reference en cents USD reste stocke pour les statistiques et les anciennes donnees (migrees automatiquement).",
        ],
    ),
    (
        "4. Icônes de plats, thèmes et interface",
        [
            "b|Les plats sans photo affichent une icone alimentaire (PNG a fond transparent) : pizza, wrap, poulet frit, donut, salade, canette de soda, et l'assiette par defaut.",
            "b|De nouvelles images peuvent etre ajoutees avec scripts/add_food_icon.py (detourage + enregistrement dans app.py).",
            "b|Deux themes seulement : clair et sombre, avec le theme sombre par defaut.",
            "b|Style « application » : degrades de couleur, touches de categories defilantes, menus de filtre arrondis et en-tete assorti au reste de l'app.",
            "b|Un bouton Retour est present sur les pages, sauf l'accueil et la page restaurant.",
            "b|Interface en francais, montants formates selon la devise, navigation mobile avec barre basse.",
        ],
    ),
    (
        "5. Espace proprietaire et abonnement",
        [
            "b|Le proprietaire cree puis MODIFIE son restaurant (nom, adresse, telephone).",
            "b|Position sur la carte : demandee a l'inscription (optionnel, elle pre-remplit la creation du restaurant) puis enregistree avec le restaurant - lien Google Maps existant colle et lu automatiquement, bouton « Utiliser ma position actuelle » ou coordonnees saisies. La page carte affiche l'emplacement exact (sinon nom + adresse).",
            "b|Il ajoute, MODIFIE et SUPPRIME ses plats ; la suppression efface aussi l'image du disque.",
            "b|Un espace images permet de voir, telecharger ou exporter en ZIP les photos des plats.",
            "b|Les listes publiques n'affichent que les restaurants dont l'abonnement est actif.",
            "b|Abonnement : 15 USD / mois par restaurant, uniquement pour le proprietaire ; les clients sont gratuits.",
            "b|La deconnexion ne supprime plus rien. La suppression du restaurant est manuelle : bouton « Supprimer mon restaurant » (/owner/delete) avec saisie du nom exact pour confirmer.",
        ],
    ),
    (
        "6. Sécurité et configuration",
        [
            "b|Les identifiants se mettent dans le fichier .env local (jamais partage, exclu par .gitignore).",
            "b|SECRET_KEY : obligatoire en production ; l'application refuse de demarrer si elle est absente ou egale a la valeur par defaut (FLASK_DEBUG=1 uniquement en developpement).",
            "b|Protection CSRF sur tous les formulaires POST ; cookies de session SameSite=Lax, HttpOnly, Secure automatiquement hors debug, session de 7 jours renouvelee a la connexion.",
            "b|Anti force brute : 5 echecs par IP ou par email bloquent la connexion 10 minutes (table SQLite login_attempts), message generique et deblocage automatique.",
            "b|En-tetes de securite sur toutes les reponses : nosniff, Referrer-Policy (no-referrer sur les pages a jeton), X-Frame-Options SAMEORIGIN et CSP frame-ancestors.",
            "b|Le parametre de redirection next n'accepte que des chemins locaux (pas de // ni d'URL absolue).",
            "b|Les numeros de telephone sont normalises en E.164 (+243...) et valides a la saisie ; un numero invalide affiche un message clair.",
            "b|Le mode debug est pilote par FLASK_DEBUG (desactive par defaut) ; les pages 404/500 ne montrent aucune trace Python.",
        ],
    ),
]

ROUTES = [
    ("/", "Accueil, liste des restaurants"),
    ("/restaurants/<id>", "Menu du restaurant, filtres et panier"),
    ("/restaurants/<id>/cart", "Panier et validation de commande"),
    ("/orders/<id>/invoice", "Facture HTML (PDF et HTML telechargeables)"),
    ("/subscribe", "Abonnement proprietaire : 15 USD / mois"),
    ("/settings", "Devise (CDF/USD) et theme (clair/sombre)"),
    ("/owner", "Espace proprietaire : restaurants et commandes"),
    ("/owner/delete", "Suppression manuelle du restaurant (confirmation par nom)"),
    ("/delivery/<jeton>", "Page livreur : adresse, localisation, itineraire"),
    ("/invoice/<jeton>.pdf", "Facture PDF publique (jeton de facture)"),
]


# --- Rendu -------------------------------------------------------------------
def build_styles():
    base = getSampleStyleSheet()
    styles = {
        "kicker": ParagraphStyle(
            "kicker", parent=base["Normal"], fontName="Helvetica-Bold",
            fontSize=8.5, leading=11, textColor=PRIMARY, spaceAfter=2,
        ),
        "title": ParagraphStyle(
            "title", parent=base["Title"], fontName="Helvetica-Bold",
            fontSize=24, leading=28, textColor=INK, spaceAfter=2, alignment=0,
        ),
        "subtitle": ParagraphStyle(
            "subtitle", parent=base["Normal"], fontName="Helvetica",
            fontSize=10.5, leading=14, textColor=MUTED, spaceAfter=10,
        ),
        "h2": ParagraphStyle(
            "h2", parent=base["Heading2"], fontName="Helvetica-Bold",
            fontSize=13.5, leading=17, textColor=PRIMARY_DARK,
            spaceBefore=12, spaceAfter=5,
        ),
        "body": ParagraphStyle(
            "body", parent=base["Normal"], fontName="Helvetica",
            fontSize=9.5, leading=13.5, textColor=INK,
        ),
        "bullet": ParagraphStyle(
            "bullet", parent=base["Normal"], fontName="Helvetica",
            fontSize=9.5, leading=13.5, textColor=INK,
            leftIndent=11, bulletIndent=1, spaceAfter=3,
        ),
        "cell": ParagraphStyle(
            "cell", parent=base["Normal"], fontName="Helvetica",
            fontSize=8.6, leading=11, textColor=INK,
        ),
        "cellmono": ParagraphStyle(
            "cellmono", parent=base["Normal"], fontName="Courier-Bold",
            fontSize=8.4, leading=11, textColor=PRIMARY_DARK,
        ),
    }
    return styles


def footer(canvas, doc):
    canvas.saveState()
    canvas.setStrokeColor(BORDER)
    canvas.setLineWidth(0.6)
    canvas.line(18 * mm, 16 * mm, A4[0] - 18 * mm, 16 * mm)
    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(MUTED)
    canvas.drawString(18 * mm, 11 * mm, "Lushi Foods - Guide des fonctionnalites")
    canvas.drawRightString(A4[0] - 18 * mm, 11 * mm, f"Page {doc.page}")
    canvas.restoreState()


def build(output_path):
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    styles = build_styles()
    doc = SimpleDocTemplate(
        output_path, pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=16 * mm, bottomMargin=22 * mm,
        title="Lushi Foods - Guide des fonctionnalites",
        author="Lushi Foods",
    )

    story = []
    story.append(Paragraph("LUSHI FOODS", styles["kicker"]))
    story.append(Paragraph("Guide des fonctionnalites", styles["title"]))
    story.append(Paragraph(
        "Tout ce que l'application sait faire aujourd'hui : commandes, factures, "
        "suivi livreur, devises, icones, espace proprietaire, securite et tests.",
        styles["subtitle"],
    ))

    # Bandeau resume.
    banner = Table(
        [[Paragraph(
            "<b>Restaurant en ligne</b> : menu, panier, commandes et factures PDF "
            "&nbsp;&nbsp;|&nbsp;&nbsp; <b>Livreur</b> : suivi par lien WhatsApp, sans compte "
            "&nbsp;&nbsp;|&nbsp;&nbsp; <b>Proprietaire</b> : 15 USD / mois, clients gratuits",
            styles["cell"],
        )]],
        colWidths=[A4[0] - 36 * mm],
    )
    banner.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), CREAM),
        ("BOX", (0, 0), (-1, -1), 0.7, BORDER),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(banner)

    for title, bullets in SECTIONS:
        story.append(Paragraph(title, styles["h2"]))
        for entry in bullets:
            _kind, text = entry.split("|", 1)
            story.append(Paragraph(text, styles["bullet"], bulletText="\u2022"))

    story.append(Paragraph("7. Routes principales", styles["h2"]))
    rows = [
        [Paragraph("Adresse", styles["cellmono"]), Paragraph("Fonction", styles["cell"])]
    ]
    for route, desc in ROUTES:
        rows.append([Paragraph(route, styles["cellmono"]), Paragraph(desc, styles["cell"])])
    table = Table(rows, colWidths=[62 * mm, A4[0] - 36 * mm - 62 * mm], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), CREAM),
        ("TEXTCOLOR", (0, 0), (-1, 0), PRIMARY_DARK),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.4, BORDER),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, CREAM]),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(table)

    story.append(Paragraph("8. Installation, configuration et tests", styles["h2"]))
    for text in [
        "Installez les dependances : <font face='Courier'>.venv\\Scripts\\python -m pip install -r requirements.txt</font>",
        "Copiez <font face='Courier'>.env.example</font> vers <font face='Courier'>.env</font> puis renseignez "
        "<font face='Courier'>SECRET_KEY</font>, <font face='Courier'>WHATSAPP_*</font>, <font face='Courier'>VAPID_*</font> et "
        "<font face='Courier'>PUBLIC_BASE_URL</font> si besoin.",
        "Lancez l'application : <font face='Courier'>.venv\\Scripts\\python app.py</font> puis ouvrez "
        "<font face='Courier'>http://127.0.0.1:5000</font>.",
        "Tests automatises : <font face='Courier'>.venv\\Scripts\\python -m pytest tests -q</font>.",
        "Ajout d'une icone : <font face='Courier'>python scripts/add_food_icon.py image.jpg --key ma-cle --register</font>.",
    ]:
        story.append(Paragraph(text, styles["bullet"], bulletText="\u2022"))

    story.append(Spacer(1, 8 * mm))
    story.append(Paragraph(
        "Documentation detaillee egalement disponible dans le README du projet.",
        ParagraphStyle("foot", parent=styles["subtitle"], fontSize=8.5, textColor=MUTED),
    ))

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return output_path


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_OUT
    path = build(out)
    print(f"PDF genere : {path} ({os.path.getsize(path) // 1024} Ko)")
