{{- define "helmsman-service.selectorLabels" -}}
app.kubernetes.io/name: {{ .Values.serviceName }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "helmsman-service.labels" -}}
{{ include "helmsman-service.selectorLabels" . }}
app.kubernetes.io/part-of: helmsman
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | quote }}
{{- end -}}

{{- define "helmsman-service.image" -}}
{{- $repository := required "image.repository is required" .Values.image.repository -}}
{{- if .Values.image.digest -}}
{{- printf "%s@%s" $repository .Values.image.digest -}}
{{- else -}}
{{- printf "%s:%s" $repository (required "image.tag is required" .Values.image.tag) -}}
{{- end -}}
{{- end -}}

{{- define "helmsman-service.validate" -}}
{{- $drain := int (trimSuffix "s" .Values.config.DRAIN_DELAY) -}}
{{- $shutdown := int (trimSuffix "s" .Values.config.SHUTDOWN_TIMEOUT) -}}
{{- $requiredGrace := add $drain $shutdown 5 -}}
{{- if lt (int .Values.terminationGracePeriodSeconds) (int $requiredGrace) -}}
{{- fail (printf "terminationGracePeriodSeconds must be at least %d (DRAIN_DELAY + SHUTDOWN_TIMEOUT + 5s margin)" $requiredGrace) -}}
{{- end -}}
{{- if le (int .Values.progressDeadlineSeconds) (int .Values.minReadySeconds) -}}
{{- fail "progressDeadlineSeconds must be greater than minReadySeconds" -}}
{{- end -}}
{{- if and .Values.ingress.enabled (ne .Values.serviceName "gateway") -}}
{{- fail "ingress can only be enabled for gateway" -}}
{{- end -}}
{{- if .Values.autoscaling.enabled -}}
{{- if not (has .Values.serviceName (list "gateway" "orders")) -}}
{{- fail "autoscaling can only be enabled for gateway or orders" -}}
{{- end -}}
{{- end -}}
{{- if gt (int .Values.autoscaling.minReplicas) (int .Values.autoscaling.maxReplicas) -}}
{{- fail "autoscaling.minReplicas must not exceed autoscaling.maxReplicas" -}}
{{- end -}}
{{- end -}}
