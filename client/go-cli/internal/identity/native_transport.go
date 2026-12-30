package identity

import (
	"crypto/tls"
	"path/filepath"
	"sync/atomic"
	"time"
)

const nativeALPN = "arbiter-native-v1"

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
	var verified atomic.Bool
	return &tls.Config{MinVersion: tls.VersionTLS13, MaxVersion: tls.VersionTLS13,
		NextProtos: []string{nativeALPN}, InsecureSkipVerify: true, SessionTicketsDisabled: true,
		VerifyConnection: func(state tls.ConnectionState) error {
			if state.Version != tls.VersionTLS13 || state.NegotiatedProtocol != nativeALPN ||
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
