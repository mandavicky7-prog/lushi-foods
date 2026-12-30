# Lushi Foods

Application **Flask** + interface dans `frontend/`.

## Lancer

```powershell
cd "D:\programme me\md\lushi foods"
.\.venv\Scripts\Activate.ps1
python app.py
```

Puis ouvrez http://127.0.0.1:5000

(Un `.venv` est déjà prêt sur D.)

## Structure

```
app.py                      # application Flask + base SQLite/PostgreSQL
airtel_money.py             # fournisseur Airtel Money (interface PaymentProvider)
database.py                 # accès base : SQLite local ou PostgreSQL (Vercel/Neon)
storage.py                  # stockage des images : disque local ou base PostgreSQL
vercel.json                 # configuration du déploiement Vercel (Flask)
requirements.txt            # Flask, reportlab, requests, cryptography, psycopg, pytest
.env.example                # variables d'environnement (Flask, WhatsApp, Airtel Money, fuseau)
.gitignore                  # .env, base et uploads locaux exclus de git
frontend/
  templates/                # interface (Jinja2)
  static/style.css          # styles
tests/test_app.py           # tests pytest
instance/lushi_foods.db     # base de données créée automatiquement
instance/uploads/           # images des plats (créé automatiquement)
```

## Comptes — propriétaire vs client

- **Créer un compte** : `/register`. Trois cartes « Je m'inscris en tant que… » :
  - **Client (gratuit)** : parcourir les restaurants, commander, télécharger ses
    factures ; aucun paiement, aucune page d'abonnement.
  - **Standard : 15 USD/mois** (3 restaurants) ou **Business : 30 USD/mois**
    (6 restaurants + espace publicitaire vidéo) : le compte est créé en
    propriétaire (`owner`), puis redirigé vers `/subscribe` pour payer par
    Airtel Money avant d'accéder à `/owner`.
- **Connexion** `/login`, **déconnexion** `/logout` (ne supprime **rien**).
  - La suppression d'un restaurant est **manuelle** : bouton
    « Supprimer mon restaurant » dans `/owner`, puis page de confirmation
    `/owner/delete` où le propriétaire doit saisir le **nom exact** du restaurant.
    La suppression efface le restaurant, ses plats, ses commandes, les notifications
    liées et les images des plats ; le compte propriétaire est conservé.
- Mots de passe hachés (`werkzeug.security`), session Flask.
- Seul le propriétaire d'un restaurant gère ses plats ; seul le client concerné
  **ou** le propriétaire voit une facture.

## Fonctionnalités

- **Restaurants** : espace `/restaurants` listant tous les restaurants, avec
  **barre de recherche** par **nom ou adresse** (aussi sur l'accueil).
- **Abonnement propriétaire payé par Airtel Money** (formules Standard 15 USD /
  mois = 3 restaurants, Business 30 USD / mois = 6 restaurants + espace
  publicitaire vidéo ; équivalents CDF au taux fixe 1 USD = 2 200 FC). **Seul le
  propriétaire paie ; les clients sont gratuits** et règlent leur commande
  directement au restaurant. → `/subscribe` (paiement manuel ou USSD push selon
  `AIRTEL_MODE`). Tant que l'abonnement n'est pas actif, l'espace propriétaire et
  la création de restaurant restent bloqués côté serveur.
- **Espace admin Lushi Foods** (`/admin`) : espace a cinq ecrans reserve au role
  `admin` (cree hors interface avec `flask create-admin`, jamais via `/register`).
  Il gere les abonnements par proprietaire (formules Standard 15 USD/mois et
  Business 30 USD/mois, etats, paiements, calendrier, reglages, journal) sans
  jamais afficher ni interroger commandes, factures, notifications, plats ou
  donnees personnelles des clients. Un proprietaire ou un client recoit 403 sur
  `/admin` ; un admin recoit 403 sur toutes les routes clients/proprietaires
  sensibles. Voir la section « Abonnements proprietaires et espace administrateur ».
- **Accueil et espace propriétaire repensés** (style agence premium) : hero
  cinématographique, plats à la une, bandeau de catégories défilant, cartes
  animées. Animations sobres dans `frontend/static/js/fx.js` (IntersectionObserver,
  compteurs, parallaxe légère) désactivées avec `prefers-reduced-motion` ; polices
  **Cormorant Garamond** + **Inter** via Google Fonts.
- **Créer un restaurant** (nom, adresse, téléphone propriétaire). → `/restaurants/new`
- **Modifier un restaurant** (nom, adresse, propriétaire, téléphone).
  → `/restaurants/<id>/edit`
- **Ajouter des plats** avec nom, **catégorie**, prix + **image**
  (PNG/JPG/JPEG/WEBP/GIF, 5 Mo max). → `/restaurants/<id>/menu/new`
- **Modifier / supprimer un plat** (propriétaire uniquement) ; la suppression
  efface aussi l'image du disque. → `/menu-items/<id>/edit`, `/menu-items/<id>/delete`
- **Images des plats** : affichage dans le menu, téléchargement de chaque image, et
  **espace d'export** (toutes les images en **ZIP**).
  → `/restaurants/<id>/images` + `/restaurants/<id>/images/export.zip`
- **Entrer dans un restaurant**, voir plats + prix. → `/restaurants/<id>`
- **Boutique en ligne (partie 1)** : catalogue de plats en **cartes produit** (photo,
  description, prix) et **bouton +** pour ajouter rapidement au panier.
  → `/restaurants/<id>/cart`
- **Panier** : quantités modifiables (plafonnées à **99**), retrait d'un plat, total,
  puis **validation de la commande** (compte **client** requis : les comptes
  propriétaires ne peuvent pas commander) avec génération de la facture.
  → `/restaurants/<id>/cart`, `/cart/add`, `/cart/update`, `/cart/clear`, `/checkout`
  (le panier est stocké dans la session ; le panier flottant avec pastille apparaît
  dans l'en-tête). Aucun paiement en ligne : la commande se règle directement auprès
  du restaurant.
- **Boutique — partie 2** :
  - **Recherche et filtres du catalogue** : par nom/description, **catégorie**
    (Entrées, Plats, Desserts, Boissons, Autres) et **tri** (prix croissant/décroissant,
    nom). Les filtres se combinent.
  - **Adresse de livraison** obligatoire à la validation du panier, reprise sur la
    facture HTML/PDF et dans la notification au propriétaire.
  - **Suivi des commandes** : statuts `pending` (En attente), `preparing`
    (En préparation), `ready` (Prête), `delivered` (Livrée), `cancelled` (Annulée).
    Le client suit ses commandes sur `/orders` ; le propriétaire change le statut
    depuis son tableau de bord (`POST /orders/<id>/status`, réservé au propriétaire).
- **Interface premium (nouveau design)** :
  - direction artistique « vitrine » : **thème sombre unique** (aucun sélecteur de
    thème), fond nuit (`#09090c`), cartes `#141418` à bordure fine, **orange vif**
    (`#ff6a00`, dégradé `#ffb347 → #ff7a00 → #ff5500`), halos lumineux, angles
    droits, titres serif (**Cormorant Garamond**), texte **Inter**, micro-libellés
    en majuscules ;
  - boutons à dégradé orange, relief, halo et reflet au survol ; cartes en verre
    avec liseré orange et effets de projecteur sur le hero ;
  - en-tête fin avec logo **« LUSHI FOODS. »**, liens Restaurants · Plats · Commandes,
    accès compte, **menu ☰** (plein écran animé sur mobile) et **panier flottant**
    avec pastille ;
  - accueil cinématographique : hero avec plat vedette, bandeau défilant,
    **carrousels 3D enroulés** (plats et restaurants), **mosaïque de catégories**
    et « Comment ça marche » ;
  - animations dans `frontend/static/js/fx.js` (reveal au scroll, tilt 3D, carrousel,
    panneau de composition, vol vers le panier, compteurs) et styles dans
    `frontend/static/css/fx.css` ; tout est désactivé avec `prefers-reduced-motion`
    et le contenu reste visible sans JS ;
  - les **images fournies du projet** (`frontend/static/img/food/`, assiette par
    défaut) servent de visuels de secours pour les plats sans photo.
- **Tailles et ingrédients par plat** :
  - le propriétaire ajoute, modifie ou retire des **tailles** (libellé, détail,
    supplément de prix avec devise) et des **ingrédients / suppléments** (nom,
    supplément, image facultative) dans le formulaire du plat ;
  - au clic sur **+**, un **panneau de composition** s'ouvre pour **tous les plats** :
    il montre d'abord le plat (photo uploadée, sinon icône de l'aliment), puis la
    taille par défaut présélectionnée (si le plat en a), les ingrédients cochables
    (si renseignés), la quantité 1–99 et le total recalculé en direct ; les sections
    sans option sont masquées et le plat reste ajoutable ; un ingrédient coché vole
    de sa touche vers le plat et s'y fige ;
  - le total est **toujours recalculé côté serveur** ; le panier garde une ligne
    par combinaison plat + taille + ingrédients (ajouts identiques fusionnés,
    plafond 99) ;
  - chaque commande enregistre un **instantané** (taille, ingrédients, prix unitaire),
    affiché sur la facture HTML/PDF, le message au propriétaire et la page livreur ;
  - un ancien panier ou une ancienne commande sans options reste valide.
- **Carte / localisation** : après une recherche, un bouton **« Marquer sur la map »**
  ouvre la position du restaurant sur une carte. → `/restaurants/<id>/map`
  (carte Google Maps intégrée + liens Google Maps / OpenStreetMap).
  La position exacte se renseigne **à l'inscription** (optionnel : elle pré-remplit
  la création du restaurant) et **à la création / modification du restaurant** :
  lien Google Maps existant collé (la position est lue automatiquement), bouton
  **« Utiliser ma position actuelle »** (géolocalisation du navigateur) ou
  coordonnées saisies. La page carte ne fait qu'afficher l'emplacement. Quand
  elles existent, les coordonnées GPS remplacent le nom + l'adresse pour la carte
  et les liens d'itinéraire (connexion Internet nécessaire).
- **Suivi livreur sans compte** : dans son espace, le propriétaire clique
  **« Suivi livreur »** sur une commande → un lien jetable est créé et peut être
  envoyé au livreur par **WhatsApp** (numéro optionnel). Le livreur ouvre
  `/delivery/<jeton>` sans se connecter : il voit l'adresse de livraison sur la
  carte, peut **activer sa localisation** (invite du navigateur, position affichée
  en direct), lance l'itinéraire et télécharge la **facture PDF**.
  Le jeton de **facture** (`/invoice/<jeton>.pdf`) est distinct du jeton de
  **suivi livreur** : révoquer l'un ne casse pas l'autre. Le message WhatsApp
  envoyé au propriétaire contient aussi ce lien PDF. Le propriétaire peut révoquer
  le lien de suivi à tout moment. La localisation du navigateur exige **HTTPS** (ou localhost) : définissez
  `PUBLIC_BASE_URL` (ex. `https://mon-app.example`) pour générer des liens publics
  utilisables depuis le téléphone du livreur.
- **Passer commande** (client connecté). → `/restaurants/<id>/order`
- **Facture PDF + HTML** : `/orders/<id>/invoice`,
  `/orders/<id>/invoice/download`, `/orders/<id>/invoice/download.html`
- **Facture transmise au propriétaire** : `notify_owner()`, table `notifications`.

## Menu d'accès, paramètres et partage

- **Menu ☰** en haut : Connexion / Créer un compte (ou mon espace),
  **Paramètres**, **Partager l'app**, Déconnexion.
- **Paramètres** (`/settings`) : **2 cartes indépendantes** :
  - **Devise** : **CDF** (FC) ou **USD** ($). Les montants sont **convertis**
    automatiquement dans la devise choisie, au taux fixe **1 USD = 2 200 CDF**.
    Chaque prix est enregistré **avec sa devise de saisie** (et un montant de
    référence en cents USD) : un prix saisi en CDF n'est jamais arrondi par un
    aller-retour USD (5 000 FC reste 5 000 FC). Chaque **commande** mémorise sa
    devise ; les factures HTML/PDF, le SMS au propriétaire et la page livreur
    l'affichent dans cette devise. Les prix des formules sont en USD et le
    paiement Airtel se fait dans `AIRTEL_CURRENCY` (CDF par défaut, taux fixe).
  - **Partager l'application**.
  - **Thème unique** : l'interface utilise un seul thème sombre « vitrine » à
    dominante orange vif ; aucun réglage de thème n'est proposé.
  - Préférences stockées dans la **session du navigateur** (devise uniquement).
- **Partager l'app** (`/share`) : lien, copier, partage natif, WhatsApp, Facebook,
  X/Twitter, Email.

## Envoi réel des messages — WhatsApp Cloud API (Meta)

Les identifiants se configurent dans le fichier local `.env` (copié depuis
`.env.example`, jamais partagé) :

```ini
WHATSAPP_ACCESS_TOKEN=xxxxxxxx          # jeton utilisateur système Meta
WHATSAPP_PHONE_NUMBER_ID=1234567890     # numéro expéditeur WhatsApp Business
WHATSAPP_BUSINESS_ACCOUNT_ID=           # optionnel (WABA)
WHATSAPP_API_VERSION=v23.0
WHATSAPP_TEMPLATE_LANG=fr
WHATSAPP_TEMPLATE_NEW_ORDER=nouvelle_commande
WHATSAPP_TEMPLATE_DELIVERY_LINK=lien_livreur
WHATSAPP_TEMPLATE_SUBSCRIPTION_REMINDER=rappel_abonnement
WHATSAPP_VERIFY_TOKEN=                  # vérification du webhook (étape G)
WHATSAPP_APP_SECRET=                    # signature X-Hub-Signature-256 (étape G)
PUBLIC_BASE_URL=https://mon-app.example # liens publics (HTTPS)
```

- **Modèles Utility uniquement** (aucun message promotionnel) : voir
  [`docs/whatsapp_templates.md`](docs/whatsapp_templates.md) pour les noms exacts,
  la catégorie, les paramètres `{{1}}`… et les règles Meta. Un modèle doit être
  créé puis **approuvé par Meta** avant tout envoi réel ; aucun modèle n'est
  déclaré approuvé par ce dépôt.
- **Consentement propriétaire** : la case « J'accepte de recevoir mes
  notifications de commande sur WhatsApp » est proposée à l'inscription
  propriétaire et modifiable dans `/owner`. Sans consentement, aucun message
  WhatsApp n'est envoyé (statut `skipped`). Les propriétaires existants sont non
  consentants par défaut et voient un bandeau dans leur espace.
- **Nouvelle commande** : le propriétaire reçoit le modèle `nouvelle_commande`
  (restaurant, n° de commande, total + devise, lien sécurisé). Aucun nom, aucune
  adresse, aucun téléphone client ni détail de plat n'est transmis. Sans
  fournisseur configuré, la notification reste `pending`.
- **Lien livreur** : depuis « Suivi livreur », le propriétaire renseigne le numéro
  WhatsApp du livreur, coche « Le livreur accepte de recevoir ce message » puis
  envoie le modèle `lien_livreur` (n° de commande + lien de suivi à jeton). Le
  bouton manuel `wa.me` reste disponible gratuitement, sans compte Meta.
- **Numéros** : normalisés en chiffres uniquement (préfixe `DEFAULT_PHONE_COUNTRY_CODE`,
  `+243` par défaut) ; un numéro invalide produit un statut `failed` avec un
  message clair, sans jamais casser la commande.
- **Échecs** : statut `failed`, code et message Meta (sans secret, jeton masqué)
  enregistrés pour les notifications ; les erreurs fréquentes (jeton 190,
  destinataire non autorisé/test 131030, modèle absent/non approuvé, fenêtre de
  24 h 131047) sont traduites par un message utile « Notification non envoyée ».
- **CLI de test** : `flask whatsapp-test <numéro>` envoie un modèle de test sans
  jamais afficher le jeton.

## Abonnements propriétaires et espace administrateur

Seuls les **propriétaires** paient l'abonnement ; les **clients** sont gratuits.
L'abonnement se règle par **Airtel Money** sur `/subscribe` (les commandes, elles,
se règlent directement au restaurant). L'administrateur peut confirmer ou refuser
les paiements dans `/admin`.

### Formules

- **Standard** : 15 USD / mois (33 000 FC au taux fixe 1 USD = 2 200 FC),
  **3 restaurants** maximum.
- **Business** : 30 USD / mois (66 000 FC), **6 restaurants** maximum et
  **espace publicitaire vidéo**.
- Les prix sont modifiables dans **Admin → Réglages** (`/admin/settings`) ; les
  limites de restaurants (`plans.max_restaurants`) sont initialisées à 3 / 6.
- Un propriétaire choisit sa formule sur `/subscribe` (Standard par défaut,
  Business mise en avant). L'admin peut aussi la changer depuis
  `/admin/subscriptions`.

### Changement de formule

- **Standard → Business** : le paiement se fait au **tarif Business** et ouvre
  une **nouvelle période à partir de la date de paiement**, **sans prorata** de
  la période Standard restante (récapitulatif affiché avant paiement).
- **Business → Standard** : le passage est mémorisé (`pending_plan_code`) et
  s'applique **au prochain paiement**, sans rien supprimer de la période Business
  en cours.

### Parcours `/subscribe` (Airtel Money)

- Un propriétaire **sans abonnement actif** (nouveau, expiré ou bloqué) est
  redirigé vers `/subscribe` dès la connexion. Tant qu'il n'a pas payé, seuls
  `/subscribe`, `/logout`, `/settings` et `/share` restent accessibles (contrôle
  serveur) ; `/owner` et la création de restaurant sont refusés.
- Les cartes Client / Standard / Business sont affichées avec les avantages, les
  prix en **USD et CDF** et la formule présélectionnée (modifiable avant
  paiement).
- **Client (gratuit)** : convertit le compte en `client` uniquement s'il n'a
  **aucun restaurant ni donnée propriétaire** ; sinon la carte est désactivée
  avec explication.
- **Payer avec Airtel Money** :
  - **mode manuel** : le numéro Airtel Money / code marchand et les consignes
    saisis par l'admin sont affichés ; le propriétaire paie puis déclare son
    numéro Airtel, l'identifiant de transaction reçu par SMS, la date et le
    montant (montant **calculé côté serveur**, toujours affiché en lecture
    seule) → paiement `pending` « Paiement en attente de confirmation » ;
    l'admin confirme ou refuse ;
  - **mode API** : après saisie du numéro Airtel (normalisé **E.164**, +243 par
    défaut), le serveur déclenche un **USSD push** ; le client tape son code
    **sur son téléphone**. L'écran affiche « En attente de confirmation sur votre
    téléphone… », un compte à rebours, interroge le statut sans recharger (bouton
    « Vérifier mon paiement » en repli), puis succès / échec / délai dépassé avec
    « Réessayer » ou « Payer manuellement ».
- Paiement confirmé → abonnement actif (échéance = paiement + durée de période)
  → redirection `/owner` avec message de bienvenue.

### Modes Airtel Money : `manual` et `api`

Un seul paramètre : `AIRTEL_MODE` (`manual` par défaut, ou `api`). Les deux
modes passent par `record_payment(...)` et la table `subscription_payments` ;
le code fournisseur est isolé derrière l'interface `PaymentProvider`
(`airtel_money.py`) pour permettre un changement de fournisseur.

- **Mode manuel** : aucune clé requise. L'admin renseigne le numéro Airtel
  Money / code marchand et les consignes dans `/admin/settings`. Le propriétaire
  déclare son paiement ; l'admin confirme ou refuse. **Deux déclarations avec le
  même identifiant de transaction sont refusées** (unicité en base).
- **Mode API** : OAuth2, signature des requêtes (`AIRTEL_SIGNING_ENABLED`) et
  référence unique par paiement. Si les clés manquent ou si l'API est
  indisponible, l'application **bascule automatiquement en mode manuel** avec un
  message clair (jamais d'erreur 500).
- **Webhook** `/webhooks/airtel` : exempté de CSRF mais **jamais cru sur
  parole** : signature vérifiée, puis **statut ré-interrogé côté serveur** avant
  confirmation ; montant, devise, référence et propriétaire vérifiés ;
  traitement **idempotent** (un rejeu ne prolonge jamais deux fois). Un paiement
  sous-évalué ou divergent reste `pending` et visible par l'admin.
- **Expiration** : les demandes non payées expirent après
  `payment_expiry_minutes` (30 min par défaut, réglable admin).

Champs ajoutés à `subscription_payments` (migration idempotente) : `provider`,
`provider_reference` (unique), `provider_status`, `msisdn`, `airtel_mode`
(canal manuel/API ; la colonne historique `mode` reste
`mobile_money/cash/bank/other`), `requested_at`, `confirmed_at`, `expires_at`,
`raw_callback` (audit interne, jamais affiché).

### Variables d'environnement Airtel

```ini
AIRTEL_MODE=manual            # manual (defaut) ou api
AIRTEL_ENV=sandbox            # sandbox (defaut) ou production
AIRTEL_CLIENT_ID=
AIRTEL_CLIENT_SECRET=
AIRTEL_COUNTRY=CD
AIRTEL_CURRENCY=CDF           # CDF ou USD
AIRTEL_CALLBACK_SECRET=       # verification des callbacks
AIRTEL_SIGNING_ENABLED=true
AIRTEL_BASE_URL=             # optionnel
PUBLIC_BASE_URL=https://mon-app.example   # URL du callback /webhooks/airtel
```

### Tester en sandbox

1. Renseignez `AIRTEL_MODE=api`, `AIRTEL_ENV=sandbox`, les identifiants sandbox
   Airtel et `PUBLIC_BASE_URL` (URL publique joignable, ex. tunnel HTTPS).
2. Connectez-vous comme propriétaire, ouvrez `/subscribe`, choisissez une
   formule et saisissez un numéro Airtel de test.
3. Confirmez l'USSD push sur le téléphone de test, puis vérifiez l'écran
   d'attente (ou `/admin/payments`). Le callback peut aussi être rejoué
   manuellement ; il doit rester idempotent.
4. Sans clés (ou en cas d'API indisponible), le mode manuel prend le relais :
   l'admin confirme la déclaration dans `/admin/payments`.

L'API Airtel étant accessible via un compte développeur, la suite de tests
utilise un **faux fournisseur** (`PAYMENT_PROVIDER` injecté) sans aucun réseau.

### États d'abonnement : `subscription_state(owner, today)`

Un abonnement par propriétaire (`subscriptions.owner_id` unique). L'état est
calculé à la volée avec la date du jour dans `APP_TIMEZONE`
(`Africa/Lubumbashi` par défaut) :

| État | Signification |
| --- | --- |
| `active` | Échéance future en dehors du préavis. |
| `renewal_due` | Échéance dans les `reminder_days` jours (préavis, 7 jours par défaut). |
| `late` | Échéance dépassée mais encore dans le délai de grâce (grâce propre de l'abonnement sinon `default_grace_days`, 3 jours par défaut). |
| `blocked` | Échéance + grâce dépassées, **ou** blocage manuel par l'admin. |
| `payment_pending` | Un paiement `pending` existe ; il n'a aucun effet sur les dates et ne débloque jamais un abonnement bloqué (un abonnement bloqué reste `blocked`). |

### Paiements d'abonnement : `record_payment(...)`

`record_payment(...)` est le **point d'entrée unique** pour enregistrer un
paiement (table `subscription_payments`) :

- statut `pending` (déclaration propriétaire « J'ai payé » ou demande USSD), `confirmed`, `rejected` ou `expired` ;
- devise saisie `USD` ou `CDF`, montant saisi conservé, montant de référence en
  cents USD (taux fixe 22 FC par cent USD), formule au moment du paiement,
  mode (`mobile_money`, `cash`, `bank`, `other`), référence, date, nombre de
  périodes, début/fin de période, enregistré par `admin` ou `owner`, note ;
- un paiement **`confirmed`** prolonge l'abonnement : nouvelle échéance =
  ancienne échéance + durée × périodes si l'ancienne échéance n'est pas
  dépassée, sinon date du paiement + durée × périodes ;
- un paiement **`rejected`** n'a aucun effet sur l'échéance ;
- si le montant est inférieur au prix de la formule, l'enregistrement/confirmation
  est refusé sauf case explicite **« accepter quand même »** (`accept_underpaid`) ;
- la confirmation lève le blocage automatique (échéance dépassée), mais **jamais**
  un blocage manuel : seul l'admin peut lever `manual_block` ;
- le paiement `confirmed` réactive les restaurants du propriétaire.

### Espace administrateur (`/admin`)

Cinq écrans seulement, réservés au rôle `admin` :

1. **Tableau de bord** (`/admin`) : restaurants actifs/bloqués, comptes clients
   (`COUNT` uniquement + inscriptions du mois), visiteurs aujourd'hui / 7 j / 30 j
   avec graphique CSS, abonnés par formule, répartition par état, argent encaissé
   (mois, mois précédent, total, par formule en USD et CDF), échéances des
   30 prochains jours.
2. **Abonnements** (`/admin/subscriptions`) : tableau de tous les propriétaires
   avec recherche et filtres état/formule ; par ligne : enregistrer un paiement,
   programmer/modifier l'échéance (date), prolonger de N jours, changer de formule,
   régler le délai de grâce, bloquer/débloquer manuellement, notes internes
   (confirmations demandées pour les actions destructrices).
3. **Paiements** (`/admin/payments`) : journal complet et file des déclarations
   en attente (Confirmer / Refuser). Chaque ligne indique le mode historique, le
   canal Airtel (manuel/API), le statut Airtel, l'identifiant de transaction et
   le numéro **masqué** (3 derniers chiffres uniquement) ; un montant inférieur
   au prix exige une acceptation explicite.
4. **Calendrier** (`/admin/calendar`) : grille mensuelle calculée côté serveur,
   navigation par mois, échéances / retards / blocages prévus, clic sur un jour
   pour la liste des propriétaires concernés et leurs actions, liste « À relancer ».
5. **Réglages** (`/admin/settings`) : prix des formules, durée de période (1 mois
   par défaut), délai de grâce par défaut, préavis, numéro Airtel Money / code
   marchand, consignes de paiement, expiration des demandes de paiement et
   tentatives max par heure, mode Airtel en **lecture seule depuis `.env`**,
   rappels d'abonnement WhatsApp (désactivés par défaut), journal des actions admin.

L'admin voit d'un propriétaire uniquement : nom, contact (e-mail / téléphone pour
relance), nom du restaurant, formule et informations d'abonnement. Les pages admin
n'interrogent **jamais** `orders`, `order_items`, `notifications` ni `menu_items`,
et les données clients ne sont utilisées que par comptage (`COUNT` des comptes
`client` + inscriptions par mois). **« Argent arrivé »** = uniquement les paiements
d'abonnement `confirmed`, jamais le chiffre d'affaires des restaurants.

Un compte admin ne peut accéder à aucune route sensible (→ **403**) : factures
(`/orders/<id>/invoice*`, `/invoice/<jeton>.pdf`), commandes, suivi livreur
(`/delivery/<jeton>`), notifications, paniers, adresses/téléphones clients,
plats/images de plats, `/owner`, inscription, etc. Réciproquement, un propriétaire
ou un client reçoit **403** sur `/admin/*`. Toutes les actions admin sont
journalisées dans `admin_audit_log` (qui, quoi, quand, sur quel abonnement).

### Blocage d'un propriétaire

Quand l'abonnement n'est **pas actif** (aucune échéance, échéance + grâce
dépassées ou blocage manuel) :

- le propriétaire peut toujours se connecter, mais seuls `/subscribe`, `/logout`,
  `/settings` et `/share` restent accessibles ; les autres pages redirigent vers
  `/subscribe` avec le message « Votre abonnement est suspendu — veuillez payer
  pour continuer » (ou « n'est pas actif ») ;
- `/subscribe` affiche les formules et l'étape de paiement Airtel Money (manuelle
  ou API) ;
- ses restaurants sont masqués des listes, recherches et plats à la une ; la page
  restaurant, le panier, le checkout et `place_order` sont refusés avec un message clair ;
- les commandes passées restent visibles par les clients concernés (commandes et
  factures) ; les autres restaurants ne sont pas affectés ;
- avant le blocage, un bandeau prévient le propriétaire : « Abonnement à renouveler
  dans X jours » puis « En retard, blocage le … » (le délai de grâce reste
  accessible).

Les rappels d'abonnement WhatsApp sont **désactivés par défaut** (option dans
Réglages) et ne partent jamais automatiquement : la commande dédiée envoie le
modèle Utility `rappel_abonnement` aux seuls propriétaires consentants si l'option
est activée et WhatsApp Cloud API configuré (hors quota) :

```powershell
.\.venv\Scripts\python.exe -m flask --app app send-subscription-reminders
```

### Migration des propriétaires existants

Au démarrage (`init_db()`), de façon idempotente :

- chaque propriétaire sans abonnement reçoit un abonnement `standard`, avec une
  échéance de départ à `EXISTING_OWNER_START_DATE` (AAAA-MM-JJ) si renseignée,
  sinon aujourd'hui + `EXISTING_OWNER_START_DAYS` (30 jours par défaut) : personne
  n'est bloqué au déploiement ; ses restaurants sont marqués actifs ;
- l'ancienne table `admins` est importée dans `users` avec le rôle `admin` ;
- l'ancienne table `subscription_payments` (liée au restaurant) est conservée
  sous le nom `subscription_payments_legacy` avant création du nouveau schéma ;
- les tables `plans`, `subscriptions`, `admin_settings`, `admin_audit_log`,
  `site_stats_daily`, `site_stats_visitors` et les index sont créés si besoin ;
- les colonnes Airtel Money (`provider`, `provider_reference` unique,
  `provider_status`, `msisdn`, `airtel_mode`, `requested_at`, `confirmed_at`,
  `expires_at`, `raw_callback`) et le statut `expired` sont ajoutés de façon
  idempotente ; si l'ancienne table `subscription_payments` ne les accepte pas,
  elle est reconstruite en conservant ses données ; les réglages Airtel
  (`airtel_money_number`, `payment_expiry_minutes`,
  `payment_max_attempts_per_hour`) et `plans.max_restaurants` (3 / 6) sont migrés.

### Créer un compte administrateur

Le rôle `admin` est **interdit à l'inscription** `/register` (refus serveur même
si le formulaire est falsifié) et aucun lien `/admin` n'apparaît dans l'interface
publique. La création se fait hors interface par la commande Flask :

```powershell
.\.venv\Scripts\python.exe -m flask --app app create-admin
```

La commande demande l'e-mail et le mot de passe (saisie masquée + confirmation),
hache le mot de passe et refuse un e-mail déjà utilisé. Le script historique
`scripts/creer_admin.py` reste disponible et écrit désormais dans `users`
(rôle `admin`). La connexion se fait sur `/login` (les non connectés sur
`/admin/*` sont redirigés vers `/login`, les autres rôles reçoivent 403).

### Comptage anonyme des visites

Les pages publiques suivies sont l'accueil `/`, la liste `/restaurants` et les
pages restaurant `/restaurants/<id>` (GET uniquement, réponses < 400). Sont exclus :
les POST, les fichiers statiques, `/admin`, les pages privées (`/owner`,
`/delivery/<jeton>`, `/invoice/<jeton>`, commandes, factures), les robots
(détection User-Agent), l'administrateur lui-même, ainsi que les visites avec
`DNT: 1` ou `Sec-GPC: 1`. Aucun outil tiers ni Analytics n'est chargé.

Le compteur pose un cookie aléatoire propre à l'application (`lushi_vid`,
32 caractères hexadécimaux, `HttpOnly`, `SameSite=Lax`, `Secure` selon la
configuration). Aucune adresse IP, aucun User-Agent et aucun chemin détaillé ne
sont stockés : seuls des agrégats quotidiens (`site_stats_daily` :
`unique_visitors`, `page_views`) et des hachages HMAC-SHA256
`jour:identifiant` (`site_stats_visitors`, purgés au-delà de 2 jours par
`prune_visitor_hashes`) sont conservés. Le tableau de bord admin affiche les
visiteurs uniques et pages vues d'aujourd'hui, 7 jours, 30 jours et un graphique
sur 14 jours.

### Variables d'environnement utiles

```ini
APP_TIMEZONE=Africa/Lubumbashi
EXISTING_OWNER_START_DAYS=30
EXISTING_OWNER_START_DATE=
```

## Sécurité

- **SECRET_KEY** : lue depuis `.env` ; l'application **refuse de démarrer** en
  production si elle est absente ou égale à la valeur par défaut (utilisez
  `FLASK_DEBUG=1` uniquement en développement local).
- **Debug** : `FLASK_DEBUG` (`false` par défaut).
- **Session** : cookie `SameSite=Lax`, `HttpOnly`, `Secure` activé
  automatiquement hors debug (`SESSION_COOKIE_SECURE` pour forcer), durée de vie
  `SESSION_LIFETIME_DAYS` (7 jours). L'identifiant de session est renouvelé à la
  connexion (anti-fixation) ; le panier et les préférences sont conservés.
- **CSRF** : jeton vérifié sur **tous les POST** (formulaires et API), champ
  `csrf_token`. Seul le webhook Airtel Money (`/webhooks/airtel`) en est exempté :
  son authenticité est vérifiée par signature, puis le statut est ré-interrogé
  côté serveur (traitement idempotent).
- **Redirection `next`** : seuls les chemins locaux sont acceptés (`//` et les URLs
  absolues sont refusés).
- **Anti force brute** : table SQLite `login_attempts` (aucune dépendance) ;
  `LOGIN_MAX_ATTEMPTS` (5) échecs par **IP** ou par **e-mail** déclenchent un
  blocage de `LOGIN_BLOCK_SECONDS` (10 minutes), levé automatiquement. Le message
  reste générique (« Email ou mot de passe incorrect ») et le mot de passe est
  vérifié même si l'e-mail n'existe pas, pour ne pas révéler la présence d'un
  compte (ni par le texte, ni par le temps de réponse). `/register` ne vérifie
  pas d'identifiants : pas de blocage anti force brute nécessaire.
- **En-têtes** (toutes les réponses) : `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: same-origin` (`no-referrer` sur les pages à jeton public),
  `X-Frame-Options: SAMEORIGIN` + `Content-Security-Policy: frame-ancestors 'self'`
  (l'app ne peut pas être incluse dans l'iframe d'un autre site ; les iframes
  sortantes comme la carte Google Maps du suivi livreur restent autorisées).
- **Liens publics** : le suivi livreur répond **404** dès que la commande est
  « Livrée » ou « Annulée » (plus d'accès au nom, téléphone ou adresse du client).
  Le lien de facture expire après `INVOICE_LINK_TTL_DAYS` (30 jours) via
  `orders.invoice_token_expires_at` ; le propriétaire peut le régénérer depuis
  la page « Suivi livreur ». Les jetons de suivi et de facture restent
  indépendants.
- **Téléphones** : normalisés en **E.164** à l'inscription, à la création /
  modification d'un restaurant, au checkout et pour le livreur
  (`0812…` → `+243812…` avec `DEFAULT_PHONE_COUNTRY_CODE`, `00…` → `+…`).
  Validation maison documentée (aucune dépendance) : `+` puis 8 à 15 chiffres,
  indicatif non nul (ITU-T E.164) ; un numéro invalide affiche un message clair.
- **Autorisations** : chaque route qui modifie des données vérifie le rôle
  (`role_required`) et la propriété de la ressource (restaurant, plat, commande,
  lien de facture) ; un propriétaire n'agit que sur ses propres données.
- **Erreurs** : pages 404/500 propres, sans trace Python exposée hors debug
  (la trace reste dans les logs serveur).
- **Abonnement** : `subscription_status` (active / past_due / canceled / inactive) et
  l'échéance `subscription_current_period_end` (ou `subscription_until`) sont vérifiés
  par `subscription_active()` avant d'afficher un restaurant (page, carte, images) ou
  d'accepter une commande ; l'échéance est visible dans `/owner`. L'espace
  propriétaire et la création de restaurant exigent en plus un abonnement actif
  (`has_active_subscription`).
- **Airtel Money** : aucun code secret (PIN) n'est demandé, transmis ni stocké ;
  les journaux ne contiennent ni secret ni numéro complet ; les numéros sont
  masqués côté admin (3 derniers chiffres) ; les tentatives de paiement sont
  limitées par propriétaire et par heure ; les demandes non payées expirent.

## Déploiement sur Vercel

L'application fonctionne en deux modes, sans changement pour le développement local :

- **Local (par défaut)** : sans `DATABASE_URL`, la base reste SQLite dans
  `instance/lushi_foods.db` et les images sur disque dans `instance/uploads/`.
  Les 77 tests pytest utilisent ce mode.
- **Vercel (production)** : `DATABASE_URL` pointe vers PostgreSQL (intégration
  **Neon** du Vercel Marketplace) et les images sont stockées dans la table
  `media_files` (BYTEA) de PostgreSQL, car le disque des fonctions Vercel est
  éphémère et en lecture seule. `database.py` adapte SQLite vers PostgreSQL
  (placeholders, `AUTOINCREMENT`, `ON CONFLICT`, `RETURNING id`, `date('now')`,
  `COLLATE NOCASE`, erreurs d'intégrité) et `storage.py` choisit automatiquement
  le stockage (forçable avec `STORAGE_BACKEND=local|database`).

Fichiers ajoutés pour l'hébergement : `vercel.json` (entrée Flask `app.py`,
inclusion de `frontend/**` et des modules Python, durée max 60 s),
`.python-version` (Python 3.12), `.vercelignore` (exclut `.venv`, `tests`,
`instance`, `.env*` de l'archive déployée), `database.py`, `storage.py` et
`scripts/migrate_sqlite_to_postgres.py`.

### Mise en place

```powershell
# 1. Lier le dossier au projet Vercel (une seule fois)
vercel link

# 2. Provisionner PostgreSQL Neon et connecter ses variables au projet
vercel install neon

# 3. Variables d'environnement Vercel (Production + Preview)
#    SECRET_KEY (obligatoire), FLASK_DEBUG=0, PROXY_FIX_HOPS=1,
#    SESSION_COOKIE_SECURE=1, PUBLIC_BASE_URL=https://<domaine-production>
#    (facultatif : WHATSAPP_*, VAPID_*, AIRTEL_*, LUSHI_CONTACT_*)

# 4. Copier les données locales (utilisateurs, abonnements, réglages, images)
#    vers PostgreSQL : définir DATABASE_URL puis lancer (idempotent)
.\.venv\Scripts\python.exe scripts\migrate_sqlite_to_postgres.py

# 5. Déployer en production
vercel --prod
```

Notes :

- `DATABASE_URL` est injectée automatiquement par l'intégration Neon (pour
  `Production` et `Preview`) ; ne la mettez pas dans `.env` versionné.
- `PUBLIC_BASE_URL` sert aux liens publics (facture, suivi livreur, callback
  Airtel) ; sans elle, l'application utilise l'hôte de la requête (corrigé par
  `PROXY_FIX_HOPS=1` derrière le proxy Vercel).
- Le schéma PostgreSQL est créé/mis à jour automatiquement au démarrage
  (`schema_meta` + verrou consultatif PostgreSQL) ; les index uniques de
  paiements et de jetons sont recréés côté PostgreSQL.
- Limites Vercel à connaître : corps de requête/réponse ~4,5 Mo (les exports ZIP
  et PDF volumineux peuvent être refusés), démarrages à froid, et les images
  stockées en base consomment l'espace du forfait Neon. WhatsApp Cloud API et
  Airtel Money exigent leurs variables d'environnement respectives.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```

`tests/test_app.py` couvre l'application générale ; `tests/test_airtel.py` couvre
le complément Airtel Money (parcours trois cartes, redirection sans abonnement,
limites par formule, mode manuel, mode API avec un faux fournisseur sans réseau,
webhook signé/rejoué, conversion client, numéros masqués). Aucun test ne contacte
l'API Airtel réelle.

## Limites honnêtes

- **Commandes** : elles se règlent directement au restaurant, aucun paiement en
  ligne de commande n'existe.
- **Intégration Airtel Money officielle** : l'accès au portail développeurs Airtel
  (compte Op-Co RDC) est nécessaire pour confirmer les URLs, en-têtes, format de
  signature, unité des montants et codes d'erreur exacts. Les points non
  vérifiables sont marqués `TODO` dans `airtel_money.py` ; `AIRTEL_BASE_URL`
  permet de surcharger l'hôte. En mode manuel, aucune dépendance Airtel n'est
  requise.
- **Envoi WhatsApp réel** : logique branchée et testée avec un faux fournisseur
  (aucun réseau dans les tests) ; la livraison réelle dépend d'un compte Meta
  WhatsApp Business, d'un numéro expéditeur, d'un jeton valide et de modèles
  Utility approuvés (voir `docs/whatsapp_templates.md`).

## Notifications (Web Push + WhatsApp Cloud API)

- **WhatsApp Cloud API (Meta)** : envoi via modèles Utility (pas de texte libre hors fenêtre). Configuration par variables d'environnement (WHATSAPP_ACCESS_TOKEN, WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_BUSINESS_ACCOUNT_ID, WHATSAPP_TEMPLATE_*, WHATSAPP_VERIFY_TOKEN, WHATSAPP_APP_SECRET). Aucun secret en base/log.
- **Consentement** : opt-in propriétaire obligatoire avant tout WhatsApp automatique ; lien livreur envoyé seulement avec consentement explicite du livreur.
- **Web Push (PWA)** : VAPID (VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY, VAPID_SUBJECT). Génération : lask generate-vapid-keys. Le push fonctionne uniquement en HTTPS (ou localhost). Le service worker /sw.js a la portée /, n'est pas mis en cache et ne met en cache aucune page privée.
- **File d'envoi** : 
otification_deliveries (idempotence commande/canal/type). Le worker traite la file : lask notifications-worker --once ou --loop. Sur Vercel (serverless) le worker ne peut pas tourner en continu : utiliser un service d'arrière-plan / cron externe.
- **Webhook Meta** : GET/POST /webhooks/whatsapp (vérification + signature X-Hub-Signature-256, idempotent). Configurer l'URL publique HTTPS dans l'app Meta.
- **Limites** : quota mensuel WhatsApp par formule (admin). Les rappels d'abonnement ne consomment pas le quota. Le coût affiché est une estimation (messages livrés × tarif utility).
