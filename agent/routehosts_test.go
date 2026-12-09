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

func TestHTTPRouteHostsByBackendService(t *testing.T) {
	var d kubeHTTPRouteList
	if err := json.Unmarshal([]byte(syntheticHTTPRoutes), &d); err != nil {
		t.Fatal(err)
	}
	hosts, routes := httpRouteHosts(&d)
	// the flat host list for web_services is unchanged: every hostname as before
	if want := []string{"shop.example.test", "WWW.shop.example.test", "admin.example.test"}; !reflect.DeepEqual(hosts, want) {
		t.Fatalf("hosts = %v, want %v", hosts, want)
	}
	want := map[string][]string{
		"shop-prod/web":        {"admin.example.test", "shop.example.test", "www.shop.example.test"},
		"shop-prod/web-canary": {"shop.example.test", "www.shop.example.test"},
		// backendRef namespace wins over the route namespace
		"shop-api/api": {"shop.example.test", "www.shop.example.test"},
	}
	if !reflect.DeepEqual(routes, want) {
		t.Fatalf("routes = %v, want %v", routes, want)
	}
}

func TestIngressHostsByBackendService(t *testing.T) {
	var d kubeIngressList
	if err := json.Unmarshal([]byte(syntheticIngresses), &d); err != nil {
		t.Fatal(err)
	}
	hosts, routes := ingressHosts(&d)
	if want := []string{"blog.example.test", "old-blog.example.test", "shop.example.test"}; !reflect.DeepEqual(hosts, want) {
		t.Fatalf("hosts = %v, want %v", hosts, want)
	}
	want := map[string][]string{
		"blog-prod/blog":         {"blog.example.test"},
		"blog-prod/blog-default": {"old-blog.example.test"}, // a rule without http goes to the default backend
		"shop-prod/web":          {"shop.example.test"},
	}
	if !reflect.DeepEqual(routes, want) {
		t.Fatalf("routes = %v, want %v", routes, want)
	}
}

func TestRouteHostsCapAndOrder(t *testing.T) {
	m := map[string]map[string]bool{}
	// keys and hosts added in reverse order: the result is sorted and capped all the same
	for i := routeHostsMaxKeys + 20; i > 0; i-- {
		routeHostsAdd(m, fmt.Sprintf("ns-%03d", i), "web", fmt.Sprintf("s%d.example.test", i))
	}
	for i := routeHostsMaxPerKey + 15; i > 0; i-- {
		routeHostsAdd(m, "ns-001", "web", fmt.Sprintf("h%02d.example.test", i))
	}
	routeHostsAdd(m, "", "web", "x.example.test")
	routeHostsAdd(m, "ns-001", "", "x.example.test")
	routeHostsAdd(m, "ns-001", "web", " ")
	got := routeHostsFinal(m)
	if len(got) != routeHostsMaxKeys {
		t.Fatalf("keys = %d, want %d", len(got), routeHostsMaxKeys)
	}
	if _, ok := got["ns-001/web"]; !ok {
		t.Fatal("the first key in order is dropped")
	}
	if _, ok := got[fmt.Sprintf("ns-%03d/web", routeHostsMaxKeys+1)]; ok {
		t.Fatal("a key past the cap is kept")
	}
	first := got["ns-001/web"]
	if len(first) != routeHostsMaxPerKey || first[0] != "h01.example.test" {
		t.Fatalf("hosts of the first key = %v", first)
	}
	for i := 1; i < len(first); i++ {
		if first[i-1] >= first[i] {
			t.Fatalf("hosts not sorted: %v", first)
		}
	}
	// the same input gives the same JSON
	a, _ := json.Marshal(routeHostsFinal(m))
	b, _ := json.Marshal(routeHostsFinal(m))
	if string(a) != string(b) {
		t.Fatal("route_hosts JSON is not deterministic")
	}
	if routeHostsFinal(map[string]map[string]bool{}) != nil {
		t.Fatal("empty route_hosts must be nil (omitted from the report)")
	}
}

func TestMergeRouteHosts(t *testing.T) {
	got := mergeRouteHosts(
		map[string][]string{"shop-prod/web": {"shop.example.test"}},
		map[string][]string{"shop-prod/web": {"Admin.example.test", "shop.example.test"}, "blog-prod/blog": {"blog.example.test"}},
		nil)
	want := map[string][]string{
		"blog-prod/blog": {"blog.example.test"},
		"shop-prod/web":  {"admin.example.test", "shop.example.test"},
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("merged = %v, want %v", got, want)
	}
	if mergeRouteHosts(nil, nil) != nil {
		t.Fatal("no routes must give nil")
	}
}

func TestKubeInfoRouteHostsJSON(t *testing.T) {
	b, _ := json.Marshal(&kubeInfo{Present: true})
	if strings.Contains(string(b), "route_hosts") {
		t.Fatalf("empty route_hosts is in the report: %s", b)
	}
	b, _ = json.Marshal(&kubeInfo{Present: true, RouteHosts: map[string][]string{"shop-prod/web": {"shop.example.test"}}})
	if !strings.Contains(string(b), `"route_hosts":{"shop-prod/web":["shop.example.test"]}`) {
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

	gwHosts, gwRoutes := kubeGatewayHosts(client, conf)
	if len(gwHosts) != 3 || len(gwRoutes["shop-prod/web"]) != 3 {
		t.Fatalf("v1beta1 fallback: hosts %v, routes %v", gwHosts, gwRoutes)
	}
	ingHosts, ingRoutes := kubeIngressHosts(client, conf)
	if ingHosts != nil || ingRoutes != nil {
		t.Fatalf("403 on ingresses must give nothing: %v %v", ingHosts, ingRoutes)
	}
	if got := mergeSites(ingHosts, gwHosts); !reflect.DeepEqual(got, []string{"WWW.shop.example.test", "admin.example.test", "shop.example.test"}) {
		t.Fatalf("ingressHosts for web_services = %v", got)
	}
}
