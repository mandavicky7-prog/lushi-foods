# Modeles de messages WhatsApp (Lushi Foods)

Tous nos envois WhatsApp sont **initiés par l'application** (commande, lien
livreur, rappel d'abonnement). Ils utilisent donc uniquement des **modèles
approuvés** (catégorie **Utility**, langue **fr**), jamais de texte libre.

> Les modèles ci-dessous sont à créer et faire approuver par le propriétaire du
> compte dans **WhatsApp Manager**. Ce document ne garantit pas qu'ils sont
> approuvés : leur statut doit être vérifié dans WhatsApp Manager (un modèle non
> approuvé ou en pause est refusé par Meta).

## Règles de rédaction Meta (vérifiées dans la documentation officielle)

Sources consultées le 29/12/2026 :

- Template fundamentals :
  https://developers.facebook.com/docs/whatsapp/business-management-api/message-templates/
- Utility templates :
  https://developers.facebook.com/documentation/business-messaging/whatsapp/templates/utility-templates/utility-templates/
- Messages API (Cloud API) :
  https://developers.facebook.com/docs/whatsapp/cloud-api/reference/messages

Points applicables à nos trois modèles :

- **Nom** : minuscules, chiffres et `_` uniquement, 512 caractères maximum.
- **Langue** : code de langue explicite (`fr` pour nos modèles).
- **Paramètres positionnels** : `{{1}}`, `{{2}}`, etc., dans l'ordre exact des
  valeurs envoyées dans `components[].parameters[]`.
- **Exemples obligatoires** : si le corps contient des variables, la création
  du modèle doit fournir une valeur d'exemple pour **chaque** paramètre
  (`example.body_text` pour le format positionnel).
- **Corps** : 1024 caractères maximum. Les paramètres envoyés à l'exécution sont
  nettoyés par l'application (pas de retour à la ligne ni de tabulation, 1024
  caractères maximum) et ne doivent jamais contenir de données personnelles
  client (ni nom, ni adresse, ni téléphone, ni détail des plats).
- **Catégorie Utility** : contenu strictement transactionnel lié à une commande
  ou à un abonnement, sans promotion. Un texte promotionnel peut être reclassé
  en « marketing » par Meta (tarification différente).
- Un modèle doit avoir le statut **APPROVED** (ou être actif / en qualité
  pending) pour être envoyé ; sinon Meta renvoie une erreur de modèle.
- Les paramètres ne peuvent pas être vides ; l'application limite chaque
  valeur à 1024 caractères.

> TODO : vérifier dans WhatsApp Manager les éventuelles règles de mise en page
> supplémentaires affichées lors de la création (par exemple restrictions sur
> les variables en début/fin de texte) ; elles ne sont pas reproduites ici sans
> confirmation de la documentation consultée.

## 1. `nouvelle_commande`

- **Nom exact** : `nouvelle_commande`
- **Langue** : `fr`
- **Catégorie** : `Utility`
- **Variables** : `{{1}}` nom du restaurant, `{{2}}` numéro de commande,
  `{{3}}` total avec devise, `{{4}}` lien vers la commande (page protégée par
  connexion).
- **Corps proposé** (à coller dans WhatsApp Manager) :

  ```text
  Nouvelle commande chez {{1}} : commande {{2}}, total {{3}}. Ouvrez la commande dans votre espace propriétaire : {{4}}. Merci de la traiter depuis Lushi Foods.
  ```

- **Exemples de valeurs** (obligatoires à la création) :

  | Variable | Exemple |
  |---|---|
  | `{{1}}` | `Chez Ali` |
  | `{{2}}` | `F-000042` |
  | `{{3}}` | `12,50 $` |
  | `{{4}}` | `https://lushi-foods.vercel.app/orders/42/invoice` |

- **Confidentialité** : aucun nom, téléphone ou adresse du client, aucun détail
  des plats. Le lien pointe vers une page protégée par connexion.

## 2. `lien_livreur`

- **Nom exact** : `lien_livreur`
- **Langue** : `fr`
- **Catégorie** : `Utility`
- **Variables** : `{{1}}` numéro de commande, `{{2}}` lien de suivi livreur
  (jeton existant, distinct du jeton de facture).
- **Corps proposé** :

  ```text
  Suivi de livraison pour la commande {{1}} : {{2}}. Transmettez ce lien au livreur pour qu'il partage sa position. Merci.
  ```

- **Exemples de valeurs** :

  | Variable | Exemple |
  |---|---|
  | `{{1}}` | `F-000042` |
  | `{{2}}` | `https://lushi-foods.vercel.app/delivery/exemple-jeton` |

- **Confidentialité** : seuls le numéro de commande et le lien de suivi sont
  envoyés ; ni l'adresse ni le téléphone du client.

## 3. `rappel_abonnement`

- **Nom exact** : `rappel_abonnement`
- **Langue** : `fr`
- **Catégorie** : `Utility`
- **Variables** : `{{1}}` nom du restaurant, `{{2}}` date d'échéance,
  `{{3}}` formule d'abonnement.
- **Corps proposé** :

  ```text
  Rappel : l'abonnement {{3}} du restaurant {{1}} arrive à échéance le {{2}}. Merci de régulariser depuis votre espace propriétaire Lushi Foods.
  ```

- **Exemples de valeurs** :

  | Variable | Exemple |
  |---|---|
  | `{{1}}` | `Chez Ali` |
  | `{{2}}` | `31/01/2027` |
  | `{{3}}` | `Standard` |

- **Confidentialité** : aucune donnée client, aucun détail de commande.

## 4. Modèle de test optionnel (`test_whatsapp`)

La commande `flask whatsapp-test <numéro>` envoie un modèle de test. Par
défaut : `test_whatsapp` (langue `fr`, catégorie `Utility`, un paramètre
`{{1}}`). Vous pouvez aussi passer `--template <nom>` et `--param <valeur>`
(option répétable) pour utiliser un modèle déjà approuvé. Ce modèle de test est
optionnel pour le fonctionnement de l'application.

Exemple de corps : `Test de configuration Lushi Foods : {{1}}.`

## Envoi technique (pour référence)

`POST https://graph.facebook.com/<WHATSAPP_API_VERSION>/<WHATSAPP_PHONE_NUMBER_ID>/messages`

En-têtes : `Authorization: Bearer <WHATSAPP_ACCESS_TOKEN>` et
`Content-Type: application/json`.

Corps (modèle positionnel, paramètres du corps uniquement) :

```json
{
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
          {"type": "text", "text": "https://lushi-foods.vercel.app/orders/42/invoice"}
        ]
      }
    ]
  }
}
```

Le numéro `to` est normalisé au format international en chiffres uniquement,
sans `+` ni espaces, avec `DEFAULT_PHONE_COUNTRY_CODE` (par défaut `+243`).
