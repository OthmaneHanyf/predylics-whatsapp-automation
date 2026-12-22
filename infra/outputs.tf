output "service_uri" {
  description = "HTTPS endpoint of the deployed Cloud Run service."
  value       = google_cloud_run_v2_service.app.uri
}

output "runtime_service_account_email" {
  description = "Service account attached to the Cloud Run revision."
  value       = google_service_account.app_runtime.email
}
