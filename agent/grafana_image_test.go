package main

import "testing"

func TestGrafanaImagesSentForKubernetesAudit(t *testing.T) {
	for _, tc := range []struct {
		image string
		want  bool
	}{
		{"grafana/grafana:11.2.0", true},
		{"docker.io/grafana/grafana", true},
		{"grafana/grafana-oss:10.4.1", true},
		{"grafana/grafana-enterprise:11.0.0-ubuntu", true},
		{"bitnami/grafana:11", true},
		{"registry.example:5000/mirror/grafana/grafana@sha256:abcdef", true},
		{"grafana/loki:3.4", false},
		{"grafana/promtail:3.4", false},
		{"grafana/alloy:v1.8", false},
		{"grafana/tempo:2.7", false},
		{"grafana/agent:v0.44", false},
		{"grafana/mimir:2.15", false},
		{"grafana/k6:latest", false},
		{"grafana/grafana-image-renderer:3.12", false},
		{"kiwigrid/k8s-sidecar:1.30", false},
		{"myapp/grafana-dashboards:1", false},
	} {
		if got := dbImageLike(tc.image); got != tc.want {
			t.Errorf("dbImageLike(%q) = %v, want %v", tc.image, got, tc.want)
		}
	}
}
