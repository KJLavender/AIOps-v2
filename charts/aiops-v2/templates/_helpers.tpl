{{- define "aiops.labels" -}}
app.kubernetes.io/part-of: aiops-v2
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end }}

{{- define "aiops.image" -}}
{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
{{- end }}

{{/* Watched namespaces, comma separated. The demo's namespace is added by itself. */}}
{{- define "aiops.namespaces" -}}
{{- $ns := .Values.watchNamespaces | default list | compact }}
{{- if .Values.demo.enabled }}{{ $ns = append $ns .Values.demo.namespace }}{{ end }}
{{- if not $ns }}{{ fail "set watchNamespaces to at least one namespace" }}{{ end }}
{{- if has .Release.Namespace $ns }}{{ fail "watchNamespaces must not contain the namespace the agents run in" }}{{ end }}
{{- join "," (uniq $ns) }}
{{- end }}

{{/* {a: 1, b: 2} -> a=1,b=2 */}}
{{- define "aiops.pairs" -}}
{{- $out := list }}
{{- range $k, $v := . }}{{ $out = append $out (printf "%s=%s" $k (toString $v)) }}{{ end }}
{{- join "," $out }}
{{- end }}

{{/* Pod settings every workload shares. */}}
{{- define "aiops.podSpec" -}}
enableServiceLinks: false
{{- with .Values.imagePullSecrets }}
imagePullSecrets: {{ toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.priorityClassName }}
priorityClassName: {{ . }}
{{- end }}
{{- with .Values.nodeSelector }}
nodeSelector: {{ toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.tolerations }}
tolerations: {{ toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.affinity }}
affinity: {{ toYaml . | nindent 2 }}
{{- end }}
securityContext:
  runAsNonRoot: true
  runAsUser: 1000
  seccompProfile:
    type: RuntimeDefault
{{- end }}

{{- define "aiops.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: ["ALL"]
{{- end }}

{{/* One egress rule for a URL. Arguments: url, to (peers from the values, may be empty).
A Service's port can differ from the pod's port, and NetworkPolicy checks the pod's,
so for a Service the rule allows its namespace without naming a port. */}}
{{- define "aiops.egressTo" -}}
{{- $u := urlParse .url }}
{{- $host := regexReplaceAll ":[0-9]+$" $u.host "" | trimPrefix "[" | trimSuffix "]" }}
{{- $port := regexFind ":[0-9]+$" $u.host | trimPrefix ":" }}
{{- if not $port }}{{ $port = ternary "443" "80" (eq $u.scheme "https") }}{{ end }}
{{- if .to -}}
- to: {{ toYaml .to | nindent 4 }}
  ports:
    - {protocol: TCP, port: {{ $port }}}
{{- else if regexMatch "^[^.]+\\.[^.]+\\.svc(\\..+)?$" $host -}}
- to:
    - namespaceSelector:
        matchLabels: {kubernetes.io/metadata.name: {{ index (splitList "." $host) 1 }}}
{{- else if regexMatch "^[0-9.]+$" $host -}}
- to:
    - ipBlock: {cidr: {{ $host }}/32}
  ports:
    - {protocol: TCP, port: {{ $port }}}
{{- else -}}
- ports:
    - {protocol: TCP, port: {{ $port }}}
{{- end }}
{{- end }}

{{- define "aiops.dnsRule" -}}
- ports:
    - {protocol: UDP, port: 53}
    - {protocol: TCP, port: 53}
  to:
  {{- if .Values.networkPolicy.dnsTo }}
    {{- toYaml .Values.networkPolicy.dnsTo | nindent 4 }}
  {{- else }}
    - namespaceSelector:
        matchLabels: {kubernetes.io/metadata.name: kube-system}
      podSelector:
        matchLabels: {k8s-app: kube-dns}
  {{- end }}
{{- end }}

{{/* The API server's addresses and ports as JSON: values, else the live cluster, else private ranges. */}}
{{- define "aiops.apiServer" -}}
{{- $cidrs := .Values.networkPolicy.apiServer.cidrs | default list }}
{{- $ports := .Values.networkPolicy.apiServer.ports | default list }}
{{- if not $cidrs }}
  {{- $ips := list }}
  {{- $svc := lookup "v1" "Service" "default" "kubernetes" }}
  {{- $slice := lookup "discovery.k8s.io/v1" "EndpointSlice" "default" "kubernetes" }}
  {{- if and $svc $slice }}
    {{- $ips = concat $ips ($svc.spec.clusterIPs | default (list $svc.spec.clusterIP)) }}
    {{- range $slice.endpoints }}{{ $ips = concat $ips .addresses }}{{ end }}
    {{- if not $ports }}
      {{- range $svc.spec.ports }}{{ $ports = append $ports (int .port) }}{{ end }}
      {{- range $slice.ports }}{{ $ports = append $ports (int .port) }}{{ end }}
    {{- end }}
    {{- range uniq $ips }}{{ $cidrs = append $cidrs (printf "%s/%s" . (ternary "128" "32" (contains ":" .))) }}{{ end }}
  {{- else }}
    {{- $cidrs = list "10.0.0.0/8" "172.16.0.0/12" "192.168.0.0/16" }}
  {{- end }}
{{- end }}
{{- dict "cidrs" $cidrs "ports" (uniq ($ports | default (list 443 6443))) | toJson }}
{{- end }}
