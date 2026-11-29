variable "prefijo" {
  type = string
}

variable "workflow" {
  description = "Nombre del workflow del pipeline."
  type        = string
}

variable "canal" {
  description = "Nombre del canal de correo, creado a mano en el proyecto."
  type        = string
  default     = "Correo"
}
