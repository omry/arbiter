package identity

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"fmt"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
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
