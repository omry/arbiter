package cli

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/omry/arbiter/client/go-cli/internal/arbiterhttp"
	"github.com/omry/arbiter/client/go-cli/internal/identity"
)

func TestInfoWithoutSubcommandPrintsHelp(t *testing.T) {
	result := runTestCLI("info")

	if result.code != 0 {
		t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
	}
	if result.stderr != "" {
		t.Fatalf("unexpected stderr: %q", result.stderr)
	}
	if !strings.Contains(result.stdout, "usage: arbiter info") ||
		!strings.Contains(result.stdout, "server") {
		t.Fatalf("expected info help, got:\n%s", result.stdout)
	}
}

func TestInfoServerCallsInfo(t *testing.T) {
	fake := installFakeArbiterClient(t)
	fake.info = map[string]any{"name": "arbiter", "deployment_scope": "installed"}

	result := runTestCLI("info", "server", "arbiter.url=http://server.test")

	if result.code != 0 {
		t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
	}
	if fake.url != "http://server.test" {
		t.Fatalf("unexpected URL: %q", fake.url)
	}
	if len(fake.calls) != 1 || fake.calls[0].name != "info" {
		t.Fatalf("unexpected native calls: %#v", fake.calls)
	}
	expected := `{"deployment_scope":"installed","name":"arbiter","server_url":"http://server.test"}` + "\n"
	if result.stdout != expected {
		t.Fatalf("unexpected stdout:\n%s", result.stdout)
	}
}

func TestInfoServerYAMLFlagCanFollowSubcommand(t *testing.T) {
	fake := installFakeArbiterClient(t)
	fake.info = map[string]any{"name": "arbiter"}

	result := runTestCLI("info", "server", "--yaml")

	if result.code != 0 {
		t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
	}
	if !strings.Contains(result.stdout, "name: arbiter\n") ||
		!strings.Contains(result.stdout, "server_url: \"https://127.0.0.1:8075\"\n") {
		t.Fatalf("expected YAML-ish output, got:\n%s", result.stdout)
	}
}

func TestInfoServerPrintsStagedDeploymentWarning(t *testing.T) {
	fake := installFakeArbiterClient(t)
	fake.info = map[string]any{"name": "arbiter", "deployment_scope": "staged"}

	result := runTestCLI("info", "server", "arbiter.url=http://staged.test")

	if result.code != 0 {
		t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
	}
	if result.stderr != "Heads up: connected to staged Arbiter at http://staged.test.\n" {
		t.Fatalf("unexpected stderr:\n%s", result.stderr)
	}
}

func TestInfoRejectsOldSubcommands(t *testing.T) {
	result := runTestCLI("info", "plugins", "arbiter.url=http://old.test")

	if result.code != 2 {
		t.Fatalf("expected exit code 2, got %d", result.code)
	}
	if !strings.Contains(result.stderr, "expected: arbiter info server") {
		t.Fatalf("unexpected stderr:\n%s", result.stderr)
	}
}

func TestPluginsListCallsNativePlugins(t *testing.T) {
	fake := installFakeArbiterClient(t)
	fake.plugins = map[string]any{"plugins": []any{map[string]any{"id": "smtp"}}}

	result := runTestCLI("plugins", "arbiter.url=http://server.test")

	if result.code != 0 {
		t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
	}
	if fake.calls[0].name != "plugins" {
		t.Fatalf("unexpected native call: %q", fake.calls[0].name)
	}
	expected := `{"plugins":[{"id":"smtp"}]}` + "\n"
	if result.stdout != expected {
		t.Fatalf("unexpected stdout:\n%s", result.stdout)
	}
}

func TestPluginsSubcommandsCallNativePluginRoutes(t *testing.T) {
	fake := installFakeArbiterClient(t)
	fake.pluginDetails = map[string]map[string]any{
		"smtp": {"id": "smtp", "summary": "Send mail"},
	}
	fake.pluginAccounts = map[string]map[string]any{
		"smtp": {"plugin": "smtp", "accounts": []any{map[string]any{"account": "bot"}}},
	}
	fake.pluginAccountDetails = map[string]map[string]any{
		"smtp/bot": {"kind": "account", "plugin": "smtp", "account": "bot"},
	}
	fake.pluginPolicies = map[string]map[string]any{
		"smtp/bot_policy": {"kind": "policy", "plugin": "smtp", "policy": "bot_policy"},
	}

	cases := []struct {
		name     string
		args     []string
		callName string
		callID   string
		expected string
	}{
		{
			name:     "plugin",
			args:     []string{"plugins", "smtp"},
			callName: "plugin_details",
			callID:   "smtp",
			expected: `{"id":"smtp","summary":"Send mail"}` + "\n",
		},
		{
			name:     "accounts",
			args:     []string{"plugins", "smtp", "accounts"},
			callName: "plugin_accounts",
			callID:   "smtp",
			expected: `{"accounts":[{"account":"bot"}],"plugin":"smtp"}` + "\n",
		},
		{
			name:     "account",
			args:     []string{"plugins", "smtp", "account", "bot"},
			callName: "plugin_account",
			callID:   "smtp/bot",
			expected: `{"account":"bot","kind":"account","plugin":"smtp"}` + "\n",
		},
		{
			name:     "policy",
			args:     []string{"plugins", "smtp", "policy", "bot_policy"},
			callName: "plugin_policy",
			callID:   "smtp/bot_policy",
			expected: `{"kind":"policy","plugin":"smtp","policy":"bot_policy"}` + "\n",
		},
	}

	for _, tt := range cases {
		t.Run(tt.name, func(t *testing.T) {
			fake.calls = nil
			result := runTestCLI(tt.args...)

			if result.code != 0 {
				t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
			}
			if fake.calls[0].name != tt.callName || fake.calls[0].id != tt.callID {
				t.Fatalf("unexpected native call: %#v", fake.calls[0])
			}
			if result.stdout != tt.expected {
				t.Fatalf("unexpected stdout:\n%s", result.stdout)
			}
		})
	}
}

func TestPluginsYAMLFlagCanFollowSubcommand(t *testing.T) {
	fake := installFakeArbiterClient(t)
	fake.pluginDetails = map[string]map[string]any{
		"smtp": {"id": "smtp", "summary": "Send mail"},
	}

	result := runTestCLI("plugins", "smtp", "--yaml")

	if result.code != 0 {
		t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
	}
	if !strings.Contains(result.stdout, "id: smtp\n") ||
		!strings.Contains(result.stdout, "summary: Send mail\n") {
		t.Fatalf("expected YAML-ish output, got:\n%s", result.stdout)
	}
}

func TestOperationRunCallsRunOp(t *testing.T) {
	fake := installFakeArbiterClient(t)
	fake.runResults = map[string]map[string]any{
		"smtp:send_email": {
			"artifacts": []any{},
			"result":    map[string]any{"ok": true},
			"warnings":  []any{},
		},
	}

	result := runTestCLI("op", "run", "smtp:send_email", "--args", `{"account":"bot"}`)

	if result.code != 0 {
		t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
	}
	if fake.calls[0].name != "run_operation" {
		t.Fatalf("unexpected native call: %q", fake.calls[0].name)
	}
	if fake.calls[0].id != "smtp:send_email" {
		t.Fatalf("unexpected operation id: %#v", fake.calls[0].id)
	}
	operationArgs := fake.calls[0].arguments
	if operationArgs["account"] != "bot" {
		t.Fatalf("unexpected operation args: %#v", operationArgs)
	}
	if result.stdout != `{"artifacts":[],"result":{"ok":true},"warnings":[]}`+"\n" {
		t.Fatalf("unexpected stdout: %q", result.stdout)
	}
}

func TestOperationDescForPluginCallsInfo(t *testing.T) {
	fake := installFakeArbiterClient(t)
	fake.pluginDetails = map[string]map[string]any{
		"imap": {"id": "imap", "summary": "Read mail"},
	}
	fake.pluginOperations = map[string]map[string]any{
		"imap": {"operations": []any{}},
	}

	result := runTestCLI("op", "desc", "imap")

	if result.code != 0 {
		t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
	}
	if len(fake.calls) != 2 {
		t.Fatalf("expected plugin and operation native calls, got %#v", fake.calls)
	}
	if fake.calls[0].name != "plugin_details" || fake.calls[1].name != "plugin_operations" {
		t.Fatalf("unexpected native calls: %#v", fake.calls)
	}
	if result.stdout != `{"id":"imap","kind":"plugin","operations":[],"summary":"Read mail"}`+"\n" {
		t.Fatalf("unexpected stdout: %q", result.stdout)
	}
}

func TestOperationDescForPluginPrintsYAML(t *testing.T) {
	fake := installFakeArbiterClient(t)
	fake.pluginDetails = map[string]map[string]any{
		"imap": {"id": "imap", "summary": "Read mail"},
	}
	fake.pluginOperations = map[string]map[string]any{
		"imap": {"operations": []any{}},
	}

	result := runTestCLI("op", "desc", "imap", "--yaml")

	if result.code != 0 {
		t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
	}
	if !strings.Contains(result.stdout, "summary: Read mail\n") ||
		!strings.Contains(result.stdout, "id: imap\n") ||
		!strings.Contains(result.stdout, "kind: plugin\n") {
		t.Fatalf("expected YAML output, got:\n%s", result.stdout)
	}
}

func TestOperationDescForOperationCallsDescribeOp(t *testing.T) {
	fake := installFakeArbiterClient(t)
	fake.operationDetails = map[string]map[string]any{
		"imap:get_message": {"id": "imap:get_message"},
	}

	result := runTestCLI("op", "desc", "imap:get_message")

	if result.code != 0 {
		t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
	}
	if len(fake.calls) != 1 {
		t.Fatalf("expected one native call, got %#v", fake.calls)
	}
	if fake.calls[0].name != "operation_details" {
		t.Fatalf("unexpected native call: %q", fake.calls[0].name)
	}
	if fake.calls[0].id != "imap:get_message" {
		t.Fatalf("unexpected operation id: %#v", fake.calls[0].id)
	}
	if result.stdout != `{"id":"imap:get_message"}`+"\n" {
		t.Fatalf("unexpected stdout: %q", result.stdout)
	}
}

func TestOperationListForPluginPrintsJSONByDefault(t *testing.T) {
	fake := installFakeArbiterClient(t)
	fake.pluginOperations = map[string]map[string]any{
		"smtp": {
			"operations": []any{
				map[string]any{"id": "smtp:send_email"},
				map[string]any{"id": "smtp:verify_connection"},
			},
		},
	}

	result := runTestCLI("op", "list", "smtp")

	if result.code != 0 {
		t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
	}
	if len(fake.calls) != 1 {
		t.Fatalf("expected one native call, got %#v", fake.calls)
	}
	if fake.calls[0].name != "plugin_operations" || fake.calls[0].id != "smtp" {
		t.Fatalf("unexpected native call: %#v", fake.calls[0])
	}
	expected := `{"kind":"ops","operations":{"smtp:send_email":{},"smtp:verify_connection":{}},"plugin":"smtp"}` + "\n"
	if result.stdout != expected {
		t.Fatalf("unexpected stdout: %q", result.stdout)
	}
}

func TestOperationListForPluginPrintsYAML(t *testing.T) {
	fake := installFakeArbiterClient(t)
	fake.pluginOperations = map[string]map[string]any{
		"smtp": {
			"operations": []any{
				map[string]any{
					"description": "Send one email.",
					"id":          "smtp:send_email",
					"name":        "send_email",
				},
			},
		},
	}

	result := runTestCLI("op", "list", "smtp", "--yaml")

	if result.code != 0 {
		t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
	}
	expected := "" +
		"kind: ops\n" +
		"operations:\n" +
		"  \"smtp:send_email\":\n" +
		"    description: Send one email.\n" +
		"    name: send_email\n" +
		"plugin: smtp\n"
	if result.stdout != expected {
		t.Fatalf("unexpected stdout: %q", result.stdout)
	}
}

func TestOperationListPrintsPluginsJSONByDefault(t *testing.T) {
	fake := installFakeArbiterClient(t)
	fake.plugins = map[string]any{
		"plugins": []any{
			map[string]any{"id": "smtp"},
			map[string]any{"id": "imap"},
		},
	}

	result := runTestCLI("op", "list")

	if result.code != 0 {
		t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
	}
	if len(fake.calls) != 1 {
		t.Fatalf("expected one native call, got %#v", fake.calls)
	}
	if fake.calls[0].name != "plugins" {
		t.Fatalf("unexpected native call: %#v", fake.calls[0])
	}
	if result.stdout != `{"plugins":["imap","smtp"]}`+"\n" {
		t.Fatalf("unexpected stdout: %q", result.stdout)
	}
}

func TestOperationListPrintsPluginsYAML(t *testing.T) {
	fake := installFakeArbiterClient(t)
	fake.plugins = map[string]any{
		"plugins": []any{
			map[string]any{"id": "smtp"},
			map[string]any{"id": "imap"},
		},
	}

	result := runTestCLI("op", "list", "--yaml")

	if result.code != 0 {
		t.Fatalf("expected exit code 0, got %d stderr=%q", result.code, result.stderr)
	}
	if result.stdout != "plugins:\n  - imap\n  - smtp\n" {
		t.Fatalf("unexpected stdout: %q", result.stdout)
	}
}

func TestOperationOutputRejectsPlain(t *testing.T) {
	result := runTestCLI("op", "list", "--plain")

	if result.code != 2 {
		t.Fatalf("expected exit code 2, got %d", result.code)
	}
	if result.stdout != "" {
		t.Fatalf("unexpected stdout: %q", result.stdout)
	}
	if !strings.Contains(result.stderr, "unknown output option") {
		t.Fatalf("expected plain rejection, got %q", result.stderr)
	}
}

type cliResult struct {
	code   int
	stdout string
	stderr string
}

// testClients are the clients of LegacyMain. Tests name the existing API here,
// so that they keep proving it after the product has switched.
var testClients = legacyClients

// LegacyMain runs a command as Main does today. It exists only in test builds.
func LegacyMain(args []string, stdout, stderr io.Writer, lookupEnv EnvLookup, homeDir HomeDirFunc) int {
	return mainWith(testClients, args, stdout, stderr, lookupEnv, homeDir)
}

func runTestCLI(args ...string) cliResult {
	var stdout bytes.Buffer
	var stderr bytes.Buffer
	env := map[string]string{}
	code := LegacyMain(
		args,
		&stdout,
		&stderr,
		func(name string) (string, bool) {
			value, ok := env[name]
			return value, ok
		},
		func() (string, error) {
			return "/tmp/arbiter-go-cli-test-home", nil
		},
	)
	return cliResult{code: code, stdout: stdout.String(), stderr: stderr.String()}
}

type fakeCall struct {
	name      string
	id        string
	arguments map[string]any
}

type fakeArbiterClient struct {
	url                  string
	built                int
	info                 map[string]any
	plugins              map[string]any
	pluginDetails        map[string]map[string]any
	pluginAccounts       map[string]map[string]any
	pluginAccountDetails map[string]map[string]any
	pluginPolicies       map[string]map[string]any
	pluginOperations     map[string]map[string]any
	operationDetails     map[string]map[string]any
	runResults           map[string]map[string]any
	err                  error
	calls                []fakeCall
}

func installFakeArbiterClient(t *testing.T) *fakeArbiterClient {
	t.Helper()
	fake := &fakeArbiterClient{
		info:                 map[string]any{"name": "arbiter"},
		plugins:              map[string]any{"plugins": []any{}},
		pluginDetails:        map[string]map[string]any{},
		pluginAccounts:       map[string]map[string]any{},
		pluginAccountDetails: map[string]map[string]any{},
		pluginPolicies:       map[string]map[string]any{},
		pluginOperations:     map[string]map[string]any{},
		operationDetails:     map[string]map[string]any{},
		runResults:           map[string]map[string]any{},
	}
	previous := testClients
	testClients.api = func(config ResolvedClientConfig) (arbiterClient, error) {
		fake.url = config.URL
		fake.built++
		return fake, nil
	}
	t.Cleanup(func() { testClients = previous })
	return fake
}

func (f *fakeArbiterClient) Info(context.Context) (map[string]any, error) {
	f.calls = append(f.calls, fakeCall{name: "info"})
	if f.err != nil {
		return nil, f.err
	}
	return f.info, nil
}

func (f *fakeArbiterClient) Plugins(context.Context) (map[string]any, error) {
	f.calls = append(f.calls, fakeCall{name: "plugins"})
	if f.err != nil {
		return nil, f.err
	}
	return f.plugins, nil
}

func (f *fakeArbiterClient) PluginDetails(_ context.Context, plugin string) (map[string]any, error) {
	f.calls = append(f.calls, fakeCall{name: "plugin_details", id: plugin})
	if f.err != nil {
		return nil, f.err
	}
	if payload, ok := f.pluginDetails[plugin]; ok {
		return payload, nil
	}
	return map[string]any{"id": plugin}, nil
}

func (f *fakeArbiterClient) PluginAccounts(_ context.Context, plugin string) (map[string]any, error) {
	f.calls = append(f.calls, fakeCall{name: "plugin_accounts", id: plugin})
	if f.err != nil {
		return nil, f.err
	}
	if payload, ok := f.pluginAccounts[plugin]; ok {
		return payload, nil
	}
	return map[string]any{"plugin": plugin, "accounts": []any{}}, nil
}

func (f *fakeArbiterClient) PluginAccount(_ context.Context, plugin string, account string) (map[string]any, error) {
	id := plugin + "/" + account
	f.calls = append(f.calls, fakeCall{name: "plugin_account", id: id})
	if f.err != nil {
		return nil, f.err
	}
	if payload, ok := f.pluginAccountDetails[id]; ok {
		return payload, nil
	}
	return map[string]any{"kind": "account", "plugin": plugin, "account": account}, nil
}

func (f *fakeArbiterClient) PluginPolicy(_ context.Context, plugin string, policy string) (map[string]any, error) {
	id := plugin + "/" + policy
	f.calls = append(f.calls, fakeCall{name: "plugin_policy", id: id})
	if f.err != nil {
		return nil, f.err
	}
	if payload, ok := f.pluginPolicies[id]; ok {
		return payload, nil
	}
	return map[string]any{"kind": "policy", "plugin": plugin, "policy": policy}, nil
}

func (f *fakeArbiterClient) PluginOperations(_ context.Context, plugin string) (map[string]any, error) {
	f.calls = append(f.calls, fakeCall{name: "plugin_operations", id: plugin})
	if f.err != nil {
		return nil, f.err
	}
	if payload, ok := f.pluginOperations[plugin]; ok {
		return payload, nil
	}
	return map[string]any{"operations": []any{}}, nil
}

func (f *fakeArbiterClient) OperationDetails(_ context.Context, operationID string) (map[string]any, error) {
	f.calls = append(f.calls, fakeCall{name: "operation_details", id: operationID})
	if f.err != nil {
		return nil, f.err
	}
	if payload, ok := f.operationDetails[operationID]; ok {
		return payload, nil
	}
	return map[string]any{"id": operationID}, nil
}

func (f *fakeArbiterClient) RunOperation(_ context.Context, operationID string, args map[string]any) (map[string]any, error) {
	f.calls = append(f.calls, fakeCall{name: "run_operation", id: operationID, arguments: args})
	if f.err != nil {
		return nil, f.err
	}
	if payload, ok := f.runResults[operationID]; ok {
		return payload, nil
	}
	return map[string]any{"result": map[string]any{}}, nil
}

const savedSelector = "AAAAAAAAAAAAAAAAAAAAAA"

func runNative(t *testing.T, home, config string, args ...string) cliResult {
	t.Helper()
	if config != "" {
		directory := filepath.Join(home, DefaultConfigDir)
		if err := os.MkdirAll(directory, 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(directory, DefaultClientConfigName), []byte(config), 0600); err != nil {
			t.Fatal(err)
		}
	}
	var stdout, stderr bytes.Buffer
	code := mainWith(nativeClients, args, &stdout, &stderr,
		func(string) (string, bool) { return "", false }, func() (string, error) { return home, nil })
	return cliResult{code, stdout.String(), stderr.String()}
}

// everyCommand reaches the server through each client constructor.
var everyCommand = map[string][]string{
	"info":          {"info", "server"},
	"plugins":       {"plugins"},
	"plugin":        {"plugins", "echo"},
	"accounts":      {"plugins", "echo", "accounts"},
	"account":       {"plugins", "echo", "account", "primary"},
	"policy":        {"plugins", "echo", "policy", "echo"},
	"op list":       {"op", "list"},
	"op list one":   {"op", "list", "echo"},
	"op desc":       {"op", "desc", "echo:send_message"},
	"op desc one":   {"op", "desc", "echo"},
	"op run":        {"op", "run", "echo:send_message", "--args", "{}"},
	"artifact get":  {"artifact", "get", "https://127.0.0.1:1/a?nonce=b", "--stdout"},
	"artifact save": {"artifact", "save", "https://127.0.0.1:1/a?nonce=b", "out"},
	"artifact temp": {"artifact", "with-temp", "https://127.0.0.1:1/a?nonce=b", "--", "cat", "{}"},
	"artifact in":   {"artifact", "with-stdin", "https://127.0.0.1:1/a?nonce=b", "--", "cat"},
}

func TestPrivateCommandsNeedTheActiveEnrollment(t *testing.T) {
	var connected atomic.Bool
	server := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { connected.Store(true) }))
	defer server.Close()
	for name, command := range everyCommand {
		for _, tt := range []struct{ name, active, want string }{
			{"none", "", "Run arbiter enrol."},
			{"not a selector", "first", "damaged or no longer valid"},
			{"no such record", savedSelector, "damaged or no longer valid"},
		} {
			t.Run(name+"/"+tt.name, func(t *testing.T) {
				home := t.TempDir()
				if tt.active != "" {
					directory := filepath.Join(home, DefaultConfigDir, "enrolled")
					if err := os.MkdirAll(directory, 0700); err != nil {
						t.Fatal(err)
					}
					if err := os.WriteFile(filepath.Join(directory, "active"), []byte(tt.active), 0600); err != nil {
						t.Fatal(err)
					}
				}
				want := tt.want
				if strings.HasPrefix(name, "artifact") {
					want = "cannot download artifacts"
				}
				got := runNative(t, home, "arbiter:\n  url: "+server.URL+"\n", command...)
				if got.code != 1 || got.stdout != "" || !strings.Contains(got.stderr, want) {
					t.Fatalf("code %d stdout %q stderr %q", got.code, got.stdout, got.stderr)
				}
			})
		}
	}
	if connected.Load() {
		t.Fatal("a command without a usable enrollment connected")
	}
}

// An account or a file can have any name. Nothing about the identity of the client
// is read between the operands of a command.
func TestNoOperandSelectsAnIdentity(t *testing.T) {
	for _, command := range []string{
		"plugins echo account enrollment=archive",
		"artifact save URL enrollment=archive",
		"info server enrollment=archive",
	} {
		options, remaining, err := parseGlobalOptions(strings.Fields(command))
		if err != nil || strings.Join(remaining, " ") != command || len(options.Overrides) != 0 {
			t.Fatalf("%q: remaining %v overrides %v: %v", command, remaining, options.Overrides, err)
		}
	}
}

// Only --config-dir decides which saved identity is used.
func TestConfigNameDoesNotChangeTheClientDirectory(t *testing.T) {
	home := t.TempDir()
	write := func(path, text string) {
		t.Helper()
		if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(text), 0600); err != nil {
			t.Fatal(err)
		}
	}
	other := filepath.Join(home, "other")
	for _, name := range []string{"client/main.yaml", "client/nested/main.yaml", "other/main.yaml"} {
		write(filepath.Join(home, name), "arbiter:\n  url: https://example.test\n")
	}
	write(filepath.Join(home, "client", "enrolled", "active"), savedSelector)
	// As an earlier development version saved it, beside a deeper file.
	write(filepath.Join(home, "old", "nested", "enrolled", "active"), savedSelector)
	write(filepath.Join(home, "old", "nested", "main.yaml"), "arbiter:\n  url: https://example.test\n")
	for _, tt := range []struct{ directory, name, want string }{
		{"client", "main", "damaged or no longer valid"},
		{"client", "nested/main", "damaged or no longer valid"},
		{"client", "../other/main", "damaged or no longer valid"},
		{"other", "main", "not enrolled"},
		{"other", "../client/main", "not enrolled"},
		{"old", "nested/main", "not enrolled"},
		{"old/nested", "main", "damaged or no longer valid"},
	} {
		directory := filepath.Join(home, tt.directory)
		var stdout, stderr bytes.Buffer
		code := mainWith(nativeClients, []string{"--config-dir", directory, "--config-name", tt.name, "info", "server"}, &stdout, &stderr,
			func(string) (string, bool) { return "", false }, func() (string, error) { return home, nil })
		if code != 1 || !strings.Contains(stderr.String(), tt.want) {
			t.Errorf("%+v: %d %s", tt, code, stderr.String())
		}
	}
	// The enrollment command keeps its private files there too.
	previous := openEnrollmentTerminal
	defer func() { openEnrollmentTerminal = previous }()
	openEnrollmentTerminal = func() (*os.File, *os.File, error) {
		in, _, err := os.Pipe()
		return in, in, err
	}
	var stdout, stderr bytes.Buffer
	LegacyMain([]string{"--config-dir", other, "--config-name", "../client/main", "arbiter.connect_timeout=1s", "enrol", "url=https://127.0.0.1:1", "name=test"}, &stdout, &stderr,
		func(string) (string, bool) { return "", false }, func() (string, error) { return home, nil })
	if _, err := os.Stat(filepath.Join(other, "provisional")); err != nil {
		t.Fatal(err, stderr.String())
	}
	if _, err := os.Stat(filepath.Join(home, "client", "provisional")); !os.IsNotExist(err) {
		t.Fatal("the enrollment followed the configuration file", err)
	}
}

// TestPythonNativeCommands runs every command against the real private server.
// Its outer address is a relay, because no product route serves it yet. The
// address has a path, as behind a proxy that serves more than one server.
func TestPythonNativeCommands(t *testing.T) {
	path := os.Getenv("ARBITER_TEST_NATIVE_COMMANDS")
	if path == "" {
		t.Skip("Python server is not running")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var input struct {
		URL, Path, Directory string
		Commands             [][]string
		Code                 []int
		Stdout, Stderr       []string
	}
	if err := json.Unmarshal(raw, &input); err != nil {
		t.Fatal(err)
	}
	target, err := url.Parse(input.URL)
	if err != nil {
		t.Fatal(err)
	}
	const prefix = "/gateway"
	relay := httputil.NewSingleHostReverseProxy(target)
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.TLSClientConfig = &tls.Config{InsecureSkipVerify: true}
	relay.Transport = transport
	direct := relay.Director
	relay.Director = func(r *http.Request) {
		if r.URL.Path != prefix+"/api/v1/native/api" {
			t.Errorf("request outside the private connection: %s", r.URL.Path)
		}
		direct(r)
		r.URL.Path = input.Path
	}
	outer := httptest.NewTLSServer(relay)
	defer outer.Close()
	outer.URL += prefix
	for i, command := range input.Commands {
		args := append([]string{"--config-dir", input.Directory, "arbiter.url=" + outer.URL}, command...)
		got := runNative(t, t.TempDir(), "", args...)
		if got.code != input.Code[i] || !strings.Contains(got.stdout, input.Stdout[i]) || !strings.Contains(got.stderr, input.Stderr[i]) ||
			(input.Stderr[i] == "") != (got.stderr == "") {
			t.Errorf("%v: code %d stdout %q stderr %q", command, got.code, got.stdout, got.stderr)
		}
	}
	// No download asks for anything, also with a usable enrollment. The relay
	// reports every request outside the private connection.
	file := outer.URL + "/api/v1/artifacts/a?nonce=b"
	saved := filepath.Join(t.TempDir(), "file")
	for _, command := range [][]string{
		{"get", file, "--stdout"},
		{"save", file, saved},
		{"with-temp", file, "--", "no-such-child", "{}"},
		{"with-stdin", file, "--", "no-such-child"},
	} {
		got := runNative(t, t.TempDir(), "", append([]string{"--config-dir", input.Directory, "artifact"}, command...)...)
		if got.code != 1 || got.stdout != "" || !strings.Contains(got.stderr, "cannot download artifacts") {
			t.Errorf("%v: code %d stdout %q stderr %q", command, got.code, got.stdout, got.stderr)
		}
	}
	if _, err := os.Stat(saved); !os.IsNotExist(err) {
		t.Errorf("a refused download left a file: %v", err)
	}
}

func TestOneCommandUsesOneClient(t *testing.T) {
	for _, command := range [][]string{{"info", "server"}, {"plugins"}, {"plugins", "echo"}} {
		fake := installFakeArbiterClient(t)
		fake.pluginDetails["echo"] = map[string]any{"id": "echo"}
		got := runTestCLI(command...)
		if got.code != 0 || fake.built != 1 {
			t.Fatalf("%v: code %d stderr %q, %d clients", command, got.code, got.stderr, fake.built)
		}
	}
}

// A failure of the private connection is printed with its own text. Only a
// timeout keeps the existing message about the outcome.
func TestPrivateFailuresArePrintedExactly(t *testing.T) {
	late := func() error { return lateError{} }()
	for _, tt := range []struct {
		name  string
		reply func() (*http.Response, error)
		want  string
	}{
		{"unavailable", fails(identity.ErrNativeUnavailable), identity.ErrNativeUnavailable.Error()},
		{"untrusted", fails(identity.ErrNativeUntrusted), identity.ErrNativeUntrusted.Error()},
		{"refused", fails(identity.NativeRefusal{StatusCode: 503}), identity.NativeRefusal{StatusCode: 503}.Error()},
		{"no reply", fails(identity.NativeNoReply{Sent: true}), identity.NativeNoReply{Sent: true}.Error()},
		{"cut reply", replies(200, `{"result": `, io.ErrUnexpectedEOF), string(errPrivateReply)},
		{"redirect", replies(307, "", io.EOF), string(errPrivateRedirect)},
		{"redirect to nowhere", redirects("http://[broken"), string(errPrivateRedirect)},
		{"redirect without a target", redirects(""), string(errPrivateRedirect)},
		{"timeout", fails(late), "late; operation outcome may be unknown."},
		{"late reply", replies(200, `{"result": `, late), "late; operation outcome may be unknown."},
		{"refusal by the API", replies(404, `{"error":{"code":"not_found","message":"Not found."}}`, io.EOF), "Not found."},
	} {
		t.Run(tt.name, func(t *testing.T) {
			client := withPrivateErrors(&http.Client{Transport: roundTrip(tt.reply)})
			_, err := arbiterhttp.NewClientWithHTTP("https://server.test", client).RunOperation(context.Background(), "echo:send", nil)
			for _, format := range []outputFormat{"", outputJSON} {
				var text bytes.Buffer
				printClientError(&errorWriter{&text, format}, err, "tool")
				if !strings.Contains(text.String(), tt.want) || strings.Contains(text.String(), "server.test") ||
					strings.Count(text.String(), "outcome") > strings.Count(tt.want, "outcome") {
					t.Fatalf("%q does not say %q", text.String(), tt.want)
				}
			}
		})
	}
}

type lateError struct{}

func (lateError) Error() string         { return "late" }
func (lateError) PublicMessage() string { return "late" }
func (lateError) Timeout() bool         { return true }

type roundTrip func() (*http.Response, error)

func (f roundTrip) RoundTrip(*http.Request) (*http.Response, error) { return f() }

func fails(err error) func() (*http.Response, error) {
	return func() (*http.Response, error) { return nil, err }
}

func replies(status int, text string, end error) func() (*http.Response, error) {
	return func() (*http.Response, error) {
		body := io.MultiReader(strings.NewReader(text), readError{end})
		header := http.Header{"Location": {"https://server.test/elsewhere"}}
		return &http.Response{StatusCode: status, Header: header, Body: io.NopCloser(body)}, nil
	}
}

// redirects never ends its body, so a reader of the rest would not return.
func redirects(target string) func() (*http.Response, error) {
	return func() (*http.Response, error) {
		header := http.Header{}
		if target != "" {
			header.Set("Location", target)
		}
		return &http.Response{StatusCode: 302, Header: header, Body: io.NopCloser(readError{errors.New("read a redirect")})}, nil
	}
}

type readError struct{ err error }

func (r readError) Read([]byte) (int, error) { return 0, r.err }
