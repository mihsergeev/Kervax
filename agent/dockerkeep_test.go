package main

import (
	"net"
	"net/http"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// Сбой одного inspect не обнуляет счетчик перезапусков, policy и здоровье, но и прежние данные не вечны
func TestInspectFailureKeepsLast(t *testing.T) {
	d := t.TempDir()
	ln, err := net.Listen("unix", filepath.Join(d, "s"))
	if err != nil {
		t.Fatal(err)
	}
	var bad atomic.Bool
	var state atomic.Value
	state.Store("running")
	id := strings.Repeat("ab", 32)
	srv := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/version":
			w.Write([]byte(`{"Version":"29.0.0","ApiVersion":"1.50"}`))
		case r.URL.Path == "/containers/json":
			w.Write([]byte(`[{"Id":"` + id + `","Names":["/api"],"State":"` + state.Load().(string) + `","Status":"s"}]`))
		case bad.Load():
			w.WriteHeader(500)
		default:
			w.Write([]byte(`{"RestartCount":37,"State":{"Health":{"Status":"unhealthy"}},"HostConfig":{"RestartPolicy":{"Name":"always"}}}`))
		}
	})}
	go srv.Serve(ln)
	defer srv.Close()
	old := dockerHost
	dockerHost = filepath.Join(d, "s")
	defer func() { dockerHost = old }()
	one := func() dockerContainer { return collectDocker().Containers[0] }
	for i, b := range []bool{false, true, true, false} {
		bad.Store(b)
		if c := one(); c.Restarts != 37 || c.Policy != "always" || c.Health != "unhealthy" || c.Compose == nil {
			t.Errorf("отчет %d (сбой %v): %+v", i, b, c)
		}
	}
	// остановился, а inspect молчит: руками или упал, не узнать - так и говорим
	bad.Store(true)
	state.Store("exited")
	if c := one(); c.State != "exited" || c.Compose != nil || c.Policy != "" {
		t.Errorf("остановлен без inspect: %+v", c)
	}
	state.Store("running")
	inspected.Lock()
	k := inspected.m[id]
	k.at = time.Now().Add(-staleKeep - time.Second)
	inspected.m[id] = k
	inspected.Unlock()
	if c := one(); c.Restarts != 0 || c.Compose != nil {
		t.Errorf("прежний inspect старше %s все еще в отчете: %+v", staleKeep, c)
	}
	inspectForget(nil)
	if len(inspected.m) != 0 {
		t.Error("контейнера нет, а его inspect помним")
	}
}
