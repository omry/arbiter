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
	"os"
	"sync"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

const streamSize = 1 << 20

// dialStream opens a private ordinary stream. The outer certificate is not
// checked. Dialing for the product arrives in a later cut.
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
		// Go reports a clean EOF only after the TLS close notification.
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
