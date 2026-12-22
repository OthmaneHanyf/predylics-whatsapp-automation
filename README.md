# Test Technique — Software Engineer & Agentic AI Engineer

Monorepo Python 3.12 / FastAPI regroupant les deux exercices demandés autour de **Meta WhatsApp Cloud API**, une couche partagée minimale, un simulateur local, des tests automatisés, une image Docker, une esquisse Terraform Google Cloud et un pipeline GitHub Actions.

---

## Carte des livrables

| Livrable | Emplacement | Rôle |
| --- | --- | --- |
| Exercice 1 — Assistant « PIOLET » | `apps/piolet/` | Prise de commande matériaux (texte + notes vocales via Gemini), catalogue YAML, calculs exacts, devis versionnés, réservation atomique des stocks. |
| Exercice 2 — Routage médical PDF | `apps/medical/` | Réception de bilans PDF (zéro LLM), vérification déterministe expéditeur + registre dynamique + contenu PDF (bilan et ordonnance), anti-doublons, audit anonymisé. |
| Socle partagé | `shared/` | Client Meta Graph API (`httpx`), vérification HMAC `X-Hub-Signature-256`, challenge `GET`, normalisation E.164, extraction PDF (`pypdf`), SQLAlchemy 2.x (SQLite WAL / PostgreSQL), logs JSON masqués. |
| Configuration externe | `apps/piolet/config/catalogue.yaml`, `apps/medical/config/registry.example.yaml`, `apps/medical/config/prescriptions/` | Catalogue initial PIOLET, modèle de registre médecin et copies des ordonnances fictives (`ordonnance-P01.pdf`, `ordonnance-P02.pdf`). |
| Échantillons PDF | `fixtures/sample_pdfs/` | Copies des 4 PDF fictifs fournis (le dossier source `Test Software Engineer & Agentic AI Engineer/` reste intact). |
| Démonstration WhatsApp réelle | `docs/demo-whatsapp.png` | Capture de l'échange réel de l'Exercice 1 (voir [Démonstration WhatsApp réelle](#démonstration-whatsapp-réelle-exercice-1)). |
| Simulateur local | `scripts/simulate_whatsapp.py` | Rejoue les scénarios nominaux et d'erreur des deux exercices sans clés externes, ou envoie un webhook HTTP signé vers un serveur lancé. |
| Tests automatisés | `tests/` | 57 tests unitaires, d'intégration, de concurrence SQLite et de robustesse fail-closed. |
| Conteneurisation | `Dockerfile`, `.dockerignore` | Build multi-stage `python:3.12-slim` (utilisateur non-root, `APP_MODULE` sélectionnable entre PIOLET et Médical). |
| Infrastructure GCP (esquisse) | `infra/main.tf`, `infra/variables.tf`, `infra/outputs.tf` | Service `google_cloud_run_v2_service` lié à un compte de service dédié ; ressources complémentaires documentées en commentaires. |
| Pipeline CI/CD | `.github/workflows/ci.yml` | GitHub Actions : lint/format `ruff`, `pytest`, smoke checks simulateur, `docker build`, validation Terraform. |
| Configuration d'environnement | `.env.example` | Liste des variables d'environnement requises (aucun secret versionné). |

---

## Architecture synthétique

```text
Meta WhatsApp Cloud API (ou simulateur local)
  ├── POST /webhook (vérification X-Hub-Signature-256 sur corps brut)
  │     ├── Déduplication durable (table `inbound_events`, UNIQUE provider_message_id)
  │     ├── Réponse HTTP 200 immédiate (ignore les événements `statuses[]`)
  │     └── Exécution en tâche de fond (BackgroundTasks)
  │
  ├── Exercice 1 : apps/piolet (FastAPI)
  │     ├── Fast-path regex pour « Je valide le devis N » / « Annuler »
  │     ├── Boucle d'outils manuelle Gemini (`google-genai`, AFC désactivé, audio `audio/ogg`)
  │     ├── Calculs exacts (`Decimal` + `Fraction` + plafond) et messages français générés côté serveur
  │     └── Verrou par conversation + UPDATE conditionnel atomique sur `products.stock_qty`
  │
  └── Exercice 2 : apps/medical (FastAPI — zéro LLM)
        ├── Rechargement dynamique fail-closed du registre (`stat` + SHA-256, pas de cache périmé)
        ├── Chaîne déterministe : phone_number_id → E.164 → PDF bilan → ID patient == expéditeur
        ├── Auto-contrôle du PDF d'ordonnance avant envoi (détecte un fichier inversé sur disque)
        └── Machine d'états idempotente (`CLAIMED → UPLOADED → SENDING → SENT / DELIVERY_UNCERTAIN`)
              avec unicité sur `provider_message_id` et `(patient_id, bilan_sha256)`
```

### Garanties clés

- **Calculs et stocks (Exercice 1)** : les prix, arrondis de surface (`ceil(7 / 3) = 3` plaques, `9 m²` couverts, surplus `2 m²`), numéros de devis et décrémentations de stock ne dépendent jamais du LLM. Un seul devis `ACTIVE` par conversation est garanti par index unique partiel. Les validations concurrentes s'appuient sur SQLite en mode `WAL` + `BEGIN IMMEDIATE` et un `UPDATE ... WHERE stock_qty >= :qty` compatible PostgreSQL.
- **Dialogue maîtrisé (Exercice 1)** : une seule opération (devis, validation ou annulation) est exécutée par message, donc un devis jamais affiché au client ne peut pas être validé. Une demande portant sur plusieurs références déclenche une question au lieu d'un devis partiel, et un appel d'outil que le modèle écrirait en texte brut est rejoué sans être transmis au client.
- **Zéro erreur de destinataire et zéro doublon (Exercice 2)** : les PDF de démonstration partagent la ligne `Identifiant patient fictif / P0X` entre bilans et ordonnances, contiennent tous le chiffre `01` en en-tête et font exactement la même taille pour les deux bilans (`44 128` octets). Le parseur vérifie donc à la fois le marqueur de type (`Bilan fictif` vs `Ordonnance fictive`) et l'expression ancrée `Identifiant patient fictif / (P\d{2,})`, en entrée **et** sur l'ordonnance sortante. Tout échec (fichier corrompu, YAML invalide, numéro non inscrit, `authorized: false`, traversal de chemin, ambiguïté) échoue fermé avec une réponse neutre.
- **Reprise sans double envoi (Exercice 2)** : un envoi n'est rejoué que si l'ordonnance n'est certainement pas partie (upload échoué, refus explicite de Meta, arrêt du service avant l'envoi), et toujours avec l'ordonnance actuellement autorisée. Un envoi ambigu (timeout, connexion coupée) passe en `DELIVERY_UNCERTAIN`, n'est jamais rejoué automatiquement, et le patient est invité à contacter le cabinet.
- **Confidentialité** : les numéros de téléphone sont masqués dans les logs JSON et la table `verification_audit_logs`, accompagnés uniquement d'un condensat HMAC-SHA256.

---

## Configuration sans modifier le code source

### Exercice 1 — PIOLET
- Numéro WhatsApp configurable via `PIOLET_PHONE_NUMBER_ID` (`.env`).
- Catalogue initial modifiable dans `apps/piolet/config/catalogue.yaml` (`STD`, `HYD`, `MINI`). Il alimente la base au premier démarrage ; les références déjà présentes ne sont pas écrasées, afin de préserver le stock réel.
- Modèle Gemini configurable via `GEMINI_MODEL` (par défaut `gemini-3.5-flash-lite` : texte, audio et appels d'outils).
- Version Graph API configurable via `META_GRAPH_API_VERSION` (par défaut `v27.0`).

### Exercice 2 — Médecin
1. Copier `apps/medical/config/registry.example.yaml` vers `apps/medical/config/registry.yaml` (ignoré par git).
2. Définir `doctor_phone_number_id` (ou le surcharger via `MEDICAL_PHONE_NUMBER_ID`).
3. Déposer ou remplacer les ordonnances PDF dans `apps/medical/config/prescriptions/` et ajuster `patients` (`patient_id`, `phone`, `prescription_file`, `authorized`).

Le fichier est relu dynamiquement à chaque requête si sa date/taille/inode ou son SHA-256 change, **sans redémarrage**. En cas de syntaxe YAML invalide ou de fichier absent, le cache est vidé et le service refuse tout envoi (`CONFIG_INVALID`).

---

## Commandes testées localement

Les commandes ci-dessous ont été exécutées et validées dans cet environnement (Python `3.12.12`, `uv 0.9.24`, `docker 29.8.2`) :

```bash
# 1. Installation des dépendances
uv sync --python 3.12 --extra dev

# 2. Lint et vérification de formatage
uv run ruff check shared apps scripts tests
uv run ruff format --check shared apps scripts tests

# 3. Suite de tests automatisés (57 tests passés)
uv run pytest -v

# 4. Simulations locales complètes (sans clés Meta ni Gemini)
uv run python scripts/simulate_whatsapp.py medical
uv run python scripts/simulate_whatsapp.py piolet

# 5. Build de l'image Docker multi-stage
docker build -t predylics-whatsapp:local .

# 6. Lancement du service médical en conteneur (configuration montée, relue à chaud)
docker run --rm -p 8002:8080 --env-file .env -e APP_MODULE=apps.medical.app:app \
  -v "$PWD/apps/medical/config:/app/apps/medical/config:ro" \
  predylics-whatsapp:local

# 7. Validation Terraform sans installation locale (aucune ressource créée, aucun fichier laissé)
docker run --rm -v "$PWD/infra:/src:ro" --entrypoint sh hashicorp/terraform:1.10 -c \
  "cp -r /src /tmp/infra && cd /tmp/infra && terraform fmt -check && terraform init -backend=false && terraform validate"

# 8. Webhook HTTP signé vers un service lancé localement
uv run python scripts/simulate_whatsapp.py webhook \
  --url http://127.0.0.1:8001/webhook \
  --phone-number-id "<PIOLET_PHONE_NUMBER_ID>" \
  --from "+33600000010" \
  --secret "<META_APP_SECRET>" \
  --text "Annuler"
```

La commande 8 a été vérifiée avec un serveur local remplaçant l'API Meta : signature valide acceptée, signature invalide refusée (`401`), rejeu du même identifiant ignoré.

Scénarios vérifiés par `pytest` et le simulateur :
- **Exercice 1** : arrondis exacts (`7 / 3 → 3`, `6.0 / 3 → 2`, `4.5 / 1.5 → 3`), formatage `€` français, remplacement `Devis 2 • Remplace le devis 1`, refus d'un devis caduc/annulé/autre conversation, fast-path regex (`Je valide le devis 2`, `Je valide le devis deux`, `Annuler`), course multi-thread SQLite (`8 + 8` contre stock `12` → une seule commande confirmée, stock restant `4`), boucle d'outils Gemini simulée (texte + audio `audio/ogg; codecs=opus` normalisé en `audio/ogg` + clarification d'ambiguïté sans écraser le devis actif, opérations multiples refusées, quantité manquante ou invalide, timeout).
- **Exercice 2** : envoi nominal `P01`/`P02` avec formats `336...` et `06...`, rejeu doublon (y compris course concurrente), rejet de mismatch (`P01` envoyant `bilan-P02.pdf`), rejet d'une ordonnance téléversée à la place d'un bilan, détection d'une ordonnance inversée sur disque, révocation à chaud (`authorized: false`), YAML corrompu fail-closed, traversal de chemin `../`, numéro non inscrit, timeout d'envoi marqué `DELIVERY_UNCERTAIN` sans rejeu aveugle, reprise après refus de Meta ou arrêt du service, challenge `GET /webhook` et HMAC `X-Hub-Signature-256`.

---

### Démonstration WhatsApp réelle (Exercice 1)

Échange réalisé le 22/12/2026 depuis un vrai compte WhatsApp, avec le service PIOLET et l'API Gemini réelle : devis, question de clarification, devis remplacé, refus du devis caduc, puis commande confirmée (stock HYD passé de 12 à 7).

![Échange WhatsApp réel avec l'assistant PIOLET](docs/demo-whatsapp.png)

- **Canal** : bac à sable WhatsApp de 360dialog, qui utilise le format de messages de Meta. Un relais local, non versionné, ajoute la signature et le `phone_number_id` absents de ce bac à sable ; le code du service est celui de ce dépôt, sans modification. L'image assemble deux captures du même échange.
- **Limites** : ce bac à sable n'accepte que le texte. Les notes vocales ont été vérifiées avec l'API Gemini réelle, mais pas via WhatsApp ; l'Exercice 2 (PDF) a été vérifié par les tests et le simulateur, pas via WhatsApp.
- **Numéro configurable** : `PIOLET_PHONE_NUMBER_ID` dans `.env`. Le branchement direct sur un numéro Meta est décrit ci-dessous.

---

## Étapes proposées (non testées sans identifiants ou outils externes)

### Branchement direct sur Meta WhatsApp Cloud API

1. Créer une application **Meta Business / WhatsApp Cloud API** et récupérer :
   - `META_WHATSAPP_ACCESS_TOKEN`
   - `META_APP_SECRET`
   - `META_WEBHOOK_VERIFY_TOKEN`
   - Les `phone_number_id` (numéro PIOLET et numéro médecin)
2. Renseigner `.env` à partir de `.env.example` et créer `apps/medical/config/registry.yaml` à partir de `registry.example.yaml` avec vos numéros de test réels (autorisés dans Meta).
3. Renseigner `GEMINI_API_KEY` pour activer les appels texte et notes vocales réels sur Exercice 1.
   *(Vérifié avec l'API Gemini réelle : demandes texte, question de clarification, demande multi-références et note vocale française `audio/ogg` Opus. L'échange direct avec l'API Meta reste à faire avec des identifiants Meta.)*
4. Lancer un ou les deux services :

```bash
# Terminal 1 — Exercice 1 (PIOLET)
uv run uvicorn apps.piolet.app:app --host 0.0.0.0 --port 8001

# Terminal 2 — Exercice 2 (Médical)
uv run uvicorn apps.medical.app:app --host 0.0.0.0 --port 8002
```

5. Exposer en HTTPS via un tunnel (ex. `cloudflared tunnel --url http://localhost:8001` ou `ngrok http 8001`) et configurer l'URL `https://<tunnel>/webhook` + `META_WEBHOOK_VERIFY_TOKEN` dans le tableau de bord Meta (abonnement au champ `messages`).
6. Pour faire fonctionner les deux services en même temps avec une seule application Meta, ouvrir un second tunnel vers le port `8002` et associer cette URL au numéro du médecin (une application Meta n'a qu'une URL de webhook par défaut) :

```bash
curl -X POST "https://graph.facebook.com/v27.0/<MEDICAL_PHONE_NUMBER_ID>" \
  -H "Authorization: Bearer <META_WHATSAPP_ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"webhook_configuration": {"override_callback_uri": "https://<tunnel-medical>/webhook", "verify_token": "<META_WEBHOOK_VERIFY_TOKEN>"}}'
```

### Esquisse Terraform Google Cloud (`infra/main.tf`)

Le fichier `infra/main.tf` paramètre `project_id`, `region`, `image`, `service_name` et `app_module`. Il déclare :
- `google_service_account.app_runtime` : identité dédiée à moindre privilège.
- `google_cloud_run_v2_service.app` : service Cloud Run v2 lié à ce compte de service (`template.service_account`), avec `cpu_idle = false` pour laisser aboutir les `BackgroundTasks` après le `200 OK` et `deletion_protection = false` pour faciliter le cycle de vie d'environnement de démo.
- En commentaires, avec rôle et dépendances : Artifact Registry, Cloud SQL PostgreSQL (`DATABASE_URL`), Secret Manager (`roles/secretmanager.secretAccessor`), bucket Cloud Storage pour le registre et les ordonnances médicales, file Cloud Tasks (évolution pour mise à l'échelle multi-instances) et IAM `roles/run.invoker`.

Le format et la syntaxe ont été validés localement (commande 7 ci-dessus). Déploiement réel proposé, non exécuté :

```bash
cd infra
terraform init
terraform apply -var="project_id=<GCP_PROJECT>" -var="image=<REGION>-docker.pkg.dev/<GCP_PROJECT>/predylics-whatsapp/app:<TAG>"
```

### Pipeline CI/CD (`.github/workflows/ci.yml`)

Le workflow GitHub Actions est basé sur ce dépôt réel et a été exécuté avec succès sur GitHub (les trois jobs) :
- **Déclencheurs** : `push` sur `main`/`master` et `pull_request`.
- **Job `lint-and-test`** : `uv sync --frozen --extra dev`, `ruff check`, `ruff format --check`, `pytest -v`, puis exécution des deux scénarios de `scripts/simulate_whatsapp.py`.
- **Job `docker-build`** (`needs: [lint-and-test]`) : `docker build -t predylics-whatsapp:ci .`.
- **Job `terraform-validate`** (indépendant) : `terraform fmt -check`, `terraform init -backend=false`, `terraform validate` dans `infra/`.
- **Conditions d'arrêt** : tout échec de lint, formatage, test, simulation, build Docker ou validation Terraform fait échouer le pipeline ; `docker-build` ne démarre pas si `lint-and-test` échoue.

---

## Limites connues et évolutions possibles

- **SQLite vs PostgreSQL** : SQLite en mode `WAL` convient parfaitement à une démonstration locale mono-instance. En production multi-instances sur Cloud Run, basculer `PIOLET_DATABASE_URL` / `MEDICAL_DATABASE_URL` vers PostgreSQL avec une URL `postgresql+psycopg://...` (pilote inclus dans l'image Docker, extra `postgres` en local ; course sur les stocks et anti-doublons vérifiés sur PostgreSQL 16) et ajouter des migrations Alembic.
- **Tâches asynchrones** : `BackgroundTasks` avec `cpu_idle = false` suffit sur une instance dédiée ; pour un fort trafic horizontal, remplacer l'exécution in-process par Cloud Tasks.
- **Expiration des devis et panier multi-références** : hors périmètre minimal de l'exercice ; le modèle est extensible sans refonte majeure.
- **Latence Gemini** : un appel bloqué est interrompu après `GEMINI_TIMEOUT_SECONDS` (15 s) et rejoué une fois ; au-delà, le client reçoit un message l'invitant à réessayer.
