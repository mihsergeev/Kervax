package main

import (
	"compress/gzip"
	"encoding/json"
	"io"
	"math/rand"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// Принят отчет или нет, решает ответ панели: чужая страница с кодом 200 и обрыв - нет, ответ любой
// версии панели, хоть с незнакомыми полями, - да
func TestReportReply(t *testing.T) {
	const old = `{"interval":15,"checks":[],"update":null,"docker_commands":[],"kube_commands":[],"backup_commands":[]}` // 1.0.0
	for body, ok := range map[string]bool{
		"": false, "<html>ok</html>": false, `{"interval":15,"docker_com`: false, `[]`: false, `"ok"`: false,
		"null": true, "{}": true, old: true,
		`{"interval":20,"новое":{"a":[1]},"site_probes":[],"want_pkgs":false,"links":[]}`: true,
		`{"interval":"15","want_pkgs":true}`:                                              true, // тип поля сменился
	} {
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.Write([]byte(body)) }))
		c, err := send(s.URL, "t", report{})
		if (err == nil) != ok {
			t.Errorf("ответ %q: %v", body, err)
		}
		if strings.Contains(body, `"want_pkgs":true`) && !c.WantPkgs {
			t.Errorf("%q: остальные поля потеряны", body)
		}
		s.Close()
	}
}

// Ответы на команды и повторная проверка уходят сжатыми, но не больше того, что примет панель
func TestResultCompression(t *testing.T) {
	var enc, path string
	var size int
	var out struct{ Output string }
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		enc, path = r.Header.Get("Content-Encoding"), r.URL.Path
		b, _ := io.ReadAll(r.Body)
		size = len(b)
		var body io.Reader = strings.NewReader(string(b))
		if enc == "gzip" {
			zr, err := gzip.NewReader(body)
			if err != nil {
				t.Error(err)
				return
			}
			body = zr
		}
		if err := json.NewDecoder(body).Decode(&out); err != nil {
			t.Error(err)
		}
	}))
	defer s.Close()
	rnd := make([]byte, 5<<20)
	r := rand.New(rand.NewSource(1))
	for i := range rnd {
		rnd[i] = byte('0' + r.Intn(60))
	}
	line := "2026-12-24T00:00:00Z INFO request served\n"
	for _, c := range []struct {
		name, text string
		gz         bool
	}{
		{"короткий", "OK", false},
		{"обычный лог", strings.Repeat(line, 2000), true},
		{"распакованный больше предела панели", strings.Repeat(line, 9<<20/len(line)), false},
		{"сжатый больше предела панели", string(rnd), false},
	} {
		for what, post := range map[string]func(string, string, int, bool, string){
			"docker-result": postDockerResult, "kube-result": postKubeResult, "backup-result": postBackupResult} {
			enc, path, size, out.Output = "", "", 0, ""
			post(s.URL+"/", "t", 1, true, c.text)
			if path != "/api/agent/"+what || out.Output != c.text || (enc == "gzip") != c.gz || c.gz && size > gzipMaxBody {
				t.Errorf("%s, %s: путь %q, сжатие %q, %d байт, текст дошел: %v", what, c.name, path, enc, size, out.Output == c.text)
			}
		}
	}
}

// Контейнер останавливается дольше, чем мы ждем: человеку - что происходит, а не "Client.Timeout exceeded"
func TestDockerStopSlow(t *testing.T) {
	if dockerActWait <= 45*time.Second || dockerActWait >= 90*time.Second {
		t.Errorf("ждем %s: меньше срока остановки базы или дольше, чем ждет панель", dockerActWait)
	}
	ln, err := net.Listen("unix", filepath.Join(t.TempDir(), "s"))
	if err != nil {
		t.Fatal(err)
	}
	srv := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		time.Sleep(2 * time.Second)
		w.WriteHeader(204)
	})}
	go srv.Serve(ln)
	defer srv.Close()
	useDocker(t, ln.Addr().String())
	oldWait := dockerActWait
	defer func() { dockerActWait = oldWait }()
	var got struct {
		OK     bool
		Output string
	}
	panel := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { json.NewDecoder(r.Body).Decode(&got) }))
	defer panel.Close()
	stop := func() { runDockerCommand(panel.URL, "t", dockerCommand{ID: 1, Container: "db", Action: "stop"}) }
	dockerActWait = 20 * time.Second
	if stop(); !got.OK || got.Output != "OK" {
		t.Errorf("дождались: %+v", got)
	}
	dockerActWait = time.Second
	if stop(); got.OK || !strings.Contains(got.Output, "еще останавливается") {
		t.Errorf("не дождались: %+v", got)
	}
}

func TestConfigReplyLimit(t *testing.T) {
	if _, err := readConfigReply(strings.NewReader(`{"x":"` + strings.Repeat("a", configReplyMax) + `"}`)); err == nil {
		t.Error("ответ без предела")
	}
}
