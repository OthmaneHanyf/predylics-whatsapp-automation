variable "project_id" {
  description = "Google Cloud project ID hosting the WhatsApp services."
  type        = string
}

variable "region" {
  description = "Google Cloud deployment region (e.g., europe-west1)."
  type        = string
  default     = "europe-west1"
}

variable "image" {
  description = "Container image URI stored in Artifact Registry."
  type        = string
}

variable "service_name" {
  description = "Cloud Run service name."
  type        = string
  default     = "predylics-piolet"
}

variable "app_module" {
  description = "ASGI entrypoint module (apps.piolet.app:app or apps.medical.app:app)."
  type        = string
  default     = "apps.piolet.app:app"
}
