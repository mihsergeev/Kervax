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

// Local collectors talk to the node itself (rabbitmq, caddy admin, kube-api, docker, qdrant).
// An environment HTTP_PROXY must not carry those requests away: only the panel path may use a
// proxy, and only through panelProxy. A client without its own Transport falls back to
// http.DefaultTransport, which reads the proxy from the environment.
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
		ast.Inspect(af, func(n ast.Node) bool {
			switch x := n.(type) {
			case *ast.FuncDecl:
				return x.Name.Name != "panelProxy" // the panel path: proxy= or the environment, by design
			case *ast.SelectorExpr:
				if id, ok := x.X.(*ast.Ident); ok && id.Name == "http" {
					switch x.Sel.Name {
					case "DefaultClient", "DefaultTransport", "Get", "Post", "Head", "PostForm", "ProxyFromEnvironment":
						bad = append(bad, fmt.Sprintf("%s: http.%s", fset.Position(x.Pos()), x.Sel.Name))
					}
				}
			case *ast.CompositeLit:
				sel, ok := x.Type.(*ast.SelectorExpr)
				if !ok {
					return true
				}
				if id, ok := sel.X.(*ast.Ident); !ok || id.Name != "http" {
					return true
				}
				keys := map[string]ast.Expr{}
				for _, e := range x.Elts {
					if kv, ok := e.(*ast.KeyValueExpr); ok {
						if k, ok := kv.Key.(*ast.Ident); ok {
							keys[k.Name] = kv.Value
						}
					}
				}
				switch sel.Sel.Name {
				case "Client":
					if _, ok := keys["Transport"]; !ok {
						bad = append(bad, fmt.Sprintf("%s: http.Client without Transport", fset.Position(x.Pos())))
					}
				case "Transport":
					if v, ok := keys["Proxy"]; ok {
						if id, ok := v.(*ast.Ident); !ok || (id.Name != "nil" && id.Name != "panelProxy") {
							bad = append(bad, fmt.Sprintf("%s: http.Transport proxy", fset.Position(x.Pos())))
						}
					}
				}
			}
			return true
		})
	}
	if len(bad) > 0 {
		t.Fatalf("environment proxy can reach local requests:\n%s", strings.Join(bad, "\n"))
	}
}
