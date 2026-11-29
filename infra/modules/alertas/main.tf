# Alerta de Cloud Monitoring del pipeline. El canal de correo se crea a mano en cada
# proyecto (así la dirección no queda en el repo) y aquí solo se busca por su nombre.

data "google_monitoring_notification_channel" "correo" {
  display_name = var.canal
  type         = "email"
}

# Una ejecución del workflow que termina en FAILED: el pipeline diario no publicó.
resource "google_monitoring_alert_policy" "pipeline_fallido" {
  display_name          = "${var.prefijo}-alerta-pipeline-fallido"
  combiner              = "OR"
  severity              = "ERROR"
  notification_channels = [data.google_monitoring_notification_channel.correo.name]

  conditions {
    display_name = "Workflow - Ejecución fallida"

    condition_threshold {
      filter          = "resource.type = \"workflows.googleapis.com/Workflow\" AND resource.labels.workflow_id = \"${var.workflow}\" AND metric.type = \"workflows.googleapis.com/finished_execution_count\" AND metric.labels.status = \"FAILED\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"

      trigger {
        count = 1
      }

      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }

  # La API exige contenido y tipo juntos: una documentación con solo el asunto falla al crear.
  documentation {
    subject   = "ALERTA - Fallo en pipeline Glamour DataOps"
    mime_type = "text/markdown"
    content   = "Una ejecución del workflow ${var.workflow} terminó en FAILED: el pipeline no publicó datos nuevos y el modelo dimensional conserva la última versión válida.\n\nRevisar la ejecución en Cloud Workflows y los logs del Job que falló (extracción o calidad)."
  }

  alert_strategy {
    notification_prompts = ["OPENED"]
  }
}
