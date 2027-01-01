package identity

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gorilla/websocket"
	"github.com/omry/arbiter/client/go-cli/internal/arbiterhttp"
)

const streamSize = 1 << 20

// dialStream opens a private ordinary stream. The outer certificate is not
// checked. It has no limits, so the carrier alone has to hold the peer back.
func dialStream(ctx context.Context, url string, config *tls.Config) (*tls.Conn, error) {
	dialer := websocket.Dialer{TLSClientConfig: &tls.Config{InsecureSkipVerify: true}}
	socket, response, err := dialer.DialContext(ctx, url, nil)
	if err != nil {
		return nil, err
	}
	response.Body.Close()
	stream := tls.Client(&controlSocket{Conn: socket}, config)
	if deadline, ok := ctx.Deadline(); ok {
		if err := stream.SetDeadline(deadline); err != nil {
			socket.Close()
			return nil, err
		}
	}
	if err := stream.HandshakeContext(ctx); err != nil {
		socket.Close()
		return nil, err
	}
	return stream, nil
}

func pattern(seed byte) []byte {
	data := make([]byte, streamSize)
	for i := range data {
		data[i] = byte(i>>8) ^ byte(i) ^ seed
	}
	return data
}

// TestPythonStreamPeer moves 1 MiB each way through the real Python carrier.
func TestPythonStreamPeer(t *testing.T) {
	path := os.Getenv("ARBITER_TEST_STREAM")
	if path == "" {
		t.Skip("Python stream peer is not running")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal("invalid public fixture")
	}
	var input struct {
		URL, Mode, ServerID    string
		Authority, Access, Key []byte
	}
	if json.Unmarshal(raw, &input) != nil {
		t.Fatal("invalid public fixture")
	}
	key, err := x509.ParsePKCS8PrivateKey(input.Key)
	if err != nil {
		t.Fatal("invalid public fixture")
	}
	n := &NativeIdentity{ServerID: input.ServerID, authority: input.Authority,
		access: input.Access, material: &Provisional{access: key.(*ecdsa.PrivateKey)}}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	stream, err := dialStream(ctx, input.URL, n.tlsConfig())
	if input.Mode == "wrong-server" {
		if err == nil {
			t.Fatal("wrong server accepted")
		}
		return
	}
	if err != nil {
		t.Fatal(err)
	}
	defer stream.NetConn().(*controlSocket).Close()

	var burst sync.WaitGroup
	refused := make(chan bool, 40)
	if input.Mode == "handshakes" {
		for range 40 {
			burst.Add(1)
			go func() {
				defer burst.Done()
				other, err := dialStream(ctx, input.URL, n.tlsConfig())
				refused <- err != nil
				if err == nil {
					other.NetConn().(*controlSocket).Close()
				}
			}()
		}
	}
	if input.Mode == "refused" || input.Mode == "wrong-key" {
		// TLS 1.3 lets the client finish first. The refusal ends the connection.
		if _, err := stream.Read(make([]byte, 1)); err == nil || errors.Is(err, io.EOF) {
			t.Fatal("refused client got an answer or a clean close: ", err)
		}
		return
	}
	// No pacing: the carrier alone has to slow this down.
	if _, err := stream.Write(pattern(1)); err != nil {
		t.Fatal("upload failed: ", err)
	}
	if err := stream.CloseWrite(); err != nil {
		t.Fatal("upload close failed: ", err)
	}
	received, hash, buffer := 0, sha256.New(), make([]byte, 32768)
	for {
		n, err := stream.Read(buffer)
		received += n
		hash.Write(buffer[:n])
		if input.Mode == "slow-client" && received%(4*len(buffer)) < n {
			time.Sleep(20 * time.Millisecond)
		}
		if err == nil {
			continue
		}
		if input.Mode == "abort" {
			if errors.Is(err, io.EOF) || received >= streamSize {
				t.Fatal("aborted stream looked complete")
			}
			return
		}
		// This server ends its stream with a TLS close notification. How the
		// product tells that from a cut carrier is in native_transport_test.go.
		if err != io.EOF {
			t.Fatal("download failed after ", received, " bytes: ", err)
		}
		break
	}
	want := sha256.Sum256(pattern(2))
	if received != streamSize || !bytes.Equal(hash.Sum(nil), want[:]) {
		t.Fatal("download mismatch after ", received, " bytes")
	}
	burst.Wait()
	if input.Mode == "handshakes" {
		count := 0
		for range cap(refused) {
			if <-refused {
				count++
			}
		}
		if count == 0 {
			t.Fatal("no handshake was refused")
		}
	}
	t.Log("Python-Go stream peer passed")
}

// slowBody is a request body that arrives in small, late pieces.
type slowBody struct {
	text        string
	piece, left int
	pause       time.Duration
	begun       bool
}

func (b *slowBody) Read(p []byte) (int, error) {
	if b.left == 0 {
		return 0, io.EOF
	}
	if b.begun {
		time.Sleep(b.pause)
	}
	b.begun = true
	n := min(len(p), b.piece, b.left)
	if b.text != "" {
		copy(p, b.text[len(b.text)-b.left:][:n])
	} else {
		copy(p, strings.Repeat("x", n))
	}
	b.left -= n
	return n, nil
}

// TestPythonNativeHTTPPeer sends HTTP to the real Python carrier and TLS pump.
func TestPythonNativeHTTPPeer(t *testing.T) {
	path := os.Getenv("ARBITER_TEST_NATIVE_HTTP")
	if path == "" {
		t.Skip("Python HTTP peer is not running")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal("invalid public fixture")
	}
	var input struct {
		URL, Path, Mode, ServerID, Directory, Selector, Secret, Account string
		Authority, Access, Key                                          []byte
	}
	if json.Unmarshal(raw, &input) != nil {
		t.Fatal("invalid public fixture")
	}
	var n *NativeIdentity
	if input.Selector != "" {
		n, err = LoadNativeIdentity(input.Directory, input.Selector, time.Now().UTC())
		if err != nil {
			t.Fatal(err)
		}
	} else {
		key, err := x509.ParsePKCS8PrivateKey(input.Key)
		if err != nil {
			t.Fatal("invalid public fixture")
		}
		n = &NativeIdentity{ServerID: input.ServerID, authority: input.Authority,
			access: input.Access, material: &Provisional{access: key.(*ecdsa.PrivateKey)}}
	}
	if input.Mode == "receipts-until-denied" {
		// As ReconcileEnrollment does, but the server has moved since enrollment.
		material, prepared, err := loadPrepared(filepath.Join(input.Directory, "enrolled"), input.Selector, time.Now().UTC(), true)
		if err != nil {
			t.Fatal(err)
		}
		fetch := func() bool {
			stream, err := DialControl(context.Background(), input.URL,
				PairingServer{ServerID: n.ServerID, AuthorityDER: n.authority}, 10*time.Second)
			if err != nil {
				t.Fatal(err)
			}
			defer stream.Close()
			request, err := receiptRequest(material, prepared, stream.Exporter())
			if err != nil {
				t.Fatal(err)
			}
			reply, err := stream.Exchange(request)
			return err == nil && bytes.Equal(reply, prepared.raw)
		}
		received := 0
		for fetch() {
			received++
		}
		if received == 0 {
			t.Fatal("no receipt before the denial")
		}
		for range 3 {
			if fetch() {
				t.Fatal("receipt after the denial")
			}
		}
		return
	}
	client := arbiterhttp.NewPrivateHTTPClient(func(ctx context.Context) (net.Conn, error) {
		return n.dial(ctx, input.URL, input.Path)
	})
	budgets := func(connect, response, idle time.Duration) {
		arbiterhttp.ConfigureTimeouts(client, connect, response, idle)
	}
	api := arbiterhttp.NewClientWithHTTP(input.URL, client)
	send := func() error {
		reply, err := api.RunOperation(context.Background(), "smtp:send_email", map[string]any{"body": input.Secret})
		if err == nil && reply["seen"] != input.Secret {
			t.Fatal("wrong reply")
		}
		return err
	}
	download := func() (int, error) {
		response, err := client.Get(input.URL + "/api/v1/artifacts/one")
		if err != nil {
			return 0, err
		}
		defer response.Body.Close()
		data, err := io.ReadAll(response.Body)
		return len(data), err
	}
	timedOut := func(err error, phase string) {
		t.Helper()
		if err == nil || !errors.Is(err, context.DeadlineExceeded) || !strings.Contains(err.Error(), phase+" timeout") {
			t.Fatal("expected ", phase, " timeout: ", err)
		}
	}
	var none NativeNoReply
	started := time.Now()
	switch input.Mode {
	case "ok":
		for range 2 {
			if err := send(); err != nil {
				t.Fatal(err)
			}
		}
	case "wrong-server":
		if err := send(); !errors.Is(err, ErrNativeUntrusted) {
			t.Fatal(err)
		}
	case "refused":
		// The client finishes its handshake before the server refuses it.
		if err := send(); !errors.As(err, &none) || none.Closed {
			t.Fatal(err)
		}
	case "notify", "abrupt", "proxy-close":
		if err := send(); !errors.As(err, &none) || none != (NativeNoReply{Closed: input.Mode == "notify", Sent: true}) {
			t.Fatal(err)
		}
	case "connect":
		// The outer connection is complete. The inner server never answers.
		budgets(2*time.Second, time.Minute, time.Minute)
		timedOut(send(), "connection")
	case "silent-body", "drip-body":
		// The server's own deadline ends this, whatever the client still sends.
		body := &slowBody{piece: 1, pause: 100 * time.Millisecond, left: 100_000}
		if input.Mode == "silent-body" {
			// Go waits for this read before it reports the closed connection.
			body.pause = 5 * time.Second
		}
		_, err := client.Post(input.URL+"/api/v1/operations/smtp:send_email", "application/json", body)
		if !errors.As(err, &none) || none != (NativeNoReply{Sent: true}) {
			t.Fatal(err)
		}
		if took := time.Since(started); took < 1500*time.Millisecond || took > 12*time.Second {
			t.Fatal("ended after ", took)
		}
	case "slow-upload":
		// 1 MiB, the largest request, takes longer than the old lifetime.
		budgets(10*time.Second, 60*time.Second, time.Minute)
		head, tail := `{"args":{"body":"`, `"}}`
		text := head + strings.Repeat("x", 1<<20-len(head)-len(tail)) + tail
		body := &slowBody{text: text, piece: 1 << 15, pause: 370 * time.Millisecond, left: len(text)}
		request, err := http.NewRequest(http.MethodPost, input.URL+"/api/v1/operations/smtp:send_email", body)
		if err != nil {
			t.Fatal(err)
		}
		request.ContentLength = int64(len(text))
		response, err := client.Do(request)
		if err != nil {
			t.Fatal(err)
		}
		reply, err := io.ReadAll(response.Body)
		response.Body.Close()
		if err != nil || response.StatusCode != 200 || len(reply) < 1<<20-100 || time.Since(started) < 11*time.Second {
			t.Fatal("slow upload failed: ", response.StatusCode, len(reply), err)
		}
		started = time.Now()
	case "granted", "hidden", "no-access":
		reply, err := api.RunOperation(context.Background(), "echo:send",
			map[string]any{"account": input.Account, "text": input.Secret})
		result, _ := reply["result"].(map[string]any)
		var refused arbiterhttp.APIError
		switch {
		case input.Mode == "granted" && err == nil && result["sent"] == input.Secret:
		case input.Mode == "hidden" && errors.As(err, &refused) && refused.StatusCode == 404 && refused.Code == "not_found":
		case input.Mode == "no-access" && errors.As(err, &none) && none.Sent:
		default:
			t.Fatal("unexpected result: ", reply, err)
		}
	case "several-cut":
		// The server takes the access away while all of these calls run.
		results := make(chan error)
		for range 3 {
			go func() {
				_, err := api.RunOperation(context.Background(), "echo:send",
					map[string]any{"account": input.Account, "text": "blocked"})
				results <- err
			}()
		}
		for range 3 {
			if err := <-results; !errors.As(err, &none) || none != (NativeNoReply{Sent: true}) {
				t.Error("unexpected result: ", err)
			}
		}
	case "large-cut":
		// The server takes the access away in the middle of this reply.
		reply, err := api.RunOperation(context.Background(), "echo:send",
			map[string]any{"account": input.Account, "text": strings.Repeat("r", 500_000)})
		if err == nil || reply != nil {
			t.Fatal("cut reply looked complete: ", err)
		}
	case "accounts":
		// Exactly the granted accounts, although the server has more.
		listed, err := api.PluginAccounts(context.Background(), "echo")
		if err != nil {
			t.Fatal(err)
		}
		var names []string
		accounts, _ := listed["accounts"].([]any)
		for _, each := range accounts {
			account, _ := each.(map[string]any)
			name, _ := account["account"].(string)
			names = append(names, name)
		}
		if strings.Join(names, ",") != input.Account {
			t.Fatal("wrong accounts: ", listed)
		}
	case "no-file":
		// The operation runs, but the server has no way to return a file.
		_, err := api.RunOperation(context.Background(), "echo:send",
			map[string]any{"account": input.Account, "text": "a file"})
		var refused arbiterhttp.APIError
		if !errors.As(err, &refused) || refused.StatusCode != 403 || refused.Fields["domain_code"] != "artifact_unavailable" {
			t.Fatal("unexpected result: ", err)
		}
		details, err := api.OperationDetails(context.Background(), "echo:send")
		if err != nil {
			t.Fatal(err)
		}
		policy, _ := details["artifact_policy"].(map[string]any)
		if policy["available"] != false {
			t.Fatal("wrong policy: ", details)
		}
	case "shown", "nothing-shown":
		// What the client can ask before it knows any name.
		listed, err := api.Plugins(context.Background())
		if err != nil {
			t.Fatal(err)
		}
		plugins, _ := listed["plugins"].([]any)
		if input.Mode == "nothing-shown" && len(plugins) != 0 || input.Mode == "shown" && len(plugins) != 1 {
			t.Fatal("wrong plugins: ", listed)
		}
		_, details := api.PluginDetails(context.Background(), "echo")
		_, accounts := api.PluginAccounts(context.Background(), "echo")
		_, account := api.PluginAccount(context.Background(), "echo", "primary")
		_, policy := api.PluginPolicy(context.Background(), "echo", "primary_policy")
		_, operations := api.PluginOperations(context.Background(), "echo")
		_, operation := api.OperationDetails(context.Background(), "echo:send")
		for _, err := range []error{details, accounts, account, policy, operations, operation} {
			var refused arbiterhttp.APIError
			if input.Mode == "shown" && err != nil || input.Mode == "nothing-shown" && (!errors.As(err, &refused) || refused.StatusCode != 404 || refused.Code != "not_found") {
				t.Fatal("unexpected discovery: ", err)
			}
		}
	case "early-reply":
		// The server answers without reading most of this body.
		large := map[string]any{"body": strings.Repeat("x", 900_000)}
		for range 5 {
			_, err := api.RunOperation(context.Background(), "smtp:send_email", large)
			var refused arbiterhttp.APIError
			if !errors.As(err, &refused) || refused.StatusCode != 404 || len(refused.Message) != 60_000 {
				t.Fatal("early reply lost: ", err)
			}
		}
	case "long-call":
		// The call takes longer than the connect budget.
		budgets(3*time.Second, 20*time.Second, time.Minute)
		if err := send(); err != nil {
			t.Fatal(err)
		}
	case "cancel":
		canceled, cancel := context.WithCancel(context.Background())
		time.AfterFunc(2*time.Second, cancel)
		_, err := api.RunOperation(canceled, "smtp:send_email", map[string]any{"body": input.Secret})
		if !errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
			t.Fatal(err)
		}
	case "first-header":
		budgets(10*time.Second, time.Second, time.Minute)
		timedOut(send(), "API response")
		budgets(10*time.Second, 0, time.Second)
		_, err := download()
		timedOut(err, "download inactivity")
	case "idle":
		budgets(10*time.Second, 0, 2*time.Second)
		size, err := download()
		timedOut(err, "download inactivity")
		if size == 0 {
			t.Fatal("no part arrived before the stall")
		}
	case "progress":
		budgets(10*time.Second, 0, 2*time.Second)
		size, err := download()
		if err != nil || size != 12*1024 || time.Since(started) < 4*time.Second {
			t.Fatal("progressing download failed: ", size, err)
		}
	case "cut-body":
		budgets(10*time.Second, 0, 10*time.Second)
		if size, err := download(); err == nil || size == 0 {
			t.Fatal("cut download looked complete: ", size, err)
		}
	default:
		t.Fatal("unknown mode")
	}
	if time.Since(started) > 15*time.Second {
		t.Fatal("too slow")
	}
	t.Log("Python-Go HTTP peer passed")
}
