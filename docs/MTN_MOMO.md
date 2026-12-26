# Rechargement MTN MoMo : obtenir les clés et activer

> **État** : l'intégration a été testée uniquement contre une API MTN simulée.
> Aucun appel n'a été fait au bac à sable MTN et aucun vrai paiement n'a été
> effectué.

Elle reste désactivée tant que `PAYMENT_LIVE_MODE=true` et les quatre variables
obligatoires ne sont pas toutes renseignées sur le serveur. Ne mettez jamais ces
valeurs dans le dépôt : elles se saisissent dans les variables d'environnement
de l'hébergeur (ou dans `backend/.env` en local, ignoré par Git).

## Variables

| Variable | Obligatoire | Valeur |
| --- | --- | --- |
| `MTN_MOMO_SUBSCRIPTION_KEY` | oui | Clé d'abonnement (Primary Key) du produit **Collection** |
| `MTN_MOMO_API_USER` | oui | API User (UUID) |
| `MTN_MOMO_API_KEY` | oui | API Key associée à cet API User |
| `MTN_MOMO_TARGET_ENVIRONMENT` | oui | `sandbox` pour les essais, `mtncameroon` en production |
| `MTN_MOMO_CALLBACK_URL` | non | `https://<votre-api>/api/v1/payments/mtn-momo/callback` |
| `MTN_MOMO_BASE_URL` | non | Remplace l'adresse de l'API MTN choisie par défaut |

La devise suit l'environnement : EUR dans le bac à sable, XAF sinon.

## 1. Clés de test (bac à sable)

1. Créer un compte sur <https://momodeveloper.mtn.com/signup> et l'activer par
   le lien reçu par e-mail (valable 24 heures).
2. Dans **Products**, s'abonner à **Collection**. La Primary Key apparaît dans le
   profil : c'est `MTN_MOMO_SUBSCRIPTION_KEY`.
3. Créer l'API User, puis sa clé. `providerCallbackHost` est le nom d'hôte de
   votre API, sans `https://` ni chemin.

   ```bash
   SUBSCRIPTION_KEY="..."            # Primary Key du produit Collection
   API_USER="$(uuidgen | tr 'A-Z' 'a-z')"
   BASE="https://sandbox.momodeveloper.mtn.com/v1_0/apiuser"

   curl -i -X POST "$BASE" \
     -H "X-Reference-Id: $API_USER" \
     -H "Ocp-Apim-Subscription-Key: $SUBSCRIPTION_KEY" \
     -H "Content-Type: application/json" \
     -d '{"providerCallbackHost": "api.exemple.com"}'      # attendu : 201

   curl -X POST "$BASE/$API_USER/apikey" \
     -H "Ocp-Apim-Subscription-Key: $SUBSCRIPTION_KEY" -d ''   # renvoie {"apiKey": "..."}

   echo "$API_USER"
   ```

   L'API Key n'est affichée qu'une fois ; si elle est perdue, il faut en générer
   une autre.
4. Renseigner les variables avec `MTN_MOMO_TARGET_ENVIRONMENT=sandbox`.

**Attention** : le bac à sable ne débite personne, mais un paiement de test
« réussi » crédite le portefeuille de l'application. Ne l'utilisez jamais avec
la base de données de production.

## 2. Clés de production (Cameroun)

1. Sur le portail développeur, choisir **Go-Live**, le pays (Cameroun), puis
   l'offre et le produit Collection.
2. Fournir les informations KYC du propriétaire et de l'entreprise, puis
   télécharger, compléter et déposer les documents et le contrat signé. MTN les
   examine avant d'approuver ; demandez-lui la liste des pièces et les délais.
3. Après approbation, récupérer la clé d'abonnement de production sur
   <https://momoapi.mtn.com/profile>. Dans le portail partenaire dont MTN envoie
   l'accès, créer l'API User (l'identifiant et la clé ne s'affichent qu'une fois)
   et déclarer l'hôte de callback.
4. Mettre `MTN_MOMO_TARGET_ENVIRONMENT=mtncameroon`.
5. **Faire confirmer par MTN l'adresse de l'API de production.** La valeur par
   défaut, `https://proxy.momoapi.mtn.com`, vient de guides d'intégration tiers ;
   une autre adresse (`https://momoapi.momo.africa`) est aussi mentionnée. Au
   besoin, la corriger avec `MTN_MOMO_BASE_URL`.

## 3. Callback (facultatif)

- HTTPS obligatoire, même hôte que celui déclaré avec l'API User, et un
  certificat d'une autorité acceptée par MTN.
- MTN n'envoie le callback qu'une fois. L'application n'en dépend pas : elle
  interroge aussi le statut pendant l'attente, puis reprend les paiements en
  attente à la réouverture du portefeuille.
- Le contenu du callback n'est jamais cru : il déclenche seulement une
  vérification auprès de MTN.

## 4. Vérifier

1. `GET /api/v1/payment/config` doit indiquer `mtn_momo` avec `configured: true`.
2. Faire un rechargement en bac à sable et vérifier qu'il n'est crédité qu'une fois.
3. En production, commencer par un seul paiement de 500 FCFA sur votre propre
   numéro MTN, puis rapprocher le solde et l'historique avec le portail MTN.

Le numéro débité est celui du compte passager. Un passager inscrit avec un
numéro Orange ne peut donc pas recharger avec MTN MoMo.

## Sources

- [Prise en main](https://momodeveloper.mtn.com/api-documentation/getting-started)
- [API User, API Key et méthodes](https://momodeveloper.mtn.com/api-documentation/api-description)
- [Clés de test et de production (communauté MTN)](https://momodevelopercommunity.mtn.com/how-to-59/understanding-momo-open-api-keys-sandbox-and-production-455)
- [FAQ, dont le passage en production](https://momodeveloper.mtn.com/faqs)
- [Callback](https://momodeveloper.mtn.com/api-documentation/callback)
- [Codes d'erreur et environnements](https://momodeveloper.mtn.com/api-documentation/common-error)
