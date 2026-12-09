{{- define "drakehouse.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{/* Selector labels; call with (list $ "component"). */}}
{{- define "drakehouse.selectorLabels" -}}
app.kubernetes.io/name: {{ (index . 0).Chart.Name }}
app.kubernetes.io/instance: {{ (index . 0).Release.Name }}
app.kubernetes.io/component: {{ index . 1 }}
{{- end -}}

{{- define "drakehouse.labels" -}}
{{ include "drakehouse.selectorLabels" . }}
app.kubernetes.io/managed-by: {{ (index . 0).Release.Service }}
helm.sh/chart: {{ printf "%s-%s" (index . 0).Chart.Name (index . 0).Chart.Version }}
{{- end -}}

{{/* The PostgreSQL server itself: backups, restores and PgBouncer connect here. */}}
{{- define "drakehouse.pgServerHost" -}}
{{- if .Values.postgresql.enabled -}}
{{ include "drakehouse.fullname" . }}-postgresql
{{- else -}}
{{ required "postgresql.host is required: point the chart at your PostgreSQL, or install with -f values-trial.yaml for a bundled one" .Values.postgresql.host }}
{{- end -}}
{{- end -}}

{{/* Where the catalog's users connect: PgBouncer when it is on, else the server. */}}
{{- define "drakehouse.pgHost" -}}
{{- if .Values.pgbouncer.enabled -}}
{{ include "drakehouse.fullname" . }}-pgbouncer
{{- else -}}
{{ include "drakehouse.pgServerHost" . }}
{{- end -}}
{{- end -}}

{{- define "drakehouse.pgPort" -}}
{{ ternary 6432 .Values.postgresql.port .Values.pgbouncer.enabled }}
{{- end -}}

{{- define "drakehouse.s3Endpoint" -}}
{{- if .Values.s3.enabled -}}
{{ include "drakehouse.fullname" . }}-s3:9000
{{- else -}}
{{ required "s3.endpoint is required: point the chart at your bucket's endpoint, or install with -f values-trial.yaml for a bundled one" .Values.s3.endpoint }}
{{- end -}}
{{- end -}}

{{/* libpq DSN for the catalog database, through PgBouncer when it is on. */}}
{{- define "drakehouse.pgDsn" -}}
dbname={{ .Values.postgresql.database }} host={{ include "drakehouse.pgHost" . }} port={{ include "drakehouse.pgPort" . }} user={{ .Values.postgresql.user }} password=$(PG_PASSWORD)
{{- end -}}

{{- define "drakehouse.secretName" -}}
{{ include "drakehouse.fullname" . }}-secrets
{{- end -}}

{{/* Env var source from the chart Secret; call with (list $ "key"). */}}
{{- define "drakehouse.secretEnv" -}}
valueFrom:
  secretKeyRef:
    name: {{ include "drakehouse.secretName" (index . 0) }}
    key: {{ index . 1 }}
{{- end -}}

{{- define "drakehouse.securityContext" -}}
allowPrivilegeEscalation: false
capabilities:
  drop: [ALL]
{{- end -}}

{{- define "drakehouse.quackService" -}}
{{ include "drakehouse.fullname" . }}-quack
{{- end -}}

{{/* DNS domain of the Quack pods. Namespaced, since curl refuses a certificate wildcard with a single dot. */}}
{{- define "drakehouse.quackDomain" -}}
{{ include "drakehouse.quackService" . }}.{{ .Release.Namespace }}.svc
{{- end -}}

{{/* The first Quack pod's DNS name, which the gateway attaches to. */}}
{{- define "drakehouse.quackHost" -}}
{{ include "drakehouse.quackService" . }}-0.{{ include "drakehouse.quackDomain" . }}
{{- end -}}

{{- define "drakehouse.quackTlsSecret" -}}
{{ .Values.quack.tls.existingSecret | default (printf "%s-quack-tls" (include "drakehouse.fullname" .)) }}
{{- end -}}

{{/* Env vars that attach the lake (catalog in PostgreSQL, data in S3), as Compose sets them. */}}
{{- define "drakehouse.lakeEnv" -}}
- name: PG_PASSWORD
  {{- include "drakehouse.secretEnv" (list . "pg-password") | nindent 2 }}
# shortcut: the password is spliced into a libpq DSN, so it must not contain spaces
# or quotes (generated ones never do); quote it in the consumers if external ones need it.
- name: PG_DSN
  value: {{ include "drakehouse.pgDsn" . | quote }}
- name: S3_ENDPOINT
  value: {{ include "drakehouse.s3Endpoint" . | quote }}
- name: S3_ACCESS_KEY
  {{- include "drakehouse.secretEnv" (list . "s3-access-key") | nindent 2 }}
- name: S3_SECRET_KEY
  {{- include "drakehouse.secretEnv" (list . "s3-secret-key") | nindent 2 }}
- name: LAKE_BUCKET
  value: {{ .Values.s3.bucket | quote }}
{{- end -}}

{{/* Init container that waits for the catalog, so a pod doesn't crash-loop into a long back-off. */}}
{{- define "drakehouse.waitForPostgresql" -}}
- name: wait-for-postgresql
  image: {{ .Values.postgresql.image }}
  securityContext:
    {{- include "drakehouse.securityContext" . | nindent 4 }}
  command: [sh, -c, 'until pg_isready -h "{{ include "drakehouse.pgHost" . }}" -p "{{ include "drakehouse.pgPort" . }}" -U "{{ .Values.postgresql.user }}"; do sleep 2; done']
  resources:
    requests: {cpu: 10m, memory: 16Mi}
    limits: {memory: 64Mi}
{{- end -}}

{{- define "drakehouse.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{/* libpq env vars for psql, pg_dump and pg_restore against the catalog database, straight to the
server: pg_dump and pg_restore need a session of their own, which transaction pooling doesn't give. */}}
{{- define "drakehouse.pgClientEnv" -}}
- name: PGHOST
  value: {{ include "drakehouse.pgServerHost" . | quote }}
- name: PGPORT
  value: {{ .Values.postgresql.port | quote }}
- name: PGDATABASE
  value: {{ .Values.postgresql.database | quote }}
- name: PGUSER
  value: {{ .Values.postgresql.user | quote }}
- name: PGPASSWORD
  {{- include "drakehouse.secretEnv" (list . "pg-password") | nindent 2 }}
{{- end -}}

{{- define "drakehouse.edgeTlsSecret" -}}
{{ .Values.edge.tls.existingSecret | default (printf "%s-edge-tls" (include "drakehouse.fullname" .)) }}
{{- end -}}

{{/* AWS CLI env vars for the lake bucket. */}}
{{- define "drakehouse.awsEnv" -}}
- name: AWS_ACCESS_KEY_ID
  {{- include "drakehouse.secretEnv" (list . "s3-access-key") | nindent 2 }}
- name: AWS_SECRET_ACCESS_KEY
  {{- include "drakehouse.secretEnv" (list . "s3-secret-key") | nindent 2 }}
- name: AWS_DEFAULT_REGION
  value: us-east-1
- name: AWS_ENDPOINT_URL
  value: http://{{ include "drakehouse.s3Endpoint" . }}
- name: HOME
  value: /tmp
- name: LAKE_BUCKET
  value: {{ .Values.s3.bucket | quote }}
{{- end -}}

{{/* Labels of one pool's Quack servers or gateways; call with (list $ "component" "pool"). */}}
{{- define "drakehouse.poolSelectorLabels" -}}
{{ include "drakehouse.selectorLabels" (list (index . 0) (index . 1)) }}
drakehouse.io/pool: {{ index . 2 }}
{{- end -}}

{{/* Server pools: the default one from quack.replicas, then quack.pools. Each entry gets
quack/gateway: the names of its StatefulSets. Parse with fromYamlArray. */}}
{{- define "drakehouse.pools" -}}
{{- $full := include "drakehouse.fullname" . -}}
{{- $pools := list (dict "name" "default" "replicas" .Values.quack.replicas "quack" (printf "%s-quack" $full) "gateway" (printf "%s-gateway" $full)) -}}
{{- range .Values.quack.pools -}}
{{- if or (not (regexMatch "^[a-z0-9]([-a-z0-9]{0,18}[a-z0-9])?$" (toString .name))) (has .name (list "default" "pods")) -}}
{{- fail (printf "quack.pools: %q is not a pool name: use up to 20 lower-case letters, digits and dashes, not default or pods" (toString .name)) -}}
{{- end -}}
{{- $pools = append $pools (merge (dict "quack" (printf "%s-quack-%s" $full .name) "gateway" (printf "%s-gateway-%s" $full .name)) .) -}}
{{- end -}}
{{- toYaml $pools -}}
{{- end -}}

{{/* A NetworkPolicy peer: the release's pods of one component; call with (list $ "component"). */}}
{{- define "drakehouse.peer" -}}
- podSelector:
    matchLabels:
      {{- include "drakehouse.selectorLabels" . | nindent 6 }}
{{- end -}}

{{/* Egress rules (list items) for DNS, the catalog and the bucket. */}}
{{- define "drakehouse.egressDns" -}}
- ports:
    - {port: 53, protocol: UDP}
    - {port: 53, protocol: TCP}
{{- end -}}

{{/* The PostgreSQL server itself, bundled or external. */}}
{{- define "drakehouse.egressPgServer" -}}
{{- if .Values.postgresql.enabled }}
- to:
    {{- include "drakehouse.peer" (list . "postgresql") | nindent 4 }}
  ports: [{port: {{ .Values.postgresql.port }}}]
{{- else }}
- ports: [{port: {{ .Values.postgresql.port }}}]
  {{- with .Values.networkPolicy.postgresql.to }}
  to:
    {{- toYaml . | nindent 4 }}
  {{- end }}
{{- end }}
{{- end -}}

{{/* Where the catalog's users connect: PgBouncer when it is on, else the server. */}}
{{- define "drakehouse.egressPg" -}}
{{- if .Values.pgbouncer.enabled }}
- to:
    {{- include "drakehouse.peer" (list . "pgbouncer") | nindent 4 }}
  ports: [{port: 6432}]
{{- else }}
{{- include "drakehouse.egressPgServer" . }}
{{- end }}
{{- end -}}

{{- define "drakehouse.egressS3" -}}
{{- if .Values.s3.enabled }}
- to:
    {{- include "drakehouse.peer" (list . "s3") | nindent 4 }}
  ports: [{port: 9000}]
{{- else }}
- ports: [{port: {{ include "drakehouse.s3Endpoint" . | splitList ":" | last | int | default 80 }}}]
  {{- with .Values.networkPolicy.s3.to }}
  to:
    {{- toYaml . | nindent 4 }}
  {{- end }}
{{- end }}
{{- end -}}

{{/* Head of one component's NetworkPolicy; call with (list $ "component"). */}}
{{- define "drakehouse.npMeta" -}}
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: {{ include "drakehouse.fullname" (index . 0) }}-{{ index . 1 }}
  labels:
    {{- include "drakehouse.labels" . | nindent 4 }}
spec:
  podSelector:
    matchLabels:
      {{- include "drakehouse.selectorLabels" . | nindent 6 }}
{{- end -}}

{{/* networkPolicy.extraFrom peers for one component, as from-list items; call with (list $ "component"). */}}
{{- define "drakehouse.npExtraFrom" -}}
{{- range index (index . 0).Values.networkPolicy.extraFrom (index . 1) | default list }}
        - {{ toYaml . | nindent 10 | trim }}
{{- end }}
{{- end -}}
