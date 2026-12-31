package identity

import (
	"bufio"
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/asn1"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"
	"github.com/omry/arbiter/client/go-cli/internal/arbiterhttp"
)

func TestNativeIdentityNeedsCompleteCurrentEnrollment(t *testing.T) {
	const year = 366 * 24 * time.Hour
	for _, mode := range []string{"current", "expired-portable", "expired-access", "future-access", "prepared-only", "linked", "changed"} {
		t.Run(mode, func(t *testing.T) {
			portableAgo, accessAgo, domain := time.Duration(0), time.Duration(0), "enrolled"
			switch mode {
			case "expired-portable":
				portableAgo = year
			case "expired-access":
				accessAgo = year
			case "future-access":
				accessAgo = -time.Hour
			case "prepared-only":
				domain = "prepared"
			}
			p, raw, now := portableFixture(t, portableAgo, accessAgo)
			if mode == "changed" {
				raw = bytes.Clone(raw)
				// One byte of the access certificate, which its signature covers.
				at := bytes.LastIndex(raw, []byte(Access))
				raw[at] ^= 1
			}
			root := custodyTestDir(t)
			savePortableFixture(t, p, raw, root, domain)
			if mode == "linked" {
				final, pending, _ := custodyNames(filepath.Join(root, domain), p.record.Selector)
				if err := os.Link(final, pending); err != nil {
					t.Fatal(err)
				}
			}
			n, err := LoadNativeIdentity(root, p.record.Selector, now)
			// The portable certificate is history once enrollment is complete.
			if want := mode == "current" || mode == "expired-portable"; (err == nil) != want {
				t.Fatal("native identity", mode, err)
			}
			if err != nil {
				return
			}
			access := n.accessCredential()
			leaf, err := x509.ParseCertificate(access.Certificate[0])
			if err != nil || len(access.Certificate) != 1 || !samePublicKey(leaf.PublicKey, p.access.Public()) {
				t.Fatal("wrong access credential", err)
			}
			if _, err := VerifyCredential(access.Certificate[0], Identity{Role: Access, SubjectID: n.AgentID, ServerID: n.ServerID, EnrollmentID: n.EnrollmentID}, n.serverIssuer(), now); err != nil {
				t.Fatal(err)
			}
			if _, err := json.Marshal(n); err == nil || !strings.Contains(fmt.Sprintf("%v %+v %#v", n, *n, n), "redacted") {
				t.Fatal("private identity formatted")
			}
			if _, err := LoadNativeIdentity(root, strings.Repeat("A", 22), now); err == nil {
				t.Fatal("unknown selector accepted")
			}
		})
	}
}

func TestNativeClientCertificateWaitsForTheRememberedServer(t *testing.T) {
	p, raw, now := portableFixture(t, 0, 0)
	root := custodyTestDir(t)
	savePortableFixture(t, p, raw, root, "enrolled")
	n, err := LoadNativeIdentity(root, p.record.Selector, now)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := n.tlsConfig().GetClientCertificate(nil); err == nil {
		t.Fatal("client certificate released before server verification")
	}
	key, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	template := &x509.Certificate{SerialNumber: big.NewInt(1), NotBefore: now.Add(-time.Hour), NotAfter: now.Add(time.Hour)}
	der, err := x509.CreateCertificate(rand.Reader, template, template, key.Public(), key)
	if err != nil {
		t.Fatal(err)
	}
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	client, err := net.Dial("tcp", listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	server, err := listener.Accept()
	if err != nil {
		t.Fatal(err)
	}
	defer server.Close()
	deadline := time.Now().Add(5 * time.Second)
	client.SetDeadline(deadline)
	server.SetDeadline(deadline)
	seen := make(chan int, 1)
	go func() {
		s := tls.Server(server, &tls.Config{MinVersion: tls.VersionTLS13, NextProtos: []string{nativeALPN},
			Certificates: []tls.Certificate{{Certificate: [][]byte{der}, PrivateKey: key}}, ClientAuth: tls.RequireAnyClientCert})
		if s.Handshake() == nil {
			seen <- len(s.ConnectionState().PeerCertificates)
		} else {
			seen <- 0
		}
	}()
	if err := tls.Client(client, n.tlsConfig()).Handshake(); err == nil {
		t.Fatal("unknown server accepted")
	}
	client.Close()
	if <-seen != 0 {
		t.Fatal("client certificate reached an unknown server")
	}
}

// nativeFixture is an enrolled identity and the real certificate of its server.
func nativeFixture(t *testing.T) (*NativeIdentity, []byte) {
	t.Helper()
	p, raw, now := portableFixture(t, 0, 0)
	root := custodyTestDir(t)
	savePortableFixture(t, p, raw, root, "enrolled")
	n, err := LoadNativeIdentity(root, p.record.Selector, now)
	if err != nil {
		t.Fatal(err)
	}
	fields := raw[len(preparedTag)+144+22+32+32+8:]
	if _, err := preparedField(&fields); err != nil {
		t.Fatal(err)
	}
	server, err := preparedField(&fields)
	if err != nil {
		t.Fatal(err)
	}
	return n, server
}

func TestNativeDialReportsUnverifiedOuterReplies(t *testing.T) {
	n, _ := nativeFixture(t)
	refusal := "HTTP/1.1 503 private-text\r\nRetry-After: 1\r\nSet-Cookie: a=private-text\r\n"
	sized := func(size int) string {
		head := refusal + "X-Fill: "
		return head + strings.Repeat("x", size-len(head)-4) + "\r\n\r\n"
	}
	for _, test := range []struct {
		name, reply string
		want        error
	}{
		// The body never arrives. Only the header counts.
		{"refused", refusal + "Content-Length: 900\r\n\r\nprivate-text", NativeRefusal{503}},
		{"redirect", "HTTP/1.1 307 Moved\r\nLocation: https://127.0.0.1/private-text\r\n\r\n", NativeRefusal{307}},
		{"limit", sized(32768), NativeRefusal{503}},
		{"over-limit", sized(32769), ErrNativeUnavailable},
		{"disconnect", "", ErrNativeUnavailable},
		{"cut-header", "HTTP/1.1 503 private-text\r\n", ErrNativeUnavailable},
		{"wrong-accept", "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: x\r\n\r\n", ErrNativeUnavailable},
		{"compression", "upgrade\r\nSec-WebSocket-Extensions: permessage-deflate; server_no_context_takeover; client_no_context_takeover", ErrNativeUnavailable},
		{"subprotocol", "upgrade\r\nSec-WebSocket-Protocol: other", ErrNativeUnavailable},
		{"silent", "wait", context.DeadlineExceeded},
	} {
		t.Run(test.name, func(t *testing.T) {
			listener, err := tls.Listen("tcp", "127.0.0.1:0", outerControlServerConfig(t))
			if err != nil {
				t.Fatal(err)
			}
			defer listener.Close()
			// A proxy from the environment would get a CONNECT request.
			t.Setenv("HTTPS_PROXY", "http://"+listener.Addr().String())
			release, headers := make(chan struct{}), make(chan http.Header, 1)
			defer close(release)
			go func() {
				conn, err := listener.Accept()
				if err != nil {
					return
				}
				defer conn.Close()
				request, err := http.ReadRequest(bufio.NewReader(conn))
				if err != nil {
					return
				}
				request.Header.Set("Path", request.Method+" "+request.RequestURI)
				headers <- request.Header
				reply := test.reply
				if extra, ok := strings.CutPrefix(reply, "upgrade"); ok {
					var upgrade bytes.Buffer
					_ = writeControlUpgrade(&upgrade, request)
					reply = strings.TrimSuffix(upgrade.String(), "\r\n\r\n") + extra + "\r\n\r\n"
				}
				if reply == "" || test.name == "cut-header" {
					_, _ = io.WriteString(conn, reply)
					return
				}
				if reply != "wait" {
					// Two writes: the header end can be split between reads.
					_, _ = io.WriteString(conn, reply[:len(reply)-2])
					_, _ = io.WriteString(conn, reply[len(reply)-2:])
				}
				<-release
			}()
			limit := 5 * time.Second
			if test.name == "silent" {
				limit = 200 * time.Millisecond
			}
			ctx, cancel := context.WithTimeout(context.Background(), limit)
			defer cancel()
			conn, err := n.Dial(ctx, "https://"+listener.Addr().String()+"/base")
			if conn != nil || !errors.Is(err, test.want) {
				t.Fatal("wrong result", conn, err)
			}
			if strings.Contains(err.Error(), "private-text") {
				t.Fatal("untrusted text repeated")
			}
			seen := <-headers
			if seen.Get("Path") != "GET /base"+nativePath {
				t.Fatal("wrong outer request", seen.Get("Path"))
			}
			for _, name := range []string{"Path", "Upgrade", "Connection", "Sec-Websocket-Key", "Sec-Websocket-Version", "User-Agent"} {
				delete(seen, name)
			}
			if len(seen) != 0 {
				t.Fatal("unexpected outer headers", seen)
			}
		})
	}
}

func TestNativeDialNeedsProofFromTheEnrolledServer(t *testing.T) {
	n, server := nativeFixture(t)
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	other := outerControlServerConfig(t).Certificates[0]
	for _, test := range []struct {
		name        string
		certificate tls.Certificate
		protocol    string
		want        error
	}{
		{"unknown", other, nativeALPN, ErrNativeUntrusted},
		// Anyone who has seen an enrollment has the server's certificate.
		{"copied-certificate", tls.Certificate{Certificate: [][]byte{server}, PrivateKey: key}, nativeALPN, ErrNativeUntrusted},
		{"not-tls", tls.Certificate{}, "", ErrNativeUntrusted},
		{"wrong-protocol", other, "http/1.1", ErrNativeUnavailable},
		{"lost", tls.Certificate{}, "lost", ErrNativeUnavailable},
		{"outer-close", tls.Certificate{}, "close", ErrNativeUnavailable},
	} {
		t.Run(test.name, func(t *testing.T) {
			certificates := make(chan int, 1)
			outer := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				socket, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
				if err != nil {
					return
				}
				defer socket.Close()
				peer := &controlSocket{Conn: socket}
				hello := make([]byte, 16384)
				switch test.protocol {
				case "":
					_, _ = peer.Read(hello)
					_, _ = peer.Write([]byte("this is not a TLS record"))
					_, _ = peer.Read(hello)
				case "lost":
					_, _ = peer.Read(hello)
				case "close":
					_, _ = peer.Read(hello)
					_ = socket.WriteMessage(websocket.CloseMessage, websocket.FormatCloseMessage(1000, "private-text"))
				default:
					inner := tls.Server(peer, &tls.Config{MinVersion: tls.VersionTLS13, NextProtos: []string{test.protocol},
						Certificates: []tls.Certificate{test.certificate}, ClientAuth: tls.RequireAnyClientCert})
					if inner.Handshake() == nil {
						certificates <- len(inner.ConnectionState().PeerCertificates)
						return
					}
				}
				certificates <- 0
			}))
			defer outer.Close()
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			conn, err := n.Dial(ctx, outer.URL)
			if conn != nil || !errors.Is(err, test.want) {
				t.Fatal("wrong result", conn, err)
			}
			if <-certificates != 0 {
				t.Fatal("client certificate reached an unproved server")
			}
		})
	}
}

func TestNativeDialSetup(t *testing.T) {
	n, server := nativeFixture(t)
	for _, url := range []string{"http://localhost", "https://user:password@localhost", "https://localhost?secret=x", ""} {
		if _, err := n.Dial(context.Background(), url); !errors.Is(err, errNativeSetup) {
			t.Fatal("unsafe URL accepted", err)
		}
	}
	for _, empty := range []*NativeIdentity{nil, {}, {material: &Provisional{}}} {
		if _, err := empty.Dial(context.Background(), "https://localhost"); !errors.Is(err, errNativeSetup) {
			t.Fatal("empty identity accepted", err)
		}
	}
	leaf, err := x509.ParseCertificate(server)
	if err != nil {
		t.Fatal(err)
	}
	state := tls.ConnectionState{Version: tls.VersionTLS13, NegotiatedProtocol: nativeALPN, PeerCertificates: []*x509.Certificate{leaf}}
	config := n.tlsConfig()
	if err := config.VerifyConnection(state); err != nil {
		t.Fatal(err)
	}
	// A proof on one connection must not release the certificate on another.
	if err := config.VerifyConnection(state); err == nil {
		t.Fatal("one configuration served two connections")
	}
}

func TestNativeCloseDoesNotWaitForAStalledRelay(t *testing.T) {
	left, right := net.Pipe()
	defer right.Close()
	server := tls.Server(right, outerControlServerConfig(t))
	handshake := make(chan error, 1)
	go func() { handshake <- server.Handshake() }()
	client := tls.Client(left, &tls.Config{InsecureSkipVerify: true})
	if err := client.Handshake(); err != nil || <-handshake != nil {
		t.Fatal("handshake failed", err)
	}
	conn := &nativeConn{Conn: client, raw: left}
	blocked := make(chan error, 1)
	go func() {
		_, err := conn.Write([]byte("nobody reads this"))
		blocked <- err
	}()
	started := time.Now()
	conn.Close()
	if err := <-blocked; err == nil {
		t.Fatal("write to a closed connection succeeded")
	}
	if time.Since(started) > 2*time.Second {
		t.Fatal("close waited for the relay")
	}
}

// provenServer is an identity whose enrolled server key the test also holds.
func provenServer(t *testing.T) (*NativeIdentity, tls.Certificate) {
	t.Helper()
	const id = "10000000-0000-4000-8000-000000000001"
	now := time.Now()
	issue := func(identity Identity, key *ecdsa.PrivateKey, parent *x509.Certificate, signer *ecdsa.PrivateKey) *x509.Certificate {
		names, err := identity.names()
		if err != nil {
			t.Fatal(err)
		}
		san, _ := asn1.Marshal(names)
		template := &x509.Certificate{SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: string(identity.Role)},
			NotBefore: now.Add(-time.Minute), NotAfter: now.Add(24 * time.Hour), BasicConstraintsValid: true,
			KeyUsage:        x509.KeyUsageDigitalSignature,
			ExtraExtensions: []pkix.Extension{{Id: asn1.ObjectIdentifier{2, 5, 29, 17}, Critical: true, Value: san}}}
		if parent == nil {
			template.IsCA, template.MaxPathLenZero, template.KeyUsage = true, true, x509.KeyUsageCertSign
			parent = template
		} else {
			usage, _ := asn1.Marshal([]asn1.ObjectIdentifier{{1, 3, 6, 1, 5, 5, 7, 3, 1}})
			template.ExtraExtensions = append(template.ExtraExtensions, pkix.Extension{Id: eku, Critical: true, Value: usage})
		}
		der, err := x509.CreateCertificate(rand.Reader, template, parent, key.Public(), signer)
		if err != nil {
			t.Fatal(err)
		}
		certificate, err := x509.ParseCertificate(der)
		if err != nil {
			t.Fatal(err)
		}
		return certificate
	}
	root, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	leaf, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	authority := issue(Identity{Role: ServerAuthority, SubjectID: id}, root, nil, root)
	server := issue(Identity{Role: ServerTLS, SubjectID: id}, leaf, authority, root)
	// This server takes any client certificate, so its own one will do.
	return &NativeIdentity{ServerID: id, authority: authority.Raw, access: server.Raw, material: &Provisional{access: leaf}},
		tls.Certificate{Certificate: [][]byte{server.Raw}, PrivateKey: leaf}
}

func TestNativeEndIsBlamedOnTheServerOnlyAfterItsNotification(t *testing.T) {
	n, certificate := provenServer(t)
	for _, test := range []struct {
		name          string
		reply, notify bool
		cut           string
	}{
		{"notification", false, true, ""},
		{"complete-reply", true, true, ""},
		{"network-end", false, false, ""},
		{"cut-reply", true, false, ""},
		// The relay cuts inside a WebSocket message, a frame or a TLS record.
		{"cut-in-message", false, false, "\x02\x00|\x17\x03\x03"},
		{"cut-reply-in-message", true, false, "\x02\x00|\x17\x03\x03"},
		{"cut-in-frame", false, false, "\x82\x05ab|"},
		{"cut-reply-in-frame", true, false, "\x82\x05ab|\x17"},
		{"cut-in-frame-header", true, false, "\x82|\x17"},
	} {
		t.Run(test.name, func(t *testing.T) {
			outer := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				socket, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
				if err != nil {
					t.Error(err)
					return
				}
				carrier := socket.UnderlyingConn().(*tls.Conn)
				defer carrier.NetConn().Close()
				inner := tls.Server(&controlSocket{Conn: socket}, &tls.Config{MinVersion: tls.VersionTLS13, SessionTicketsDisabled: true,
					NextProtos: []string{nativeALPN}, Certificates: []tls.Certificate{certificate}, ClientAuth: tls.RequireAnyClientCert})
				if _, err := http.ReadRequest(bufio.NewReader(inner)); err != nil {
					t.Error(err)
					return
				}
				if test.reply {
					_, _ = io.WriteString(inner, "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\npart")
				}
				if test.notify {
					_ = inner.CloseWrite()
				}
				frame, record, _ := strings.Cut(test.cut, "|")
				if frame != "" {
					_, _ = io.WriteString(carrier, frame)
				}
				if record != "" {
					_, _ = io.WriteString(carrier.NetConn(), record)
				}
			}))
			defer outer.Close()
			client := arbiterhttp.NewPrivateHTTPClient(func(ctx context.Context) (net.Conn, error) { return n.Dial(ctx, outer.URL) })
			response, err := client.Get(outer.URL + "/one")
			if !test.reply {
				var none NativeNoReply
				if !errors.As(err, &none) || none != (NativeNoReply{Closed: test.notify, Sent: true}) {
					t.Fatal("wrong explanation: ", err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			defer response.Body.Close()
			body, err := io.ReadAll(response.Body)
			if string(body) != "part" || (err == nil) != test.notify {
				t.Fatalf("read %q, %v", body, err)
			}
		})
	}
}

func TestNativeNotSentStaysTrue(t *testing.T) {
	n, certificate := provenServer(t)
	received := make(chan int, 1)
	outer := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		socket, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
		if err != nil {
			received <- -1
			return
		}
		defer socket.Close()
		inner := tls.Server(&controlSocket{Conn: socket}, &tls.Config{MinVersion: tls.VersionTLS13,
			NextProtos: []string{nativeALPN}, Certificates: []tls.Certificate{certificate}, ClientAuth: tls.RequireAnyClientCert})
		size, _ := inner.Read(make([]byte, 1))
		received <- size
	}))
	defer outer.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	conn, err := n.Dial(ctx, outer.URL)
	if err != nil {
		t.Fatal(err)
	}
	if got := conn.(*nativeConn).NoReply(); got != (NativeNoReply{}) {
		t.Fatal("wrong explanation: ", got)
	}
	if _, err := conn.Write([]byte("late")); err == nil {
		t.Fatal("the request was sent after all")
	}
	if size := <-received; size != 0 {
		t.Fatal("the server received ", size)
	}
}

func TestNativeCarrierLimitsControlFrames(t *testing.T) {
	n, certificate := provenServer(t)
	full := strings.Repeat("p", 125)
	for _, test := range []struct {
		name           string
		kind, frames   int
		data           string
		handshake, end bool
	}{
		{"pings-in-handshake", websocket.PingMessage, 33, "", true, true},
		{"empty-data-in-handshake", websocket.BinaryMessage, 20000, "", true, true},
		{"many-pings", websocket.PingMessage, 33, "", false, true},
		{"large-pings", websocket.PingMessage, 32, full, false, true},
		{"many-pongs", websocket.PongMessage, 33, "", false, true},
		{"allowed-pings", websocket.PingMessage, 32, "", false, false},
		{"allowed-large-pings", websocket.PingMessage, 31, full, false, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			outer := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				socket, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
				if err != nil {
					return
				}
				defer socket.Close()
				flood := func() {
					for range test.frames {
						if test.kind == websocket.BinaryMessage {
							_ = socket.WriteMessage(test.kind, nil)
							continue
						}
						_ = socket.WriteControl(test.kind, []byte(test.data), time.Now().Add(time.Second))
					}
				}
				peer := &controlSocket{Conn: socket}
				if test.handshake {
					flood()
					_, _ = io.Copy(io.Discard, peer)
					return
				}
				inner := tls.Server(peer, &tls.Config{MinVersion: tls.VersionTLS13, SessionTicketsDisabled: true,
					NextProtos: []string{nativeALPN}, Certificates: []tls.Certificate{certificate}, ClientAuth: tls.RequireAnyClientCert})
				if _, err := http.ReadRequest(bufio.NewReader(inner)); err != nil {
					return
				}
				flood()
				if !test.end {
					_, _ = io.WriteString(inner, "HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
				}
				// Only the client can end this connection.
				_, _ = io.Copy(io.Discard, inner)
			}))
			defer outer.Close()
			dials := 0
			client := arbiterhttp.NewPrivateHTTPClient(func(ctx context.Context) (net.Conn, error) {
				dials++
				return n.Dial(ctx, outer.URL)
			})
			// Without the limit, a flood lasts until one of these budgets ends.
			arbiterhttp.ConfigureTimeouts(client, 5*time.Second, 5*time.Second, 5*time.Second)
			response, err := client.Get(outer.URL + "/one")
			var none NativeNoReply
			switch {
			case !test.end:
				if err != nil {
					t.Fatal("ordinary pings refused: ", err)
				}
				response.Body.Close()
			case test.handshake:
				if !errors.Is(err, ErrNativeUnavailable) {
					t.Fatal("wrong result: ", err)
				}
			case !errors.As(err, &none) || none != (NativeNoReply{Sent: true}):
				t.Fatal("wrong result: ", err)
			}
			if dials != 1 {
				t.Fatal("dials: ", dials)
			}
		})
	}
}

func TestNativeDialNeedsBothIdentities(t *testing.T) {
	n, certificate := provenServer(t)
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	dated := func(from, to time.Duration) []byte {
		now := time.Now()
		template := &x509.Certificate{SerialNumber: big.NewInt(1), NotBefore: now.Add(from), NotAfter: now.Add(to)}
		der, err := x509.CreateCertificate(rand.Reader, template, template, key.Public(), key)
		if err != nil {
			t.Fatal(err)
		}
		return der
	}
	for _, test := range []struct {
		name   string
		access []byte
		asks   tls.ClientAuthType
		outer  int32
	}{
		{"asked", n.access, tls.RequireAnyClientCert, 1},
		// The genuine server, but without a question for the client's identity.
		{"not-asked", n.access, tls.NoClientCert, 1},
		// The identity was loaded in time and used too late.
		{"expired", dated(-time.Hour, -time.Minute), tls.RequireAnyClientCert, 0},
		{"future", dated(time.Hour, 2*time.Hour), tls.RequireAnyClientCert, 0},
	} {
		t.Run(test.name, func(t *testing.T) {
			var connections atomic.Int32
			received := make(chan int64, 1)
			outer := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				connections.Add(1)
				socket, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
				if err != nil {
					received <- -1
					return
				}
				defer socket.Close()
				inner := tls.Server(&controlSocket{Conn: socket}, &tls.Config{MinVersion: tls.VersionTLS13, SessionTicketsDisabled: true,
					NextProtos: []string{nativeALPN}, Certificates: []tls.Certificate{certificate}, ClientAuth: test.asks})
				size, _ := io.Copy(io.Discard, inner)
				received <- size
			}))
			defer outer.Close()
			identity := &NativeIdentity{ServerID: n.ServerID, authority: n.authority, access: test.access, material: n.material}
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			conn, err := identity.Dial(ctx, outer.URL)
			if conn != nil {
				conn.Close()
			}
			if (err == nil) != (test.name == "asked") {
				t.Fatal("wrong result: ", err)
			}
			if got := connections.Load(); got != test.outer {
				t.Fatal("outer connections: ", got)
			}
			if test.outer != 0 {
				if size := <-received; size != 0 {
					t.Fatal("the server received ", size)
				}
			}
		})
	}
}
