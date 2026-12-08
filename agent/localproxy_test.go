package main

import (
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"path/filepath"
	"strings"
	"testing"
)

// isHTTP reports whether e is http.<name>.
func isHTTP(e ast.Expr, name string) bool {
	sel, ok := e.(*ast.SelectorExpr)
	if !ok {
		return false
	}
	id, ok := sel.X.(*ast.Ident)
	return ok && id.Name == "http" && sel.Sel.Name == name
}

func isNil(e ast.Expr) bool {
	id, ok := e.(*ast.Ident)
	return ok && id.Name == "nil"
}

// envProxyIssues finds HTTP clients of one file that can end up on http.DefaultTransport, which takes
// the proxy from the environment: a Client literal without a Transport or with Transport: nil, a zero
// Client (var c http.Client, new(http.Client), a struct field of type http.Client), the default
// client and transport, the package-level helpers and ProxyFromEnvironment outside panelProxy.
func envProxyIssues(fset *token.FileSet, af *ast.File) []string {
	var bad []string
	add := func(n ast.Node, what string) { bad = append(bad, fmt.Sprintf("%s: %s", fset.Position(n.Pos()), what)) }
	ast.Inspect(af, func(n ast.Node) bool {
		switch x := n.(type) {
		case *ast.FuncDecl:
			return x.Name.Name != "panelProxy" // the panel path: proxy= or the environment, by design
		case *ast.SelectorExpr:
			if id, ok := x.X.(*ast.Ident); ok && id.Name == "http" {
				switch x.Sel.Name {
				case "DefaultClient", "DefaultTransport", "Get", "Post", "Head", "PostForm", "ProxyFromEnvironment":
					add(x, "http."+x.Sel.Name)
				}
			}
		case *ast.CallExpr:
			if id, ok := x.Fun.(*ast.Ident); ok && id.Name == "new" && len(x.Args) == 1 && isHTTP(x.Args[0], "Client") {
				add(x, "new(http.Client) without Transport")
			}
		case *ast.ValueSpec:
			if x.Type != nil && isHTTP(x.Type, "Client") {
				add(x, "zero http.Client without Transport")
			}
		case *ast.Field:
			if isHTTP(x.Type, "Client") {
				add(x, "http.Client value field without Transport")
			}
		case *ast.CompositeLit:
			keys := map[string]ast.Expr{}
			for _, e := range x.Elts {
				if kv, ok := e.(*ast.KeyValueExpr); ok {
					if k, ok := kv.Key.(*ast.Ident); ok {
						keys[k.Name] = kv.Value
					}
				}
			}
			switch {
			case isHTTP(x.Type, "Client"):
				if v, ok := keys["Transport"]; !ok || isNil(v) {
					add(x, "http.Client without Transport")
				}
			case isHTTP(x.Type, "Transport"):
				if v, ok := keys["Proxy"]; ok {
					if id, ok := v.(*ast.Ident); !ok || (id.Name != "nil" && id.Name != "panelProxy") {
						add(x, "http.Transport proxy")
					}
				}
			}
		}
		return true
	})
	return bad
}

// Local collectors talk to the node itself (rabbitmq, caddy admin, kube-api, docker, qdrant).
// An environment HTTP_PROXY must not carry those requests away: only the panel path may use a
// proxy, and only through panelProxy.
func TestHTTPClientsDoNotTakeProxyFromEnvironment(t *testing.T) {
	files, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatal(err)
	}
	fset := token.NewFileSet()
	var bad []string
	for _, f := range files {
		if strings.HasSuffix(f, "_test.go") {
			continue
		}
		af, err := parser.ParseFile(fset, f, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		bad = append(bad, envProxyIssues(fset, af)...)
	}
	if len(bad) > 0 {
		t.Fatalf("environment proxy can reach local requests:\n%s", strings.Join(bad, "\n"))
	}
}

// The guard itself: every way to get a client on DefaultTransport is caught, the allowed ones are not.
func TestEnvProxyGuardCatchesZeroClients(t *testing.T) {
	src := `package p
import "net/http"
type holder struct{ c http.Client; p *http.Client }
func a() *http.Client { return &http.Client{Transport: nil} }
func b() *http.Client { var c http.Client; return &c }
func c() *http.Client { return new(http.Client) }
func d() *http.Client { return &http.Client{} }
func e() *http.Transport { return &http.Transport{Proxy: http.ProxyFromEnvironment} }
func f() http.RoundTripper { return http.DefaultTransport }
func ok1() *http.Client { return &http.Client{Transport: &http.Transport{Proxy: nil}} }
func ok2() *http.Client { return &http.Client{Transport: &http.Transport{}} }
func panelProxy(r *http.Request) (*url.URL, error) { return http.ProxyFromEnvironment(r) }
`
	fset := token.NewFileSet()
	af, err := parser.ParseFile(fset, "x.go", src, 0)
	if err != nil {
		t.Fatal(err)
	}
	got := envProxyIssues(fset, af)
	// holder.c, a, b, c, d, e (ProxyFromEnvironment and the Proxy field), f
	if len(got) != 8 {
		t.Fatalf("found %d of 8:\n%s", len(got), strings.Join(got, "\n"))
	}
	for _, line := range got {
		if strings.HasPrefix(line, "x.go:10:") || strings.HasPrefix(line, "x.go:11:") || strings.HasPrefix(line, "x.go:12:") {
			t.Fatalf("allowed client flagged: %s", line)
		}
	}
}
