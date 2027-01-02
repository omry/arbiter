package identity

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestNewestEnrollmentIsTheActiveOne(t *testing.T) {
	root, ctx := custodyTestDir(t), context.Background()
	var selectors []string
	for range 2 {
		p, raw, _ := portableFixture(t, 0, 0)
		savePortableFixture(t, p, raw, root, "enrolled")
		selectors = append(selectors, p.record.Selector)
	}
	// A saved record alone is never chosen.
	if _, err := ActiveEnrollment(root); !errors.Is(err, os.ErrNotExist) {
		t.Fatal(err)
	}
	pending := filepath.Join(root, "enrolled", activeName+".pending")
	for _, selector := range append(selectors, selectors[1]) {
		if err := SetActive(ctx, root, selector); err != nil {
			t.Fatal(err)
		}
		if active, err := ActiveEnrollment(root); err != nil || active != selector {
			t.Fatalf("active %q: %v", active, err)
		}
		// A writer that was killed leaves this. The next one starts again.
		f, err := nativeOpenCustody(pending, false, true)
		if err != nil {
			t.Fatal(err)
		}
		f.Close()
	}
	// A failure leaves the old choice.
	stopped, cancel := context.WithCancel(ctx)
	cancel()
	for _, err := range []error{
		SetActive(stopped, root, selectors[0]),
		SetActive(ctx, root, strings.Repeat("A", 22)),
		SetActive(ctx, root, "../other"),
	} {
		if active, readErr := ActiveEnrollment(root); err == nil || readErr != nil || active != selectors[1] {
			t.Fatalf("active %q after %v: %v", active, err, readErr)
		}
	}
	for _, selector := range selectors {
		if _, err := os.Stat(filepath.Join(root, "enrolled", selector+".json")); err != nil {
			t.Fatal("a saved enrollment is gone", err)
		}
	}
}

func TestDamagedActiveEnrollmentIsNotAMissingOne(t *testing.T) {
	root := custodyTestDir(t)
	p, raw, _ := portableFixture(t, 0, 0)
	savePortableFixture(t, p, raw, root, "enrolled")
	path := filepath.Join(root, "enrolled", activeName)
	for _, text := range []string{"", "first", p.record.Selector + "\n", strings.Repeat("A", 1000)} {
		if err := SetActive(context.Background(), root, p.record.Selector); err != nil {
			t.Fatal(err)
		}
		f, err := os.OpenFile(path, os.O_WRONLY|os.O_TRUNC, 0)
		if err != nil {
			t.Fatal(err)
		}
		f.WriteString(text)
		f.Close()
		if active, err := ActiveEnrollment(root); err == nil || errors.Is(err, os.ErrNotExist) {
			t.Fatalf("%q gives %q: %v", text, active, err)
		}
	}
}

func TestCommandsReadWhileEnrollmentsReplaceTheActiveOne(t *testing.T) {
	root := custodyTestDir(t)
	selectors := map[string]bool{}
	for range 2 {
		p, raw, _ := portableFixture(t, 0, 0)
		savePortableFixture(t, p, raw, root, "enrolled")
		selectors[p.record.Selector] = true
		if err := SetActive(context.Background(), root, p.record.Selector); err != nil {
			t.Fatal(err)
		}
	}
	stop, failures := make(chan struct{}), make(chan error, 4)
	var readers sync.WaitGroup
	for range 4 {
		readers.Add(1)
		go func() {
			defer readers.Done()
			for {
				select {
				case <-stop:
					return
				default:
				}
				if active, err := ActiveEnrollment(root); err != nil || !selectors[active] {
					failures <- fmt.Errorf("read %q: %w", active, err)
					return
				}
			}
		}()
	}
	for range 100 {
		for selector := range selectors {
			if err := SetActive(context.Background(), root, selector); err != nil {
				t.Error(err)
			}
		}
	}
	close(stop)
	readers.Wait()
	select {
	case err := <-failures:
		t.Fatal(err)
	default:
	}
}

// A completed enrollment that is resumed must not replace another usable one.
func TestOnlyAUsableEnrollmentCountsAsAnotherActiveOne(t *testing.T) {
	root, ctx := custodyTestDir(t), context.Background()
	save := func(accessAgo time.Duration) (string, time.Time) {
		p, raw, now := portableFixture(t, 0, accessAgo)
		savePortableFixture(t, p, raw, root, "enrolled")
		return p.record.Selector, now
	}
	resumed, now := save(0)
	other, _ := save(0)
	expired, _ := save(366 * 24 * time.Hour)
	if OtherActive(root, resumed, now) {
		t.Fatal("there is no active enrollment")
	}
	for _, tt := range []struct {
		active string
		want   bool
	}{{resumed, false}, {other, true}, {expired, false}} {
		if err := SetActive(ctx, root, tt.active); err != nil {
			t.Fatal(err)
		}
		if got := OtherActive(root, resumed, now); got != tt.want {
			t.Errorf("%+v: %v", tt, got)
		}
	}
	// Its record is gone, and only the selector is left.
	if err := SetActive(ctx, root, other); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(filepath.Join(root, "enrolled", other+".json")); err != nil {
		t.Fatal(err)
	}
	if OtherActive(root, resumed, now) {
		t.Error("an enrollment without a record counts")
	}
}
