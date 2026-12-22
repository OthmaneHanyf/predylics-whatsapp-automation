terraform {
  required_version = ">= 1.10"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

# Dedicated runtime identity (least privilege — never use the default compute SA).
resource "google_service_account" "app_runtime" {
  account_id   = "${var.service_name}-sa"
  display_name = "Runtime identity for ${var.service_name}"
}

# Primary application service (Cloud Run v2) linked to its execution identity.
# cpu_idle = false ensures FastAPI BackgroundTasks finish after returning 200 OK.
# For multi-instance horizontal scaling, move async dispatch to Cloud Tasks below.
resource "google_cloud_run_v2_service" "app" {
  name                = var.service_name
  location            = var.region
  deletion_protection = false

  template {
    service_account = google_service_account.app_runtime.email

    scaling {
      min_instance_count = 0
      max_instance_count = 3
    }

    containers {
      image = var.image

      ports {
        container_port = 8080
      }

      env {
        name  = "APP_ENV"
        value = "prod"
      }

      env {
        name  = "APP_MODULE"
        value = var.app_module
      }

      resources {
        cpu_idle = false
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
      }

      # Example secret bindings (require google_secret_manager_secret_version
      # and roles/secretmanager.secretAccessor IAM member below before applying):
      # env {
      #   name = "META_APP_SECRET"
      #   value_source {
      #     secret_key_ref {
      #       secret  = google_secret_manager_secret.meta_app_secret.secret_id
      #       version = "latest"
      #     }
      #   }
      # }
    }
  }
}

# ---------------------------------------------------------------------------
# Supporting GCP resources (sketched in comments with role and dependencies)
# ---------------------------------------------------------------------------
#
# 1. Artifact Registry (role: private container registry for var.image)
#    Dependency: CI pushes built images here before Cloud Run deploys.
# resource "google_artifact_registry_repository" "containers" {
#   repository_id = "predylics-whatsapp"
#   location      = var.region
#   format        = "DOCKER"
# }
#
# 2. Cloud SQL PostgreSQL (role: shared durable DB via DATABASE_URL)
#    Dependency: required for multi-instance stock atomicity & idempotency in prod;
#    attach via Cloud Run Cloud SQL volume + roles/cloudsql.client on app_runtime.
# resource "google_sql_database_instance" "postgres" {
#   name             = "${var.service_name}-pg"
#   database_version = "POSTGRES_16"
#   region           = var.region
#   settings { tier = "db-f1-micro" }
# }
#
# 3. Secret Manager (role: META_APP_SECRET, META_WHATSAPP_ACCESS_TOKEN, GEMINI_API_KEY)
#    Dependency: grant roles/secretmanager.secretAccessor to app_runtime BEFORE
#    Cloud Run references secret_key_ref (depends_on both secret version & IAM).
# resource "google_secret_manager_secret" "meta_app_secret" {
#   secret_id = "meta-app-secret"
#   replication { auto {} }
# }
# resource "google_project_iam_member" "runtime_secret_accessor" {
#   project = var.project_id
#   role    = "roles/secretmanager.secretAccessor"
#   member  = "serviceAccount:${google_service_account.app_runtime.email}"
# }
#
# 4. Cloud Storage Bucket (role: external medical registry.yaml & prescription PDFs)
#    Dependency: allows zero-redeploy updates of doctor config and PDFs;
#    grant roles/storage.objectViewer on the bucket to apps/medical's SA only.
# resource "google_storage_bucket" "medical_config" {
#   name                        = "${var.project_id}-medical-config"
#   location                    = var.region
#   uniform_bucket_level_access = true
#   public_access_prevention    = "enforced"
# }
#
# 5. Cloud Tasks (role: durable webhook worker queue for horizontal scale-out)
#    Dependency: optional upgrade replacing in-process BackgroundTasks when
#    scaling beyond single-instance Cloud Run (roles/cloudtasks.enqueuer).
# resource "google_cloud_tasks_queue" "webhook_jobs" {
#   name     = "whatsapp-webhook-jobs"
#   location = var.region
# }
#
# 6. Public webhook invoker IAM (role: lets Meta Cloud API reach /webhook;
#    authentication is enforced in-app via X-Hub-Signature-256 HMAC-SHA256).
# resource "google_cloud_run_v2_service_iam_member" "public_webhook" {
#   name     = google_cloud_run_v2_service.app.name
#   location = google_cloud_run_v2_service.app.location
#   role     = "roles/run.invoker"
#   member   = "allUsers"
# }
