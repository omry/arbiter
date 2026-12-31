package arbiterhttp

import (
	"bytes"
	"context"
	"encoding/pem"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (fn roundTripFunc) RoundTrip(req *http.Request) (*http.Response, error) {
	return fn(req)
}

func TestClientProgressiveDiscoveryAndInvocation(t *testing.T) {
	var requests []string
	var runBody string
	client := NewClientWithHTTP(
		"http://arbiter.test",
		&http.Client{
			Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
				requests = append(requests, req.Method+" "+req.URL.Path)
				switch req.Method + " " + req.URL.Path {
				case "GET /api/v1/info":
					return jsonResponse(200, `{"name":"arbiter","version":"1.2.3"}`), nil
				case "GET /api/v1/plugins":
					return jsonResponse(200, `{"plugins":[{"id":"smtp","summary":"Send mail"}]}`), nil
				case "GET /api/v1/plugins/smtp":
					return jsonResponse(200, `{"id":"smtp","summary":"Send mail"}`), nil
				case "GET /api/v1/plugins/smtp/accounts":
					return jsonResponse(200, `{"plugin":"smtp","accounts":[{"account":"bot"}]}`), nil
				case "GET /api/v1/plugins/smtp/accounts/bot":
					return jsonResponse(200, `{"kind":"account","plugin":"smtp","account":"bot"}`), nil
				case "GET /api/v1/plugins/smtp/policies/bot_policy":
					return jsonResponse(200, `{"kind":"policy","plugin":"smtp","policy":"bot_policy"}`), nil
				case "GET /api/v1/plugins/smtp/operations":
					return jsonResponse(200, `{"plugin":"smtp","operations":[{"id":"smtp:send_email"}]}`), nil
				case "GET /api/v1/operations/smtp:send_email":
					return jsonResponse(200, `{"id":"smtp:send_email","input_schema":{"type":"object"}}`), nil
				case "POST /api/v1/operations/smtp:send_email":
					body, err := io.ReadAll(req.Body)
					if err != nil {
						t.Fatal(err)
					}
					runBody = string(body)
					return jsonResponse(200, `{"result":{"ok":true},"artifacts":[],"warnings":[]}`), nil
				default:
					t.Fatalf("unexpected request: %s %s", req.Method, req.URL.Path)
				}
				return nil, nil
			}),
		},
	)

	info, err := client.Info(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	plugins, err := client.Plugins(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	plugin, err := client.PluginDetails(context.Background(), "smtp")
	if err != nil {
		t.Fatal(err)
	}
	accounts, err := client.PluginAccounts(context.Background(), "smtp")
	if err != nil {
		t.Fatal(err)
	}
	account, err := client.PluginAccount(context.Background(), "smtp", "bot")
	if err != nil {
		t.Fatal(err)
	}
	policy, err := client.PluginPolicy(context.Background(), "smtp", "bot_policy")
	if err != nil {
		t.Fatal(err)
	}
	operations, err := client.PluginOperations(context.Background(), "smtp")
	if err != nil {
		t.Fatal(err)
	}
	details, err := client.OperationDetails(context.Background(), "smtp:send_email")
	if err != nil {
		t.Fatal(err)
	}
	result, err := client.RunOperation(
		context.Background(),
		"smtp:send_email",
		map[string]any{"account": "bot"},
	)
	if err != nil {
		t.Fatal(err)
	}

	if info["name"] != "arbiter" {
		t.Fatalf("unexpected info payload: %#v", info)
	}
	if len(plugins["plugins"].([]any)) != 1 {
		t.Fatalf("unexpected plugins payload: %#v", plugins)
	}
	if plugin["id"] != "smtp" {
		t.Fatalf("unexpected plugin payload: %#v", plugin)
	}
	if len(accounts["accounts"].([]any)) != 1 {
		t.Fatalf("unexpected accounts payload: %#v", accounts)
	}
	if account["account"] != "bot" {
		t.Fatalf("unexpected account payload: %#v", account)
	}
	if policy["policy"] != "bot_policy" {
		t.Fatalf("unexpected policy payload: %#v", policy)
	}
	if operations["plugin"] != "smtp" {
		t.Fatalf("unexpected operations payload: %#v", operations)
	}
	if details["id"] != "smtp:send_email" {
		t.Fatalf("unexpected operation details payload: %#v", details)
	}
	if result["result"].(map[string]any)["ok"] != true {
		t.Fatalf("unexpected run payload: %#v", result)
	}
	if runBody != `{"args":{"account":"bot"}}` {
		t.Fatalf("unexpected run body: %s", runBody)
	}
	expectedRequests := strings.Join([]string{
		"GET /api/v1/info",
		"GET /api/v1/plugins",
		"GET /api/v1/plugins/smtp",
		"GET /api/v1/plugins/smtp/accounts",
		"GET /api/v1/plugins/smtp/accounts/bot",
		"GET /api/v1/plugins/smtp/policies/bot_policy",
		"GET /api/v1/plugins/smtp/operations",
		"GET /api/v1/operations/smtp:send_email",
		"POST /api/v1/operations/smtp:send_email",
	}, "\n")
	if strings.Join(requests, "\n") != expectedRequests {
		t.Fatalf("unexpected requests:\n%s", strings.Join(requests, "\n"))
	}
}

func TestClientMapsErrorEnvelope(t *testing.T) {
	client := NewClientWithHTTP(
		"http://arbiter.test",
		&http.Client{
			Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
				return jsonResponse(
					400,
					`{"error":{"code":"validation_error","message":"account is required"}}`,
				), nil
			}),
		},
	)

	_, err := client.OperationDetails(context.Background(), "smtp:send_email")
	if err == nil {
		t.Fatal("expected error")
	}
	apiErr, ok := err.(APIError)
	if !ok {
		t.Fatalf("expected APIError, got %T", err)
	}
	if apiErr.StatusCode != 400 || apiErr.Code != "validation_error" {
		t.Fatalf("unexpected API error: %#v", apiErr)
	}
	if !strings.Contains(err.Error(), "account is required") {
		t.Fatalf("unexpected error message: %v", err)
	}
}

func TestClientPreservesPluginErrorFields(t *testing.T) {
	err := decodeError(500, []byte(`{"error":{"code":"partial_failure","plugin":"smtp","domain_code":"sent_copy_failed","message":"Sent copy failed.","details":{"steps":{"smtp_submission":"succeeded","sent_copy":"failed"}},"retry":{"transient":"unknown","replay":"unsafe"}}}`)).(APIError)
	if err.Fields["plugin"] != "smtp" || err.Fields["domain_code"] != "sent_copy_failed" || err.Fields["details"] == nil || err.Fields["retry"] == nil {
		t.Fatalf("lost structured fields: %#v", err)
	}
}

func TestInvalidErrorResponseDoesNotExposeBody(t *testing.T) {
	for _, body := range []string{
		"password=secret",
		`{"error":{"code":"plugin_error","message":"Fixture failure."}} {"password":"secret"}`,
	} {
		err := decodeError(500, []byte(body)).(APIError)
		if err.Code != "invalid_response" || strings.Contains(err.Error(), "secret") {
			t.Fatalf("invalid body accepted or exposed: %v", err)
		}
	}
}

func TestInsecureTLSClientDisablesCertificateVerification(t *testing.T) {
	client := NewClientInsecureTLS("https://arbiter.test")

	transport, ok := client.http.Transport.(*TimeoutTransport).Base.(*http.Transport)
	if !ok {
		t.Fatalf("expected HTTP transport, got %T", client.http.Transport)
	}
	if transport.TLSClientConfig == nil {
		t.Fatal("expected TLS client config")
	}
	if !transport.TLSClientConfig.InsecureSkipVerify {
		t.Fatal("expected InsecureSkipVerify")
	}
}

func TestTLSCAFileTrustsSelfSignedServer(t *testing.T) {
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/info" {
			t.Fatalf("unexpected request path: %s", r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"name":"arbiter"}`))
	}))
	defer server.Close()

	certPath := filepath.Join(t.TempDir(), "arbiter.crt")
	certPEM := pem.EncodeToMemory(&pem.Block{
		Type:  "CERTIFICATE",
		Bytes: server.Certificate().Raw,
	})
	if err := os.WriteFile(certPath, certPEM, 0o644); err != nil {
		t.Fatal(err)
	}
	client, err := NewClientWithTLSCAFile(server.URL, certPath)
	if err != nil {
		t.Fatal(err)
	}

	info, err := client.Info(context.Background())

	if err != nil {
		t.Fatal(err)
	}
	if info["name"] != "arbiter" {
		t.Fatalf("unexpected info payload: %#v", info)
	}
}

func jsonResponse(statusCode int, body string) *http.Response {
	return &http.Response{
		StatusCode: statusCode,
		Header:     http.Header{"Content-Type": []string{"application/json"}},
		Body:       io.NopCloser(bytes.NewBufferString(body)),
	}
}

// privateClient dials a plain test server as if it were a verified connection.
func privateClient(handler http.HandlerFunc) (*http.Client, *atomic.Int32, func()) {
	server := httptest.NewServer(handler)
	dials := new(atomic.Int32)
	client := NewPrivateHTTPClient(func(ctx context.Context) (net.Conn, error) {
		dials.Add(1)
		return (&net.Dialer{}).DialContext(ctx, "tcp", server.Listener.Addr().String())
	})
	return client, dials, server.Close
}

func TestPrivateClientUsesOneConnectionPerRequest(t *testing.T) {
	t.Setenv("HTTPS_PROXY", "http://127.0.0.1:1")
	client, dials, stop := privateClient(func(w http.ResponseWriter, r *http.Request) {
		if !r.Close {
			t.Error("request keeps the connection")
		}
		_, _ = io.WriteString(w, `{"ok":true}`)
	})
	defer stop()
	api := NewClientWithHTTP("https://arbiter.test", client)
	for range 2 {
		if _, err := api.Info(context.Background()); err != nil {
			t.Fatal(err)
		}
	}
	if dials.Load() != 2 {
		t.Fatal("connections: ", dials.Load())
	}
}

func TestPrivateClientNeverRepeatsOrRedirects(t *testing.T) {
	for _, mode := range []string{"redirect", "closed"} {
		var calls atomic.Int32
		client, dials, stop := privateClient(func(w http.ResponseWriter, r *http.Request) {
			calls.Add(1)
			if mode == "redirect" {
				http.Redirect(w, r, "https://arbiter.test/other", http.StatusTemporaryRedirect)
				return
			}
			conn, _, err := w.(http.Hijacker).Hijack()
			if err != nil {
				t.Error(err)
				return
			}
			conn.Close()
		})
		api := NewClientWithHTTP("https://arbiter.test", client)
		_, get := api.Info(context.Background())
		_, post := api.RunOperation(context.Background(), "smtp:send_email", map[string]any{})
		stop()
		if get == nil || post == nil || errors.Is(get, errPrivateRedirect) != (mode == "redirect") ||
			errors.Is(post, errPrivateRedirect) != (mode == "redirect") {
			t.Fatal(mode, get, post)
		}
		if calls.Load() != 2 || dials.Load() != 2 {
			t.Fatal(mode, " was repeated: ", calls.Load(), dials.Load())
		}
	}
}

func TestPrivateClientRefusesPlainURL(t *testing.T) {
	client, dials, stop := privateClient(func(http.ResponseWriter, *http.Request) {
		t.Error("plain request sent")
	})
	defer stop()
	plain := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Error("plain request sent")
	}))
	defer plain.Close()
	// The command sets its configured budgets after it has built the client.
	ConfigureTimeouts(client, time.Second, time.Second, time.Second)
	if _, err := client.Get(plain.URL); !errors.Is(err, errPrivateOnly) || dials.Load() != 0 {
		t.Fatal("plain connection used", err)
	}
}
