package cli_test

import (
	"encoding/pem"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"

	"github.com/omry/arbiter/client/go-cli/internal/cli"
	"github.com/omry/arbiter/client/go-cli/internal/testutil"
)

func TestRelativeClientCAFileFollowsConfigAndDirectoryMoves(t *testing.T) {
	t.Chdir(t.TempDir())
	if err := os.WriteFile("server.crt", []byte("wrong working-directory certificate"), 0o644); err != nil {
		t.Fatal(err)
	}
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, "trusted content")
	}))
	t.Cleanup(server.Close)
	for _, custom := range []bool{false, true} {
		t.Run(fmt.Sprint("custom=", custom), func(t *testing.T) {
			env := testutil.NewCLIEnvironment(t)
			configDir := filepath.Join(env.Home, cli.DefaultConfigDir)
			if custom {
				configDir = filepath.Join(env.Home, "custom-config")
			}
			if err := os.MkdirAll(configDir, 0o755); err != nil {
				t.Fatal(err)
			}
			config := "arbiter:\n  url: https://example.test/unchanged\n  tls_ca_file: 'server.crt'\n"
			if err := os.WriteFile(filepath.Join(configDir, cli.DefaultClientConfigName), []byte(config), 0o644); err != nil {
				t.Fatal(err)
			}
			certificate := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw})
			if err := os.WriteFile(filepath.Join(configDir, "server.crt"), certificate, 0o644); err != nil {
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
				if custom {
					args = append(args, "--config-dir", configDir)
				} else {
					resolved, err := cli.ResolveClientConfig(nil, env.LookupEnv, env.HomeDir)
					if err != nil || resolved.TLSCAFile != filepath.Join(configDir, "server.crt") || resolved.URL != "https://example.test/unchanged" {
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
