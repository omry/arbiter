package cli

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/omry/arbiter/client/go-cli/internal/identity"
)

const (
	errNotEnrolled        = safeClientError("This client is not enrolled. Run arbiter enrol.")
	errUnusableEnrollment = safeClientError("The enrollment of this client is damaged or no longer valid. Run arbiter enrol again.")
	errNativeArtifact     = safeClientError("This client cannot download artifacts over the private connection. Nothing was requested. Update the client when a version with private downloads is available.")
)

const (
	enrolledText  = "Enrollment activated and saved. It is now the active enrollment of this client directory. This version of arbiter still uses the existing API for its commands. A later version will use the enrollment."
	confirmedText = "Enrollment activated and saved earlier. A newer one stays the active enrollment of this client directory."
)

func runEnrol(args []string, options globalOptions, stdout, stderr io.Writer,
	lookupEnv EnvLookup, homeDir HomeDirFunc,
) int {
	if len(args) == 1 && (args[0] == "--help" || args[0] == "-h") {
		fmt.Fprintln(stdout, "usage: arbiter enrol url=https://HOST name=NAME [identity=ENROLLED_SELECTOR] | arbiter enrol resume=SELECTOR")
		fmt.Fprintln(stdout, "identity reuses a saved portable identity on a different server, which must independently trust its issuer and approve enrollment. Do not combine identity with resume.")
		fmt.Fprintln(stdout, "A successful enrollment becomes the active one of this client directory. For a second identity, give another directory with --config-dir before the command.")
		fmt.Fprintln(stdout, "New enrollment requires an interactive terminal. Resume uses saved keys and remembered server trust, without a pairing secret.")
		return 0
	}
	values := map[string]string{}
	for _, arg := range args {
		key, value, ok := strings.Cut(arg, "=")
		if !ok || (key != "url" && key != "name" && key != "resume" && key != "identity") || value == "" || values[key] != "" {
			printClientError(stderr, safeClientError("expected: arbiter enrol url=https://HOST name=NAME"), "usage")
			return 2
		}
		values[key] = value
	}
	resume := len(values) == 1 && values["resume"] != ""
	if resume {
		decoded, err := base64.RawURLEncoding.DecodeString(values["resume"])
		if err != nil || len(decoded) != 16 || base64.RawURLEncoding.EncodeToString(decoded) != values["resume"] {
			printClientError(stderr, safeClientError("expected a valid saved enrollment selector"), "usage")
			return 2
		}
	}
	if !resume && (values["resume"] != "" || values["url"] == "" || values["name"] == "" || len(values) != 2 && (len(values) != 3 || values["identity"] == "")) {
		printClientError(stderr, safeClientError("expected: arbiter enrol url=https://HOST name=NAME [identity=ENROLLED_SELECTOR]; identity cannot combine with resume"), "usage")
		return 2
	}
	config, err := ResolveClientConfig(options.Overrides, lookupEnv, homeDir, options)
	if err != nil {
		printClientError(stderr, err, "enrollment")
		return 1
	}
	stateDir := config.StateDir
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Minute)
	defer cancel()
	preparedDirectory := filepath.Join(stateDir, "prepared")
	receiptTimeout := config.ConnectTimeout
	if receiptTimeout > 10*time.Second {
		receiptTimeout = 10 * time.Second
	}
	done := enrolledText
	finish := func(selector string) (bool, error) {
		receipt, err := identity.ReconcileEnrollment(ctx, preparedDirectory, selector, receiptTimeout)
		fromEnrolled := errors.Is(err, os.ErrNotExist)
		saved := !fromEnrolled
		if fromEnrolled {
			receipt, err = identity.ReconcileEnrollment(ctx, filepath.Join(stateDir, "enrolled"), selector, receiptTimeout)
			saved = !errors.Is(err, os.ErrNotExist)
		}
		if err == nil {
			err = receipt.Promote(ctx, filepath.Join(stateDir, "enrolled"))
		}
		if err == nil && fromEnrolled && identity.OtherActive(stateDir, selector, time.Now().UTC()) {
			// It was complete before. Do not bring it back in place of a newer one.
			done = confirmedText
			return true, nil
		}
		if err == nil {
			err = identity.SetActive(ctx, stateDir, selector)
		}
		if err != nil {
			return saved, safeClientError("Enrollment is not confirmed. Saved private state is retained; retry arbiter enrol resume=" + selector + ". If the server did not commit, ask the operator and start a new enrollment.")
		}
		if !fromEnrolled {
			return true, identity.RemoveProvisional(preparedDirectory, selector)
		}
		return true, nil
	}
	if resume {
		err := identity.WithEnrollmentOwner(ctx, filepath.Join(stateDir, "provisional"), func() error {
			_, err := finish(values["resume"])
			return err
		})
		if err != nil {
			printClientError(stderr, err, "enrollment")
			return 1
		}
		fmt.Fprintln(stdout, done)
		return 0
	}
	in, out, err := openEnrollmentTerminal()
	if err != nil {
		printClientError(stderr, safeClientError("enrollment requires an interactive terminal for deliberate secret handoff"), "enrollment")
		return 1
	}
	defer in.Close()
	defer out.Close()
	if err := os.MkdirAll(stateDir, 0700); err != nil {
		printClientError(stderr, err, "enrollment")
		return 1
	}
	err = identity.RunEnrollment(ctx, stateDir, values["url"], values["name"], values["identity"],
		func(ctx context.Context, p *identity.Provisional, secret identity.PairingSecret) error {
			// RunEnrollment holds the one live enrollment owner. A second
			// invocation cannot remove a result while the first sends ready.
			if err := identity.CleanupPrepared(ctx, preparedDirectory); err != nil {
				return err
			}
			pairErr := identity.PairEnrollment(ctx, p, secret, config.ConnectTimeout, preparedDirectory, func(ctx context.Context, selector, psk string) error {
				return confirmEnrollment(ctx, in, out, selector, psk)
			})
			public, _ := p.Public()
			saved, finishErr := finish(public.Selector)
			if finishErr != nil {
				if !saved {
					if pairErr == nil {
						return safeClientError("Prepared enrollment is unavailable; enrollment was not locally promoted.")
					}
					return pairErr
				}
				return finishErr
			}
			return nil
		})
	if err != nil {
		if errors.Is(err, identity.ErrEnrollmentClosed) {
			err = safeClientError(identity.ErrEnrollmentClosed.Error())
		} else if errors.Is(err, identity.ErrEnrollmentUnavailable) {
			err = safeClientError(identity.ErrEnrollmentUnavailable.Error())
		} else if errors.Is(err, identity.ErrEnrollmentSource) {
			err = safeClientError(identity.ErrEnrollmentSource.Error())
		}
		printClientError(stderr, err, "enrollment")
		return 1
	}
	fmt.Fprintln(stdout, done)
	return 0
}
