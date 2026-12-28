package main

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
	"go.mau.fi/whatsmeow/proto/waE2E"
)

var errFake = errors.New("fake")

func structured(t *testing.T, res *mcp.CallToolResult) map[string]any {
	t.Helper()
	b, _ := json.Marshal(res.StructuredContent)
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	return m
}

func keysOf(recs []any) []string {
	var out []string
	for _, r := range recs {
		m := r.(map[string]any)["message"].(map[string]any)
		out = append(out, m["key"].(string))
	}
	return out
}

func TestToolsAnnotations(t *testing.T) {
	setup(t)
	cs := session(t, server(t), readerKey)
	res, err := cs.ListTools(context.Background(), nil)
	if err != nil {
		t.Fatal(err)
	}
	seen := map[string]bool{}
	for _, tool := range res.Tools {
		seen[tool.Name] = true
		a := tool.Annotations
		if a == nil {
			t.Fatalf("%s has no annotations", tool.Name)
		}
		if !a.ReadOnlyHint || !a.IdempotentHint || a.OpenWorldHint == nil {
			t.Fatalf("%s annotations %+v", tool.Name, a)
		}
		if strings.ContainsAny(tool.Description, "\u2014\u2013") {
			t.Fatalf("%s: a dash in the description", tool.Name)
		}
	}
	want := []string{"list_chats", "read_messages", "read_around_message", "request_older_messages", "get_contact", "get_group"}
	for _, n := range want {
		if !seen[n] {
			t.Fatalf("missing %s", n)
		}
	}
	if len(seen) != len(want) {
		t.Fatalf("tools %v: every tool only reads", seen)
	}
}

func TestReadAroundAndChatsFromTheJournal(t *testing.T) {
	setup(t)
	loadFixtures(t)
	cs := session(t, server(t), readerKey)

	st := structured(t, call(t, cs, "list_chats", nil))
	chats := st["chats"].([]any)
	if len(chats) != 2 || chats[0].(map[string]any)["chat"] != ALEX ||
		chats[1].(map[string]any)["name"] != "Chess club" {
		t.Fatalf("chats %v", chats)
	}
	st = structured(t, call(t, cs, "list_chats", map[string]any{"query": "chess"}))
	if len(st["chats"].([]any)) != 1 {
		t.Fatal("query")
	}

	// Alex's chat, oldest first: A2, V1, Q1, A5, L1, L2 (A2 edited)
	res := call(t, cs, "read_messages", map[string]any{"chat": ALEX_LID, "limit": 3})
	st = structured(t, res)
	if got := strings.Join(keysOf(st["records"].([]any)), ","); got != "A5,L1,L2" {
		t.Fatalf("newest three: %s", got)
	}
	if st["earlier"].(map[string]any)["before"] != "A5" || st["later"] != nil ||
		st["where"] == "" || st["note"] == "" {
		t.Fatalf("handles %v", st)
	}
	st = structured(t, call(t, cs, "read_messages", map[string]any{"chat": ALEX, "before": "A5", "limit": 2}))
	if got := strings.Join(keysOf(st["records"].([]any)), ","); got != "V1,Q1" {
		t.Fatalf("before: %s", got)
	}
	if st["later"].(map[string]any)["after"] != "Q1" {
		t.Fatal("later handle")
	}
	st = structured(t, call(t, cs, "read_messages", map[string]any{"chat": ALEX, "after": "A2", "limit": 1}))
	if got := strings.Join(keysOf(st["records"].([]any)), ","); got != "V1" {
		t.Fatalf("after: %s", got)
	}
	res = call(t, cs, "read_messages", map[string]any{"chat": ALEX, "limit": 200})
	if !strings.Contains(text(res), "A2 ") || !strings.Contains(text(res), "no way!! (edited)") {
		t.Fatalf("edit not applied: %s", text(res))
	}
	for _, r := range structured(t, res)["records"].([]any) {
		if r.(map[string]any)["seq"] == nil {
			t.Fatal("a record without its seq")
		}
	}
	st = structured(t, call(t, cs, "read_around_message", map[string]any{"chat": ALEX, "message": "V1", "limit": 2}))
	if got := strings.Join(keysOf(st["records"].([]any)), ","); got != "A2,V1,Q1" {
		t.Fatalf("around: %s", got)
	}
	if !call(t, cs, "read_around_message", map[string]any{"chat": ALEX, "message": "nope"}).IsError {
		t.Fatal("unknown message")
	}
	if !call(t, cs, "read_messages", map[string]any{"chat": "4999@s.whatsapp.net"}).IsError {
		t.Fatal("unknown chat")
	}
}

func TestOlderWaitsForThePhonesAnswer(t *testing.T) {
	log := setup(t)
	loadFixtures(t)
	historySend = func(_ context.Context, m *waE2E.Message) (string, error) {
		log.history = append(log.history, m)
		go func() {
			time.Sleep(20 * time.Millisecond)
			chats := historyChunk(Rec{"syncType": "ON_DEMAND", "conversations": []any{Rec{
				"ID": ALEX, "messages": []any{Rec{"message": Rec{
					"key": Rec{"ID": "OLD1", "fromMe": false}, "messageTimestamp": "1600000000",
					"message": Rec{"conversation": "long ago"}}}}}}})
			answered(chats)
		}()
		return "R", nil
	}
	cs := session(t, server(t), readerKey)
	res := call(t, cs, "request_older_messages", map[string]any{"chat": ALEX})
	if res.IsError || strings.Join(keysOf(structured(t, res)["records"].([]any)), ",") != "OLD1" {
		t.Fatalf("older: %s", text(res))
	}
	historySend = func(context.Context, *waE2E.Message) (string, error) { return "R", nil }
	historyLast = time.Time{}
	olderWait = 50 * time.Millisecond
	defer func() { olderWait = 120 * time.Second }()
	if res := call(t, cs, "request_older_messages", map[string]any{"chat": ALEX}); !res.IsError ||
		!strings.Contains(text(res), "did not answer") {
		t.Fatalf("silent phone: %s", text(res))
	}
}

// TestNoCodePathWritesAnywhereElse drives every tool and door and checks that the only
// sends are the two allowed kinds, each to the own account: a request for older
// messages and a media retry receipt.
func TestNoCodePathWritesAnywhereElse(t *testing.T) {
	log := setup(t)
	loadFixtures(t)
	s := server(t)
	for _, key := range []string{readerKey, ownerKey} {
		cs := session(t, s, key)
		call(t, cs, "list_chats", nil)
		call(t, cs, "read_messages", map[string]any{"chat": BEA})
		call(t, cs, "read_messages", map[string]any{"chat": GROUP})
		call(t, cs, "read_around_message", map[string]any{"chat": GROUP, "message": "G1"})
		call(t, cs, "get_contact", map[string]any{"phone": "+49 170 0000002"})
		call(t, cs, "get_group", map[string]any{"jid": GROUP})
		historyLast = time.Time{}
		olderWait = 10 * time.Millisecond
		call(t, cs, "request_older_messages", map[string]any{"chat": BEA + " " + GROUP})
		historyLast = time.Time{}
		call(t, cs, "request_older_messages", map[string]any{"chat": GROUP})
		olderWait = 120 * time.Second
		for _, d := range [][3]string{{"GET", "/admin/status", ""}, {"GET", "/admin/qr", ""},
			{"GET", "/admin/media/retry", ""}, {"POST", "/admin/media/download", `{"direct_path":"/v/x"}`}} {
			req(t, s, d[0], d[1], key, d[2])
		}
		historyLast = time.Time{}
		req(t, s, "POST", "/admin/older", key, `{"chat":"`+GROUP+`"}`)
	}
	for _, m := range log.history {
		if m.GetProtocolMessage().GetType() != waE2E.ProtocolMessage_PEER_DATA_OPERATION_REQUEST_MESSAGE {
			t.Fatal("a history send that is not a request to the own phone")
		}
	}
	if len(log.history) == 0 {
		t.Fatal("the older paths were not driven")
	}
}

func TestIndexedWindowsTieBreakPrecedenceDeletesEditsAndLegacyBackfill(t *testing.T) {
	setup(t)
	chat := "491700008888@s.whatsapp.net"
	sha := strings.Repeat("ab", 32)
	// Five messages, with M2 and M3 sharing identical timestamp T0+2000 (tie-broken by seq).
	recs := []Rec{
		{"kind": "message", "chat": Rec{"key": chat, "kind": "dm", "peer": Rec{"key": chat, "push_name": "Zoe"}},
			"message": Rec{"key": "M1", "ts": T0 + 1000, "from_me": false, "type": "text", "text": "first"}},
		{"kind": "message", "chat": Rec{"key": chat, "kind": "dm"},
			"message": Rec{"key": "M2", "ts": T0 + 2000, "from_me": true, "type": "text", "text": "tie-a"}},
		{"kind": "message", "chat": Rec{"key": chat, "kind": "dm"},
			"message": Rec{"key": "M3", "ts": T0 + 2000, "from_me": false, "type": "media", "text": "pic",
				"media": Rec{"type": "photo", "ref": Rec{"file_sha256": sha}}}},
		{"kind": "message", "chat": Rec{"key": chat, "kind": "dm"},
			"message": Rec{"key": "M4", "ts": T0 + 3000, "from_me": false, "type": "text", "text": "fourth"}},
		{"kind": "message", "chat": Rec{"key": chat, "kind": "dm", "peer": Rec{"key": chat, "push_name": "Zoe"}},
			"message": Rec{"key": "M5", "ts": T0 + 4000, "from_me": true, "type": "text", "text": "fifth"}},
		{"kind": "edit", "chat_key": chat, "message_key": "M1", "ts": T0 + 5000, "text": "first-v2"},
		{"kind": "edit", "chat_key": chat, "message_key": "M4", "ts": T0 + 5100, "text": "fourth-v2"},
		{"kind": "delete", "chat_key": chat, "message_key": "", "message_keys": []any{"M2", "M5"}, "ts": T0 + 6000},
	}
	if _, err := jr.AppendBatch(recs); err != nil {
		t.Fatal(err)
	}

	oldest, err := jr.OldestMessage(chat)
	if err != nil || oldest == nil || oldest.Key != "M1" || str(obj(oldest.Rec, "message"), "text") != "first-v2" {
		t.Fatalf("OldestMessage: %+v err=%v", oldest, err)
	}

	// Tie-breaking identical timestamps: before M3 includes M2; after M2 includes M3.
	beforeM3, hasE, hasL, err := jr.ReadMessages(chat, "M3", "", 10)
	if err != nil || hasE || !hasL || len(beforeM3) != 2 || beforeM3[0].Key != "M1" || beforeM3[1].Key != "M2" {
		t.Fatalf("before M3: %v e=%v l=%v err=%v", beforeM3, hasE, hasL, err)
	}
	afterM2, hasE, hasL, err := jr.ReadMessages(chat, "", "M2", 2)
	if err != nil || !hasE || !hasL || len(afterM2) != 2 || afterM2[0].Key != "M3" || afterM2[1].Key != "M4" {
		t.Fatalf("after M2: %v e=%v l=%v err=%v", afterM2, hasE, hasL, err)
	}

	// Before takes precedence when both Before and After are supplied.
	both, _, _, err := jr.ReadMessages(chat, "M4", "M1", 2)
	if err != nil || len(both) != 2 || both[0].Key != "M2" || both[1].Key != "M3" {
		t.Fatalf("Before over After precedence: %v err=%v", both, err)
	}

	// Deleted messages stay in output with "(deleted)" and edited messages show "(edited)".
	cs := session(t, server(t), readerKey)
	res := call(t, cs, "read_messages", map[string]any{"chat": chat, "limit": 3})
	outText := text(res)
	if !strings.Contains(outText, "fourth-v2 (edited)") || !strings.Contains(outText, "fifth (deleted)") {
		t.Fatalf("rendered changes missing: %s", outText)
	}

	// ReadAround returns 2*(limit/2)+1 rows around M3 (limit=2 -> M2, M3, M4 = 3 rows).
	aroundRes := call(t, cs, "read_around_message", map[string]any{"chat": chat, "message": "M3", "limit": 2})
	if got := strings.Join(keysOf(structured(t, aroundRes)["records"].([]any)), ","); got != "M2,M3,M4" {
		t.Fatalf("around 2*(2/2)+1: got %s", got)
	}
	if !strings.Contains(text(aroundRes), "tie-a (deleted)") {
		t.Fatalf("deleted in around window: %s", text(aroundRes))
	}

	// Simulate pre-upgrade journal.db by clearing index tables and kv['journal_index_v1'], then reopening.
	dbPath := jr.Get("__unused__", "")
	_ = dbPath
	if _, err := jr.db.Exec(`DELETE FROM chat_messages; DELETE FROM chat_deletes; DELETE FROM media_refs;
		DELETE FROM kv WHERE key = 'journal_index_v1'`); err != nil {
		t.Fatal(err)
	}
	reopened, err := OpenJournal(stateDir + "/journal.db")
	if err != nil {
		t.Fatal(err)
	}
	_ = jr.Close()
	jr = reopened
	if jr.ChatName(chat) != "Zoe" {
		t.Fatalf("ChatName after backfill: %q", jr.ChatName(chat))
	}
	win, _, _, err := jr.ReadMessages(chat, "", "", 10)
	if err != nil || len(win) != 5 || !win[1].Deleted || !win[4].Deleted ||
		str(obj(win[0].Rec, "message"), "text") != "first-v2" {
		t.Fatalf("window after legacy backfill: %+v err=%v", win, err)
	}
	var refCount int
	if err := jr.ro.QueryRow("SELECT COUNT(*) FROM media_refs WHERE chat_key = ? AND sha256 = ?", chat, sha).Scan(&refCount); err != nil || refCount != 1 {
		t.Fatalf("media_refs after backfill: count=%d err=%v", refCount, err)
	}
}
