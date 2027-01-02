package identity

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"time"
)

// activeName is the file in enrolled/ that names the one enrollment that every
// command of this client uses. It holds only the public request selector.
const activeName = "active"

// SetActive makes a completely enrolled record the active one. The record that
// was active before stays saved. After a failure the old or the new choice is in
// place, and never a broken one. The caller must hold the enrollment owner, as for
// Promote.
//
// On Windows the replacement is not written through yet. A power loss right after
// it can undo it. This must change before an ordinary command uses it.
func SetActive(ctx context.Context, stateRoot, selector string) error {
	directory := filepath.Join(stateRoot, "enrolled")
	if _, _, _, err := loadStoredEnrollment(directory, selector, 1); err != nil {
		return err
	}
	root, dir, err := custodyRoot(directory, false)
	if err != nil {
		return err
	}
	defer dir.Close()
	final := filepath.Join(root, activeName)
	pending := final + ".pending"
	if err := removeCustodyFile(pending, 1); err != nil { // Left by a killed writer.
		return err
	}
	f, err := nativeOpenCustody(pending, false, true)
	if err != nil {
		return err
	}
	defer f.Close()
	if err := checkBoundCustody(f, false, false, 1); err != nil {
		return err
	}
	if _, err := f.WriteString(selector); err != nil {
		return err
	}
	if err := f.Sync(); err != nil {
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	// Windows refuses to replace a file while a command reads it. That is short.
	for try := 0; ; try++ {
		err := os.Rename(pending, final)
		if err == nil {
			return nativeSyncCustody(root)
		}
		if try == 50 || ctx.Err() != nil {
			return err
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// ActiveEnrollment returns the selector of the active enrollment. Without one the
// error is os.ErrNotExist. It never picks a saved record itself.
func ActiveEnrollment(stateRoot string) (string, error) {
	// An enrollment can replace the file while it is opened and checked. The file is
	// then complete again at once, so only a lasting damage is an error.
	for try := 0; ; try++ {
		selector, err := readActive(stateRoot)
		if err == nil || errors.Is(err, os.ErrNotExist) || try == 5 {
			return selector, err
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// OtherActive reports whether the active enrollment is another one and can be used.
// The selector of a missing, damaged or expired record does not count.
func OtherActive(stateRoot, selector string, now time.Time) bool {
	active, err := ActiveEnrollment(stateRoot)
	if err != nil || active == selector {
		return false
	}
	_, err = LoadNativeIdentity(stateRoot, active, now)
	return err == nil
}

func readActive(stateRoot string) (string, error) {
	root, dir, err := custodyRoot(filepath.Join(stateRoot, "enrolled"), false)
	if err != nil {
		return "", err
	}
	defer dir.Close()
	f, err := nativeOpenCustody(filepath.Join(root, activeName), false, false)
	if err != nil {
		return "", err
	}
	defer f.Close()
	if err := checkBoundCustody(f, false, false, 1); err != nil {
		return "", err
	}
	raw, err := io.ReadAll(io.LimitReader(f, 64))
	if err != nil {
		return "", err
	}
	if _, _, err := custodyNames(root, string(raw)); err != nil {
		return "", err
	}
	return string(raw), nil
}
