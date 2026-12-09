package main

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

func TestRecord(t *testing.T) {
	l := &statementLog{entries: make(chan logEntry, 3)}
	ctx := context.WithValue(context.Background(), principalKey{}, &principal{name: "ana", user: 3, token: 7})
	start := time.Now().Add(-1500 * time.Millisecond)
	l.record(ctx, "SELECT 1", start, 1, nil)
	l.record(ctx, "SELECT * FROM lake.crm.customers", start, -1, status.Error(codes.PermissionDenied, "ana has no read grant on lake.crm.customers"))
	l.record(ctx, "SELECT 1/0", start, -1, errors.New("Conversion Error: division by zero"))
	l.record(ctx, "SELECT 2", start, 1, nil)                  // the buffer is full: dropped, not blocking
	l.record(context.Background(), "SELECT 3", start, 1, nil) // no caller: not recorded
	var got []logEntry
	for range 3 {
		got = append(got, <-l.entries)
	}
	if e := got[0]; e.user != 3 || e.name != "ana" || e.token != 7 || e.rows != 1 || e.refused || e.errorMsg != "" || e.ms < 1500 || !e.at.Equal(start) {
		t.Errorf("a statement that ran: %+v", e)
	}
	if e := got[1]; !e.refused || e.rows != -1 || !strings.Contains(e.errorMsg, "no read grant") {
		t.Errorf("a refused statement: %+v", e)
	}
	if e := got[2]; e.refused || !strings.Contains(e.errorMsg, "division by zero") {
		t.Errorf("a statement that failed: %+v", e)
	}
	if l.dropped.Load() != 1 {
		t.Errorf("dropped %d, want 1", l.dropped.Load())
	}
	var nilLog *statementLog
	nilLog.record(ctx, "SELECT 1", start, 1, nil) // no log: does nothing
}

func TestClip(t *testing.T) {
	cases := []struct{ in, want string }{
		{"SELECT 1", "SELECT 1"},
		{"SELECT '\x00\xff'", "SELECT '\uFFFD'"}, // text PostgreSQL accepts
		{"åäö" + strings.Repeat("x", 100), "åäö" + strings.Repeat("x", 7) + "…"}, // characters, not bytes
	}
	for _, c := range cases {
		if got := clip(c.in, 10); got != c.want {
			t.Errorf("clip(%q) = %q, want %q", c.in, got, c.want)
		}
	}
}
