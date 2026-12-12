package cli_test

import (
	"encoding/pem"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"testing"

	"github.com/omry/arbiter/client/go-cli/internal/cli"
	"github.com/omry/arbiter/client/go-cli/internal/testutil"
)

func TestClientCAFileUsesConfigDirectoryOrDeploymentRoot(t *testing.T) {
	t.Chdir(t.TempDir())
	if err := os.WriteFile("server.crt", []byte("wrong working-directory certificate"), 0o644); err != nil {
		t.Fatal(err)
	}
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, "trusted content")
	}))
	t.Cleanup(server.Close)
	for _, tc := range []struct{ custom, rootRelative, nested bool }{{false, false, false}, {true, false, false}, {false, true, false}, {true, true, false}, {true, false, true}, {true, true, true}} {
		t.Run(fmt.Sprintf("custom=%v/root=%v/nested=%v", tc.custom, tc.rootRelative, tc.nested), func(t *testing.T) {
			custom := tc.custom
			env := testutil.NewCLIEnvironment(t)
			configDir := filepath.Join(env.Home, cli.DefaultConfigDir)
			if custom {
				configDir = filepath.Join(env.Home, "custom-config")
			}
			if err := os.MkdirAll(configDir, 0o755); err != nil {
				t.Fatal(err)
			}
			caValue := "server.crt"
			certificatePath := filepath.Join(configDir, "server.crt")
			if tc.rootRelative {
				caValue = "@/certs/server.crt"
				certificatePath = filepath.Join(filepath.Dir(configDir), "certs", "server.crt")
			}
			if err := os.MkdirAll(filepath.Dir(certificatePath), 0o755); err != nil {
				t.Fatal(err)
			}
			config := fmt.Sprintf("arbiter:\n  url: https://example.test/unchanged\n  tls_ca_file: '%s'\n", caValue)
			configName := cli.DefaultClientConfigName
			if tc.nested {
				configName = filepath.Join("profiles", "client.yaml")
				if err := os.MkdirAll(filepath.Join(configDir, "profiles"), 0o755); err != nil {
					t.Fatal(err)
				}
			}
			if err := os.WriteFile(filepath.Join(configDir, configName), []byte(config), 0o644); err != nil {
				t.Fatal(err)
			}
			certificate := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw})
			if err := os.WriteFile(certificatePath, certificate, 0o644); err != nil {
				t.Fatal(err)
			}
			for _, moved := range []bool{false, true} {
				if moved {
					newHome := filepath.Join(t.TempDir(), "relocated")
					if err := os.Rename(env.Home, newHome); err != nil {
						t.Fatal(err)
					}
					configDir = filepath.Join(newHome, filepath.Base(configDir))
					env.Home = newHome
				}
				args := []string{}
				if tc.nested {
					args = append(args, "--config-name", configName)
				}
				if custom {
					args = append(args, "--config-dir", configDir)
				} else {
					expectedCA := filepath.Join(configDir, "server.crt")
					if tc.rootRelative {
						expectedCA = filepath.Join(filepath.Dir(configDir), "certs", "server.crt")
					}
					resolved, err := cli.ResolveClientConfig(nil, env.LookupEnv, env.HomeDir)
					if err != nil || resolved.TLSCAFile != expectedCA || resolved.URL != "https://example.test/unchanged" {
						t.Fatalf("unexpected resolved config: %+v, %v", resolved, err)
					}
				}
				args = append(args, "artifact", "get", server.URL+"/artifact", "--stdout")
				result := testutil.RunCLI(t, env, args...)
				if result.Code != 0 || result.Stdout != "trusted content" {
					t.Fatalf("relative CA failed (moved=%v): %+v", moved, result)
				}
			}
		})
	}
}

func TestClientCAFileRejectsAbsoluteSuffixAfterRootMarker(t *testing.T) {
	values := []string{"@//absolute"}
	if runtime.GOOS == "windows" {
		values = append(values, `@/\absolute`, "@/C:/absolute", "@/C:relative", "@//host/share/file")
	}
	for _, value := range values {
		t.Run(value, func(t *testing.T) {
			env := testutil.NewCLIEnvironment(t)
			configDir := filepath.Join(env.Home, cli.DefaultConfigDir)
			if err := os.MkdirAll(configDir, 0o755); err != nil {
				t.Fatal(err)
			}
			config := fmt.Sprintf("arbiter:\n  url: https://example.test\n  tls_ca_file: '%s'\n", value)
			if err := os.WriteFile(filepath.Join(configDir, cli.DefaultClientConfigName), []byte(config), 0o644); err != nil {
				t.Fatal(err)
			}
			if _, err := cli.ResolveClientConfig(nil, env.LookupEnv, env.HomeDir); err == nil {
				t.Fatal("expected an invalid deployment-relative CA path error")
			}
		})
	}
}
