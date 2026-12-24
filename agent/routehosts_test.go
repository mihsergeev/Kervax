package main

import (
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
)

const syntheticHTTPRoutes = `{"items": [
 {"metadata": {"namespace": "shop-prod"},
  "spec": {"hostnames": ["shop.example.test", "WWW.shop.example.test"],
   "rules": [
    {"backendRefs": [{"name": "web", "port": 80}, {"name": "web-canary", "port": 80, "weight": 10}]},
    {"backendRefs": [{"kind": "Service", "name": "api", "namespace": "shop-api", "port": 8080}]},
    {"filters": [{"type": "RequestRedirect"}]},
    {"backendRefs": [{"group": "example.test", "kind": "Bucket", "name": "static"}]}]}},
 {"metadata": {"namespace": "shop-prod"},
  "spec": {"hostnames": ["admin.example.test"],
   "rules": [{"backendRefs": [{"group": "", "kind": "Service", "name": "web"}]}]}},
 {"metadata": {"namespace": "shop-dash-prod"},
  "spec": {"rules": [{"backendRefs": [{"name": "dash-web"}]}]}}
]}`

const syntheticIngresses = `{"items": [
 {"metadata": {"namespace": "blog-prod"},
  "spec": {"defaultBackend": {"service": {"name": "blog-default", "port": {"number": 80}}},
   "rules": [
    {"host": "blog.example.test", "http": {"paths": [
      {"path": "/", "backend": {"service": {"name": "blog", "port": {"number": 80}}}},
      {"path": "/media", "backend": {"resource": {"kind": "StorageBucket", "name": "media"}}}]}},
    {"host": "old-blog.example.test"}]}},
 {"metadata": {"namespace": "shop-prod"},
  "spec": {"rules": [{"host": "shop.example.test", "http": {"paths": [
    {"path": "/", "backend": {"service": {"name": "web", "port": {"name": "http"}}}}]}}]}}
]}`

func routeSetOf(kv map[string][]string) routeSet {
	m := routeSet{}
	for k, hs := range kv {
		ns, svc, _ := strings.Cut(k, "/")
		for _, h := range hs {
			m.add(ns, svc, h)
		}
	}
	return m
}

func TestHTTPRouteHostsByBackendService(t *testing.T) {
	var d kubeHTTPRouteList
	if err := json.Unmarshal([]byte(syntheticHTTPRoutes), &d); err != nil {
		t.Fatal(err)
	}
	hosts, routes := parseHTTPRouteHosts(&d)
	// the flat host list for web_services is unchanged: every hostname as before
	if want := []string{"shop.example.test", "WWW.shop.example.test", "admin.example.test"}; !reflect.DeepEqual(hosts, want) {
		t.Fatalf("hosts = %v, want %v", hosts, want)
	}
	want := map[string]kubeRouteHosts{
		"shop-prod/web":        {H: []string{"admin.example.test", "shop.example.test", "www.shop.example.test"}, N: 3},
		"shop-prod/web-canary": {H: []string{"shop.example.test", "www.shop.example.test"}, N: 2},
		// backendRef namespace wins over the route namespace
		"shop-api/api": {H: []string{"shop.example.test", "www.shop.example.test"}, N: 2},
		// a route without hostnames catches every host of the gateway: the service is known, its sites are not
		"shop-dash-prod/dash-web": {H: []string{}, N: 0},
	}
	if got := routeHostsFinal(routes); !reflect.DeepEqual(got, want) {
		t.Fatalf("routes = %v, want %v", got, want)
	}
}

func TestIngressHostsByBackendService(t *testing.T) {
	var d kubeIngressList
	if err := json.Unmarshal([]byte(syntheticIngresses), &d); err != nil {
		t.Fatal(err)
	}
	hosts, routes := parseIngressHosts(&d)
	if want := []string{"blog.example.test", "old-blog.example.test", "shop.example.test"}; !reflect.DeepEqual(hosts, want) {
		t.Fatalf("hosts = %v, want %v", hosts, want)
	}
	want := map[string]kubeRouteHosts{
		"blog-prod/blog": {H: []string{"blog.example.test"}, N: 1},
		// the default backend takes every host of its Ingress: paths that match nothing go there
		"blog-prod/blog-default": {H: []string{"blog.example.test", "old-blog.example.test"}, N: 2},
		"shop-prod/web":          {H: []string{"shop.example.test"}, N: 1},
	}
	if got := routeHostsFinal(routes); !reflect.DeepEqual(got, want) {
		t.Fatalf("routes = %v, want %v", got, want)
	}
}

// A catch-all route marks its service with an empty key: without it the only other service of
// the namespace would look like the only routed one, and the panel would name its sites.
func TestCatchAllRoutesMarkTheirService(t *testing.T) {
	var ing kubeIngressList
	if err := json.Unmarshal([]byte(`{"items": [
	 {"metadata": {"namespace": "shop-prod"},
	  "spec": {"rules": [{"http": {"paths": [{"path": "/", "backend": {"service": {"name": "web"}}}]}}]}},
	 {"metadata": {"namespace": "shop-prod"},
	  "spec": {"rules": [{"host": "api.example.test", "http": {"paths": [{"backend": {"service": {"name": "api"}}}]}}]}},
	 {"metadata": {"namespace": "blog-prod"},
	  "spec": {"defaultBackend": {"service": {"name": "blog"}}}}]}`), &ing); err != nil {
		t.Fatal(err)
	}
	var hr kubeHTTPRouteList
	if err := json.Unmarshal([]byte(`{"items": [
	 {"metadata": {"namespace": "dash-prod"}, "spec": {"rules": [{"backendRefs": [{"name": "dash-web"}]}]}},
	 {"metadata": {"namespace": "dash-prod"}, "spec": {"hostnames": [""], "rules": [{"backendRefs": [{"name": "dash-old"}]}]}}]}`), &hr); err != nil {
		t.Fatal(err)
	}
	ingHosts, ingRoutes := parseIngressHosts(&ing)
	gwHosts, gwRoutes := parseHTTPRouteHosts(&hr)
	if !reflect.DeepEqual(ingHosts, []string{"api.example.test"}) || gwHosts != nil {
		t.Fatalf("flat hosts changed: %v %v", ingHosts, gwHosts)
	}
	got := routeHostsFinal(ingRoutes, gwRoutes)
	want := map[string]kubeRouteHosts{
		"shop-prod/web":      {H: []string{}, N: 0},
		"shop-prod/api":      {H: []string{"api.example.test"}, N: 1},
		"blog-prod/blog":     {H: []string{}, N: 0},
		"dash-prod/dash-web": {H: []string{}, N: 0},
		"dash-prod/dash-old": {H: []string{}, N: 0},
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("route_hosts = %v, want %v", got, want)
	}
	b, _ := json.Marshal(map[string]kubeRouteHosts{"shop-prod/web": got["shop-prod/web"]})
	if string(b) != `{"shop-prod/web":{"h":[],"n":0}}` {
		t.Fatalf("an empty key must stay a list: %s", b)
	}
	// empty keys count against the cap like any other
	m := routeSet{}
	for i := 0; i < routeHostsMaxKeys; i++ {
		m.add("a-big", fmt.Sprintf("svc-%03d", i), "")
	}
	m.add("b-next", "web", "b.example.test")
	if got := routeHostsFinal(m); len(got) != routeHostsMaxKeys || got["a-big/svc-000"].N != 0 {
		t.Fatalf("empty keys over the cap: %d keys", len(got))
	} else if _, ok := got["b-next/web"]; ok {
		t.Fatal("a namespace past the cap is kept")
	}
}

func TestRouteHostsCountAndShownHosts(t *testing.T) {
	m := routeSet{}
	for i := 25; i > 0; i-- {
		m.add("shop-prod", "web", fmt.Sprintf("h%02d.example.test", i))
	}
	m.add("", "web", "x.example.test")
	m.add("shop-prod", "", "x.example.test")
	m.add("shop-prod", "web", " ")
	m.add("shop-prod", "web", strings.Repeat("a", 250)+".test")
	got := routeHostsFinal(m)
	want := map[string]kubeRouteHosts{
		"shop-prod/web": {H: []string{"h01.example.test", "h02.example.test", "h03.example.test"}, N: 25},
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("route_hosts = %v, want %v", got, want)
	}
	b, _ := json.Marshal(got)
	if string(b) != `{"shop-prod/web":{"h":["h01.example.test","h02.example.test","h03.example.test"],"n":25}}` {
		t.Fatalf("JSON = %s", b)
	}
	if routeHostsFinal(routeSet{}) != nil || routeHostsFinal(nil, nil) != nil {
		t.Fatal("no routes must give nil (omitted from the report)")
	}
}

func TestRouteHostsCapDropsWholeNamespaces(t *testing.T) {
	m := routeSet{}
	// "a-big" alone takes all but 5 keys; "b-split" with 10 keys does not fit and goes whole,
	// "c-small" with 2 keys still fits after it
	for i := 0; i < routeHostsMaxKeys-5; i++ {
		m.add("a-big", fmt.Sprintf("svc-%03d", i), "a.example.test")
	}
	for i := 0; i < 10; i++ {
		m.add("b-split", fmt.Sprintf("svc-%d", i), "b.example.test")
	}
	m.add("c-small", "one", "c.example.test")
	m.add("c-small", "two", "c.example.test")
	got := routeHostsFinal(m)
	if len(got) != routeHostsMaxKeys-3 {
		t.Fatalf("keys = %d, want %d", len(got), routeHostsMaxKeys-3)
	}
	for k := range got {
		if strings.HasPrefix(k, "b-split/") {
			t.Fatalf("a namespace over the cap is cut in the middle: %s", k)
		}
	}
	if _, ok := got["c-small/two"]; !ok {
		t.Fatal("a namespace that fits after a dropped one is lost")
	}
	// the same input gives the same JSON
	a, _ := json.Marshal(routeHostsFinal(m))
	b, _ := json.Marshal(routeHostsFinal(m))
	if string(a) != string(b) {
		t.Fatal("route_hosts JSON is not deterministic")
	}
}

func TestRouteHostsMergeSources(t *testing.T) {
	got := routeHostsFinal(
		routeSetOf(map[string][]string{"shop-prod/web": {"shop.example.test"}}),
		routeSetOf(map[string][]string{"shop-prod/web": {"Admin.example.test", "shop.example.test"}, "blog-prod/blog": {"blog.example.test"}}),
		nil)
	want := map[string]kubeRouteHosts{
		"blog-prod/blog": {H: []string{"blog.example.test"}, N: 1},
		"shop-prod/web":  {H: []string{"admin.example.test", "shop.example.test"}, N: 2},
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("merged = %v, want %v", got, want)
	}
}

func TestKubeInfoRouteHostsJSON(t *testing.T) {
	b, _ := json.Marshal(&kubeInfo{Present: true})
	if strings.Contains(string(b), "route_hosts") {
		t.Fatalf("empty route_hosts is in the report: %s", b)
	}
	b, _ = json.Marshal(&kubeInfo{Present: true, RouteHosts: map[string]kubeRouteHosts{
		"shop-prod/web": {H: []string{"shop.example.test"}, N: 1}}})
	if !strings.Contains(string(b), `"route_hosts":{"shop-prod/web":{"h":["shop.example.test"],"n":1}}`) {
		t.Fatalf("route_hosts missing: %s", b)
	}
}

// The kube-API readers: Gateway API v1 first, v1beta1 when v1 has no routes; 403 gives nothing.
func TestKubeRouteReadersOverAPI(t *testing.T) {
	const token = "synthetic-service-account-token"
	api := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+token {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		switch r.URL.Path {
		case "/apis/gateway.networking.k8s.io/v1/httproutes":
			_, _ = w.Write([]byte(`{"items": []}`))
		case "/apis/gateway.networking.k8s.io/v1beta1/httproutes":
			_, _ = w.Write([]byte(syntheticHTTPRoutes))
		default:
			w.WriteHeader(http.StatusForbidden)
		}
	}))
	defer api.Close()
	ca := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: api.Certificate().Raw})
	conf := &kubeConf{Server: api.URL, Token: token, CA: base64.StdEncoding.EncodeToString(ca)}
	client := kubeClient(conf)

	gwHosts, gwRoutes, _ := kubeGatewayHosts(client, conf)
	if len(gwHosts) != 3 || len(gwRoutes["shop-prod/web"]) != 3 {
		t.Fatalf("v1beta1 fallback: hosts %v, routes %v", gwHosts, gwRoutes)
	}
	ingHosts, ingRoutes, _ := kubeIngressHosts(client, conf)
	if ingHosts != nil || ingRoutes != nil {
		t.Fatalf("403 on ingresses must give nothing: %v %v", ingHosts, ingRoutes)
	}
	if got := mergeSites(ingHosts, gwHosts); !reflect.DeepEqual(got, []string{"WWW.shop.example.test", "admin.example.test", "shop.example.test"}) {
		t.Fatalf("ingressHosts for web_services = %v", got)
	}
	if got := routeHostsFinal(ingRoutes, gwRoutes); got["shop-prod/web"].N != 3 {
		t.Fatalf("route_hosts over the API = %v", got)
	}
}
