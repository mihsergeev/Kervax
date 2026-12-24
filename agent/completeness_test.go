package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// listServer answers one kube list path the way the API server would; other paths are 404.
func listServer(t *testing.T, path string, status int, body string) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != path {
			http.NotFound(w, r)
			return
		}
		w.WriteHeader(status)
		fmt.Fprint(w, body)
	}))
	t.Cleanup(srv.Close)
	return srv
}

var listCases = []struct {
	name     string
	status   int
	body     string
	complete bool
}{
	{"empty", 200, `{"metadata":{},"items":[]}`, true},
	{"one", 200, `{"metadata":{},"items":[{"metadata":{"name":"nightly-report","namespace":"shop-stage"}}]}`, true},
	{"forbidden", 403, `{"kind":"Status","code":403}`, false},
	{"unavailable", 503, ``, false},
	{"missing_items", 200, `{}`, false},
	{"null_items", 200, `{"items":null}`, false},
	{"continued", 200, `{"metadata":{"continue":"next"},"items":[]}`, false},
	{"no_metadata_empty", 200, `{"items":[]}`, true},
	{"kind_list_empty", 200, `{"kind":"CronJobList","apiVersion":"batch/v1","metadata":{"resourceVersion":"1"},"items":[]}`, true},
	{"continue_with_items", 200, `{"metadata":{"continue":"abc"},"items":[{"metadata":{"name":"a","namespace":"b"}}]}`, false},
	{"remaining_count", 200, `{"metadata":{"remainingItemCount":5},"items":[]}`, true},
	{"truncated", 200, `{"items":[{"metadata":{"name":"a"`, false},
}

func TestKubeCronJobsCompleteness(t *testing.T) {
	for _, tc := range listCases {
		t.Run(tc.name, func(t *testing.T) {
			srv := listServer(t, "/apis/batch/v1/cronjobs", tc.status, tc.body)
			_, complete := kubeCronJobs(srv.Client(), &kubeConf{Server: srv.URL}, nil, time.Now(), &kubeLater{})
			if complete != tc.complete {
				t.Fatalf("complete=%v want %v", complete, tc.complete)
			}
		})
	}
}

func TestKubeJobListCompleteness(t *testing.T) {
	for _, tc := range listCases {
		t.Run(tc.name, func(t *testing.T) {
			srv := listServer(t, "/apis/batch/v1/jobs", tc.status, tc.body)
			_, complete := kubeJobList(srv.Client(), &kubeConf{Server: srv.URL})
			if complete != tc.complete {
				t.Fatalf("complete=%v want %v", complete, tc.complete)
			}
		})
	}
}

// An empty list is omitted (omitempty), so the markers must always be sent: false is the news.
func TestKubeCompletenessMarkersAreAlwaysSent(t *testing.T) {
	b, err := json.Marshal(kubeInfo{Present: true, Access: true})
	if err != nil {
		t.Fatal(err)
	}
	for _, k := range []string{`"cronjobs_complete":false`, `"jobs_complete":false`} {
		if !strings.Contains(string(b), k) {
			t.Fatalf("%s missing in %s", k, b)
		}
	}
	if strings.Contains(string(b), `"cronjobs":`) {
		t.Fatalf("empty cronjobs must stay omitted: %s", b)
	}
}

func TestBackupServerPassesStorageUnavailable(t *testing.T) {
	old := backupStatsFile
	t.Cleanup(func() { backupStatsFile = old })
	dir := t.TempDir()
	for _, tc := range []struct {
		name, helper string
		want         bool
	}{
		{"unmounted", `{"present":true,"running":false,"storage_unavailable":true,"helper_version":41,"port":64100,"data_dir":"/srv/restic","repos":[]}`, true},
		{"mounted", `{"present":true,"running":true,"helper_version":41,"port":64100,"data_dir":"/srv/restic","repos":[{"name":"web-a","valid":true,"snapshots":3}]}`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			backupStatsFile = filepath.Join(dir, tc.name+".json")
			if err := os.WriteFile(backupStatsFile, []byte(tc.helper), 0o600); err != nil {
				t.Fatal(err)
			}
			bs := collectBackupServer(nil)
			if bs == nil {
				t.Fatal("backup server not reported")
			}
			b, _ := json.Marshal(bs)
			if got := strings.Contains(string(b), `"storage_unavailable":true`); got != tc.want {
				t.Fatalf("storage_unavailable sent=%v want %v: %s", got, tc.want, b)
			}
			if tc.want && bs.Running {
				t.Fatal("unmounted storage reported as running")
			}
		})
	}
}

// Список подов обрезан: упавший сервис важнее сотен отработавших Job и давно выселенных подов
func TestKubeCapPodsKeepsBroken(t *testing.T) {
	var ps []kubePod
	for i := 0; i < 450; i++ {
		ps = append(ps, kubePod{NS: "batch", Name: fmt.Sprint("job-", i), Phase: "Succeeded", Owner: "Job"},
			kubePod{NS: "old", Name: fmt.Sprint("evicted-", i), Phase: "Failed", Reason: "Evicted"},
			kubePod{NS: "prod", Name: fmt.Sprint("web-", i), Phase: "Running", Ready: true, Restarts: 1})
	}
	ps = append(ps, kubePod{NS: "prod", Name: "api", Phase: "Running", Reason: "CrashLoopBackOff", Restarts: 9},
		kubePod{NS: "prod", Name: "stuck", Phase: "Pending"})
	got := kubeCapPods(ps, kubePodCap)
	if len(got) != kubePodCap || got[0].Name != "api" || got[1].Name != "stuck" {
		t.Errorf("%d подов, первые %q и %q", len(got), got[0].Name, got[1].Name)
	}
	if few := kubeCapPods(ps[:5], kubePodCap); len(few) != 5 {
		t.Errorf("короткий список не режем: %d", len(few))
	}
}
