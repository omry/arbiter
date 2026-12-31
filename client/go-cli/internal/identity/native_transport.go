package identity

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"path/filepath"
	"sync/atomic"
	"time"

	"github.com/gorilla/websocket"
)

const nativePath = "/api/v1/native/api"
const nativeALPN = "arbiter-native-v1"

// The texts below are fixed. They never repeat what a peer or proxy sent.
var (
	errNativeSetup = errors.New("private access needs an enrolled identity and an https server URL without credentials or query")
	// ErrNativeUnavailable and NativeRefusal come before any proof of identity.
	ErrNativeUnavailable = errors.New("the server is unavailable: the private connection ended before the server proved its identity")
	// ErrNativeUntrusted is a failed proof. The client certificate was not sent.
	ErrNativeUntrusted = errors.New("the server did not prove that it is the enrolled server; no client identity was sent")
	errNativeExpired   = errors.New("the stored access certificate of this client is not valid now")
	errNativeOneSided  = errors.New("the server did not ask for the identity of this client, which private access requires")
	errNativeEnded     = errors.New("the private connection ended early")
)

// NativeRefusal is an outer HTTP reply instead of a private connection. Anyone
// on the path can send it, so it says nothing about access or trust.
type NativeRefusal struct{ StatusCode int }

func (r NativeRefusal) Error() string {
	return fmt.Sprintf("the server or an intermediary refused the private connection (HTTP %d); its identity was not verified", r.StatusCode)
}

// NativeNoReply means that the server proved its identity, but no valid HTTP
// reply arrived. Closed is true only after a TLS close notification from the
// server. Any other end can also come from a proxy or the network.
type NativeNoReply struct{ Closed, Sent bool }

func (r NativeNoReply) Error() string {
	text := "the server identity was verified, but the connection gave no valid HTTP reply"
	if r.Closed {
		text = "the server identity was verified, and the server closed the connection without a valid HTTP reply"
	}
	text += "; the cause is unknown: the server can be busy, or this client may not be permitted"
	if r.Sent {
		return text + "; the result of the request is uncertain"
	}
	return text + "; the request was not sent"
}

// NativeIdentity is one completely enrolled client of one remembered server.
// The server still decides on every request what this client may do.
type NativeIdentity struct {
	ServerID, AgentID, EnrollmentID string
	authority, access               []byte
	material                        *Provisional
}

func (NativeIdentity) String() string               { return "<native private identity redacted>" }
func (n NativeIdentity) GoString() string           { return n.String() }
func (NativeIdentity) MarshalJSON() ([]byte, error) { return nil, errProvisional }

// LoadNativeIdentity reads only enrolled/ under the supplied state root. A
// prepared, partly promoted or changed record is not an identity. The access
// certificate and the server authority must be valid now. The portable
// certificate and the server certificate in the record are history.
func LoadNativeIdentity(stateRoot, selector string, now time.Time) (*NativeIdentity, error) {
	material, raw, server, err := loadStoredEnrollment(filepath.Join(stateRoot, "enrolled"), selector, 1)
	if err != nil {
		return nil, err
	}
	prepared, err := verifyPreparedResult(raw, material, server, now, true)
	if err != nil {
		return nil, err
	}
	fields := raw[len(preparedTag)+144+22+32+32+8:]
	var parts [5][]byte
	for i := range parts {
		if parts[i], err = preparedField(&fields); err != nil {
			return nil, err
		}
	}
	return &NativeIdentity{ServerID: prepared.ServerID, AgentID: prepared.AgentID,
		EnrollmentID: prepared.EnrollmentID,
		authority:    parts[0], access: parts[4], material: material}, nil
}

// serverIssuer is the only place that selects whom the server certificate must
// come from. Today it is always the remembered authority.
func (n *NativeIdentity) serverIssuer() *Issuer {
	return &Issuer{DER: n.authority, ID: n.ServerID}
}

// accessCredential is the only place that selects the key for ordinary access.
func (n *NativeIdentity) accessCredential() *tls.Certificate {
	return &tls.Certificate{Certificate: [][]byte{n.access}, PrivateKey: n.material.access}
}

// tlsConfig serves one connection. The client certificate leaves only after the
// remembered server has proved itself on that same connection.
func (n *NativeIdentity) tlsConfig() *tls.Config {
	var used, verified atomic.Bool
	return &tls.Config{MinVersion: tls.VersionTLS13, MaxVersion: tls.VersionTLS13,
		NextProtos: []string{nativeALPN}, InsecureSkipVerify: true, SessionTicketsDisabled: true,
		VerifyConnection: func(state tls.ConnectionState) error {
			if used.Swap(true) || state.Version != tls.VersionTLS13 || state.NegotiatedProtocol != nativeALPN ||
				state.DidResume || len(state.PeerCertificates) != 1 {
				return errCredential
			}
			_, err := VerifyCredential(state.PeerCertificates[0].Raw,
				Identity{Role: ServerTLS, SubjectID: n.ServerID}, n.serverIssuer(), time.Now().UTC())
			verified.Store(err == nil)
			return err
		},
		GetClientCertificate: func(*tls.CertificateRequestInfo) (*tls.Certificate, error) {
			if !verified.Load() {
				return nil, errCredential
			}
			return n.accessCredential(), nil
		}}
}

// refusalConn ends an outer reply at its header, unless it is an upgrade. The
// WebSocket library would otherwise wait for a part of the untrusted body.
type refusalConn struct {
	net.Conn
	reply []byte
	ended bool
}

func (c *refusalConn) Read(p []byte) (int, error) {
	if c.ended {
		return 0, io.EOF
	}
	n, err := c.Conn.Read(p)
	from := max(0, len(c.reply)-3)
	c.reply = append(c.reply, p[:n]...)
	end := bytes.Index(c.reply[from:], []byte("\r\n\r\n"))
	if end >= 0 && !bytes.HasPrefix(c.reply, []byte("HTTP/1.1 101 ")) {
		c.ended = true
		n -= len(c.reply) - (from + end + 4)
	}
	return n, err
}

// limitControlFrames applies the limits of DialControl: 32 frames and 4 KiB in
// one second. An untrusted relay could otherwise keep the client busy with pings.
func limitControlFrames(socket *websocket.Conn) {
	started, count, size := time.Now(), 0, 0
	limited := func(handle func(string) error) func(string) error {
		return func(data string) error {
			if time.Since(started) >= time.Second {
				started, count, size = time.Now(), 0, 0
			}
			count++
			size += len(data) + 6
			if count > 32 || size > 4096 {
				return errControl
			}
			return handle(data)
		}
	}
	socket.SetPingHandler(limited(socket.PingHandler()))
	socket.SetPongHandler(limited(socket.PongHandler()))
}

// nativeCarrier never lets the end of the untrusted carrier look like the end
// of the TLS stream. TLS accepts some transport ends as EOF.
type nativeCarrier struct{ *controlSocket }

func (c nativeCarrier) Read(p []byte) (int, error) {
	n, err := c.controlSocket.Read(p)
	if err != nil {
		err = errControl
	}
	return n, err
}

// nativeConn carries HTTP to the verified server.
type nativeConn struct {
	*tls.Conn
	raw          net.Conn
	sent, closed atomic.Bool
}

func (c *nativeConn) Read(p []byte) (int, error) {
	n, err := c.Conn.Read(p)
	if err == io.EOF {
		// Only a TLS close notification gets here. See nativeCarrier.
		c.closed.Store(true)
	} else if err != nil {
		err = errNativeEnded
	}
	return n, err
}

func (c *nativeConn) Write(p []byte) (int, error) {
	c.sent.Store(true)
	return c.Conn.Write(p)
}

// Close ends the raw connection first. TLS would otherwise wait for a stalled
// relay to take its close notification.
func (c *nativeConn) Close() error {
	c.raw.Close()
	c.Conn.Close()
	return nil
}

// NoReply explains a request that ended without an HTTP reply. It closes the
// connection first, so that "not sent" cannot become false afterwards.
func (c *nativeConn) NoReply() error {
	c.Close()
	return NativeNoReply{Closed: c.closed.Load(), Sent: c.sent.Load()}
}

// Dial opens one private connection. It returns only after the enrolled server
// has proved its identity. The outer HTTPS server is not trusted and learns
// only the address and the path. The caller's context bounds the whole dial.
func (n *NativeIdentity) Dial(ctx context.Context, serverURL string) (net.Conn, error) {
	return n.dial(ctx, serverURL, nativePath)
}

func (n *NativeIdentity) dial(ctx context.Context, serverURL, path string) (net.Conn, error) {
	target, err := enrollmentURL(serverURL, path)
	if err != nil || n == nil || n.material == nil || n.material.access == nil {
		return nil, errNativeSetup
	}
	// The identity can have been loaded long ago.
	leaf, err := x509.ParseCertificate(n.access)
	if now := time.Now(); err != nil || now.Before(leaf.NotBefore) || now.After(leaf.NotAfter) {
		return nil, errNativeExpired
	}
	target.Scheme = "wss"
	var raw net.Conn
	var outer *tls.Conn
	var upgrade *controlAbortConn
	stop := func() bool { return true }
	fail := func(failure error) (net.Conn, error) {
		stop()
		if raw != nil {
			raw.Close()
		}
		if deadline, ok := ctx.Deadline(); ok && !time.Now().Before(deadline) {
			<-ctx.Done() // The connection can notice the deadline first.
		}
		if ctx.Err() != nil {
			return nil, context.Cause(ctx)
		}
		return nil, failure
	}
	// controlHandshakeConn bounds what an unverified peer can send in each
	// phase. Replacing Conn after the phase lifts its limit for the stream.
	dialer := websocket.Dialer{ReadBufferSize: 4096, WriteBufferSize: 4096,
		NetDialTLSContext: func(ctx context.Context, network, address string) (net.Conn, error) {
			conn, err := (&net.Dialer{}).DialContext(ctx, network, address)
			if err != nil {
				return nil, err
			}
			raw = conn
			stop = context.AfterFunc(ctx, func() { conn.Close() })
			wire := &controlAbortConn{Conn: controlHandshakeConn(conn)}
			outer = tls.Client(wire, &tls.Config{MinVersion: tls.VersionTLS12,
				InsecureSkipVerify: true, ServerName: target.Hostname()})
			if err := outer.HandshakeContext(ctx); err != nil {
				return nil, err
			}
			wire.Conn = conn
			upgrade = &controlAbortConn{Conn: &refusalConn{Conn: controlHandshakeConn(outer)},
				abort: func() { conn.Close() }}
			return upgrade, nil
		}}
	socket, reply, err := dialer.DialContext(ctx, target.String(), nil)
	if err != nil {
		if reply != nil && reply.StatusCode != http.StatusSwitchingProtocols {
			return fail(NativeRefusal{reply.StatusCode})
		}
		return fail(ErrNativeUnavailable)
	}
	if reply.Header.Get("Sec-WebSocket-Extensions") != "" || socket.Subprotocol() != "" {
		return fail(ErrNativeUnavailable)
	}
	// Until the server is verified, also count frames that carry no data.
	upgrade.Conn = controlHandshakeConn(outer)
	socket.SetReadLimit(maxControl)
	limitControlFrames(socket)
	carrier := nativeCarrier{&controlSocket{Conn: socket}}
	inner := &controlAbortConn{Conn: controlHandshakeConn(carrier)}
	config, asked := n.tlsConfig(), false
	present := config.GetClientCertificate
	config.GetClientCertificate = func(request *tls.CertificateRequestInfo) (*tls.Certificate, error) {
		asked = true
		return present(request)
	}
	conn := tls.Client(inner, config)
	if err := conn.HandshakeContext(ctx); err != nil {
		if carrierEnded(err) {
			return fail(ErrNativeUnavailable)
		}
		return fail(ErrNativeUntrusted)
	}
	if !asked {
		return fail(errNativeOneSided)
	}
	inner.Conn, upgrade.Conn = carrier, outer
	if !stop() {
		return fail(ErrNativeUnavailable)
	}
	return &nativeConn{Conn: conn, raw: raw}, nil
}

// carrierEnded separates a lost or refused handshake from a failed proof.
func carrierEnded(err error) bool {
	var alert *net.OpError // How crypto/tls reports an alert from the peer.
	return errors.Is(err, errControl) || errors.As(err, &alert)
}
