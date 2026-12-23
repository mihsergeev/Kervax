package main

import (
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// Версию из метки образа и дату сборки агент отдает у всех контейнеров (до 2.35 - только у прокси),
// версии из окружения - только из imageVerKeys. Список образов спрашивается раз в полчаса, и отказ
// старого прокси агента (403) тоже помнится.
func TestProxyImageVersionAndBuildDate(t *testing.T) {
	imageList.at = time.Time{}
	lists := 0
	deny := false
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/containers/edge/json":
			w.Write([]byte(`{"State":{},"Config":{"Labels":{"org.opencontainers.image.version":"v2.5.5","traefik.enable":"true"}}}`))
		case "/containers/app/json":
			w.Write([]byte(`{"State":{},"Config":{"Labels":{"org.opencontainers.image.version":"1.2.3"},` +
				`"Env":["PATH=/usr/local/bin","PHP_VERSION=7.4.33","DB_PASSWORD=s3cret","NODE_VERSION=$(id)","APP_SECRET=x"]}}`))
		case "/images/json":
			lists++
			if deny {
				http.Error(w, "forbidden", http.StatusForbidden)
				return
			}
			w.Write([]byte(`[{"Id":"sha256:old","Created":1638316800},{"Id":"sha256:app","Created":1790000000}]`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()
	base, _ := url.Parse(srv.URL)
	cl := &http.Client{Transport: dockerRT{base}}

	edge := dockerContainer{Name: "edge", Image: "traefik:latest", State: "running", imageID: "sha256:old"}
	app := dockerContainer{Name: "app", Image: "myapp:1.2.3", State: "running", imageID: "sha256:app"}
	dockerInspect(cl, "edge", &edge)
	dockerInspect(cl, "app", &app)
	cs := []dockerContainer{edge, app}
	now := time.Now()
	imageBuildDates(cl, cs, now)
	if cs[0].ImgVer != "v2.5.5" || cs[0].ImgCreated != 1638316800 {
		t.Fatalf("edge proxy: %+v", cs[0])
	}
	if cs[1].ImgVer != "1.2.3" || cs[1].ImgCreated != 1790000000 || len(cs[1].Ver) != 1 || cs[1].Ver["PHP_VERSION"] != "7.4.33" {
		t.Fatalf("app: %+v", cs[1])
	}
	// пароли из окружения в отчет не попадают
	b, _ := json.Marshal(cs[1])
	if strings.Contains(string(b), "s3cret") || strings.Contains(string(b), "PATH") || strings.Contains(string(b), "id)") {
		t.Fatalf("app json: %s", b)
	}
	// второй отчет в пределах получаса - без нового запроса списка
	imageBuildDates(cl, cs, now.Add(10*time.Minute))
	if lists != 1 {
		t.Fatalf("image list asked %d times", lists)
	}
	// старый прокси отвечает 403: даты нет, отказ помним до следующего окна
	deny = true
	imageBuildDates(cl, cs, now.Add(imageListTTL))
	imageBuildDates(cl, cs, now.Add(imageListTTL+time.Minute))
	if lists != 2 || cs[0].ImgCreated != 0 {
		t.Fatalf("after 403: lists=%d edge=%+v", lists, cs[0])
	}
	// без контейнеров список не нужен вовсе
	imageList.at = time.Time{}
	imageBuildDates(cl, nil, now)
	if lists != 2 {
		t.Fatalf("image list asked without containers")
	}
}

// Отчет и повторная проверка алерта собирают docker одновременно и делят список образов
func TestImageBuildDatesConcurrent(t *testing.T) {
	d := t.TempDir()
	ln, err := net.Listen("unix", filepath.Join(d, "s"))
	if err != nil {
		t.Fatal(err)
	}
	var sb strings.Builder
	sb.WriteString(`[{"Id":"img","Created":77}`)
	for i := 0; i < 500; i++ {
		fmt.Fprintf(&sb, `,{"Id":"i%d","Created":1}`, i)
	}
	sb.WriteString("]")
	srv := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.Write([]byte(sb.String())) })}
	go srv.Serve(ln)
	defer srv.Close()
	old := dockerHost
	dockerHost = filepath.Join(d, "s")
	defer func() { dockerHost = old }()
	for i := 0; i < 20; i++ {
		imageList.at = time.Time{}
		cs := [2][]dockerContainer{{{imageID: "img"}}, {{imageID: "img"}}}
		var wg sync.WaitGroup
		for k := range cs {
			wg.Add(1)
			go func(c []dockerContainer) {
				defer wg.Done()
				imageBuildDates(dockerHTTP(3*time.Second), c, time.Now())
			}(cs[k])
		}
		wg.Wait()
		if cs[0][0].ImgCreated != 77 || cs[1][0].ImgCreated != 77 {
			t.Fatalf("прогон %d: дата образа потеряна: %d и %d", i, cs[0][0].ImgCreated, cs[1][0].ImgCreated)
		}
	}
}
