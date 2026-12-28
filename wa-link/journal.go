// The journal: everything wa-link learns, as canonical records with a rising seq, in
// <state>/journal.db. Never pruned but by the user: it is the device's complete copy and
// the only source any app instance needs (GET /feed?after=0 gives the whole history),
// except the chats the user deleted and ignored (`ignored`: their records and files are
// gone, and nothing of them is journaled again until they are included again). `kv`
// holds the phone's answers to media retries (media.go).
package main

import (
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

const journalSchema = `
CREATE TABLE IF NOT EXISTS journal (
    seq         INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,
    chat_key    TEXT NOT NULL DEFAULT '',
    message_key TEXT NOT NULL DEFAULT '',
    ts          INTEGER NOT NULL DEFAULT 0,
    hash        TEXT NOT NULL,
    body        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS journal_key ON journal (kind, chat_key, message_key, seq);
CREATE INDEX IF NOT EXISTS journal_chat_ts ON journal (chat_key, ts);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS ignored (chat_key TEXT PRIMARY KEY, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS chat_messages (
    chat_key    TEXT NOT NULL,
    message_key TEXT NOT NULL,
    ts          INTEGER NOT NULL,
    seq         INTEGER NOT NULL,
    PRIMARY KEY (chat_key, message_key)
);
CREATE INDEX IF NOT EXISTS chat_messages_order ON chat_messages (chat_key, ts, seq);
CREATE INDEX IF NOT EXISTS chat_messages_seq ON chat_messages (chat_key, seq);
CREATE TABLE IF NOT EXISTS chat_deletes (
    chat_key    TEXT NOT NULL,
    message_key TEXT NOT NULL,
    PRIMARY KEY (chat_key, message_key)
);
CREATE TABLE IF NOT EXISTS media_refs (
    sha256   TEXT NOT NULL,
    chat_key TEXT NOT NULL,
    PRIMARY KEY (sha256, chat_key)
);
CREATE INDEX IF NOT EXISTS media_refs_chat ON media_refs (chat_key);
-- what the chat bridge kept, in a journal from before it was removed
DROP TABLE IF EXISTS sent;
DELETE FROM kv WHERE key = 'marker';
`

var (
	errChatEmpty   = errors.New("No message of this chat is known.")
	errMsgNotFound = errors.New("That message is not in this chat.")
)

func sqliteURI(path, rawQuery string) (string, error) {
	abs, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	u := url.URL{Scheme: "file", Path: filepath.ToSlash(abs), RawQuery: rawQuery}
	return u.String(), nil
}

type Journal struct {
	db     *sql.DB
	ro     *sql.DB
	mu     sync.Mutex
	head   int64
	wake   chan struct{} // closed when a row is appended, then replaced
	wakeMu sync.Mutex
}

func OpenJournal(path string) (*Journal, error) {
	rwURI, err := sqliteURI(path, "_busy_timeout=10000&_journal_mode=WAL&_synchronous=NORMAL&_foreign_keys=1&_txlock=immediate")
	if err != nil {
		return nil, err
	}
	db, err := sql.Open("sqlite", rwURI)
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	if _, err := db.Exec(journalSchema); err != nil {
		db.Close()
		return nil, err
	}
	j := &Journal{db: db, wake: make(chan struct{})}
	if err := j.initIndexesAndHead(); err != nil {
		db.Close()
		return nil, err
	}
	roURI, err := sqliteURI(path, "_busy_timeout=10000&_journal_mode=WAL&_synchronous=NORMAL&_query_only=1")
	if err != nil {
		db.Close()
		return nil, err
	}
	ro, err := sql.Open("sqlite", roURI)
	if err != nil {
		db.Close()
		return nil, err
	}
	ro.SetMaxOpenConns(4)
	if err := ro.Ping(); err != nil {
		ro.Close()
		db.Close()
		return nil, err
	}
	j.ro = ro
	return j, nil
}

func (j *Journal) initIndexesAndHead() error {
	var idxDone string
	_ = j.db.QueryRow("SELECT value FROM kv WHERE key = 'journal_index_v1'").Scan(&idxDone)

	var maxSeq int64
	if err := j.db.QueryRow("SELECT COALESCE(MAX(seq), 0) FROM journal").Scan(&maxSeq); err != nil {
		return err
	}
	var headStr string
	var kvHead int64
	if j.db.QueryRow("SELECT value FROM kv WHERE key = 'journal_head'").Scan(&headStr) == nil {
		kvHead, _ = strconv.ParseInt(headStr, 10, 64)
	}
	head := maxSeq
	if kvHead > head {
		head = kvHead
	}

	if idxDone != "1" {
		tx, err := j.db.Begin()
		if err != nil {
			return err
		}
		defer tx.Rollback()
		rows, err := tx.Query("SELECT seq, kind, chat_key, message_key, ts, body FROM journal ORDER BY seq ASC")
		if err != nil {
			return err
		}
		type item struct {
			seq               int64
			kind, chat, mkey  string
			ts                int64
			body              string
		}
		var all []item
		for rows.Next() {
			var it item
			if err := rows.Scan(&it.seq, &it.kind, &it.chat, &it.mkey, &it.ts, &it.body); err != nil {
				rows.Close()
				return err
			}
			all = append(all, it)
		}
		if err := rows.Err(); err != nil {
			rows.Close()
			return err
		}
		rows.Close()

		for _, it := range all {
			if it.seq > head {
				head = it.seq
			}
			switch it.kind {
			case "message":
				if it.chat != "" && it.mkey != "" {
					if _, err := tx.Exec(`INSERT INTO chat_messages (chat_key, message_key, ts, seq)
						VALUES (?, ?, ?, ?)
						ON CONFLICT (chat_key, message_key) DO UPDATE SET ts = excluded.ts, seq = excluded.seq`,
						it.chat, it.mkey, it.ts, it.seq); err != nil {
						return err
					}
				}
				if it.chat != "" && strings.Contains(it.body, "sha256") {
					var r Rec
					if json.Unmarshal([]byte(it.body), &r) == nil {
						for _, sha := range messageMediaShas(r) {
							if _, err := tx.Exec(`INSERT OR IGNORE INTO media_refs (sha256, chat_key) VALUES (?, ?)`,
								sha, it.chat); err != nil {
								return err
							}
						}
					}
				}
			case "delete":
				if it.chat != "" {
					var r Rec
					if json.Unmarshal([]byte(it.body), &r) == nil {
						for _, dk := range deleteKeys(r) {
							if _, err := tx.Exec(`INSERT OR IGNORE INTO chat_deletes (chat_key, message_key) VALUES (?, ?)`,
								it.chat, dk); err != nil {
								return err
							}
						}
					}
				}
			}
		}
		if _, err := tx.Exec(`INSERT INTO kv (key, value) VALUES ('journal_head', ?)
			ON CONFLICT (key) DO UPDATE SET value = excluded.value`, strconv.FormatInt(head, 10)); err != nil {
			return err
		}
		if _, err := tx.Exec(`INSERT INTO kv (key, value) VALUES ('journal_index_v1', '1')
			ON CONFLICT (key) DO UPDATE SET value = excluded.value`); err != nil {
			return err
		}
		if err := tx.Commit(); err != nil {
			return err
		}
	} else if head > kvHead {
		if _, err := j.db.Exec(`INSERT INTO kv (key, value) VALUES ('journal_head', ?)
			ON CONFLICT (key) DO UPDATE SET value = excluded.value`, strconv.FormatInt(head, 10)); err != nil {
			return err
		}
	}
	j.head = head
	return nil
}

func (j *Journal) Close() error {
	var err1 error
	if j.ro != nil {
		err1 = j.ro.Close()
	}
	err2 := j.db.Close()
	if err1 != nil {
		return err1
	}
	return err2
}

func (j *Journal) Head() int64 {
	j.mu.Lock()
	defer j.mu.Unlock()
	return j.head
}

// Wait returns a channel that is closed at the next append.
func (j *Journal) Wait() <-chan struct{} {
	j.wakeMu.Lock()
	defer j.wakeMu.Unlock()
	return j.wake
}

func (j *Journal) ring() {
	j.wakeMu.Lock()
	close(j.wake)
	j.wake = make(chan struct{})
	j.wakeMu.Unlock()
}

func deleteKeys(r Rec) []string {
	var keys []string
	for _, k := range list(r, "message_keys") {
		if s, ok := k.(string); ok && s != "" {
			keys = append(keys, s)
		}
	}
	if ks, ok := r["message_keys"].([]string); ok {
		for _, s := range ks {
			if s != "" {
				keys = append(keys, s)
			}
		}
	}
	return keys
}

func messageMediaShas(r Rec) []string {
	media := obj(obj(r, "message"), "media")
	if media == nil {
		return nil
	}
	var out []string
	if sha := str(obj(media, "ref"), "file_sha256"); shaRe.MatchString(sha) {
		out = append(out, sha)
	}
	for _, item := range list(media, "files") {
		if fm, ok := item.(map[string]any); ok {
			if sha := str(fm, "sha256"); shaRe.MatchString(sha) {
				out = append(out, sha)
			}
		}
	}
	if files, ok := media["files"].([]Rec); ok {
		for _, fm := range files {
			if sha := str(fm, "sha256"); shaRe.MatchString(sha) {
				out = append(out, sha)
			}
		}
	}
	return out
}

// recordKeys: the columns a record is found by.
func recordKeys(r Rec) (kind, chat, msg string, ts int64) {
	kind, _ = r["kind"].(string)
	switch kind {
	case "message":
		chat = str(obj(r, "chat"), "key")
		m := obj(r, "message")
		msg = str(m, "key")
		ts = tsMs(m["ts"])
	case "chat":
		chat = str(obj(r, "chat"), "key")
	case "person":
		msg = str(obj(r, "person"), "key")
	case "delete":
		chat = str(r, "chat_key")
		msg = strings.Join(deleteKeys(r), ",")
		ts = tsMs(r["ts"])
	default:
		chat = str(r, "chat_key")
		msg = str(r, "message_key")
		ts = tsMs(r["ts"])
	}
	return
}

func appendTx(tx *sql.Tx, r Rec, baseHead int64, ignoredCache map[string]bool) (int64, error) {
	kind, chat, msg, ts := recordKeys(r)
	if kind == "" {
		return 0, errors.New("record without kind")
	}
	if chat != "" {
		ig, seen := ignoredCache[chat]
		if !seen {
			var one int
			ig = tx.QueryRow("SELECT 1 FROM ignored WHERE chat_key = ?", chat).Scan(&one) == nil
			ignoredCache[chat] = ig
		}
		if ig {
			return 0, nil
		}
	}
	body, err := json.Marshal(r)
	if err != nil {
		return 0, err
	}
	sum := sha256.Sum256(body)
	hash := hex.EncodeToString(sum[:])
	// state-like records (a name) repeat only when they differ from the latest one, so a
	// name changed back is journaled; event-like ones (a message, an edit, the phone's
	// word on a chat) never repeat, so history the phone sends twice journals nothing
	q := `SELECT hash FROM journal WHERE kind = ? AND chat_key = ? AND message_key = ?
		AND hash = ? LIMIT 1`
	if kind == "person" || kind == "chat" {
		q = `SELECT hash FROM (SELECT hash FROM journal WHERE kind = ? AND chat_key = ?
			AND message_key = ? ORDER BY seq DESC LIMIT 1) WHERE hash = ?`
	}
	var same string
	if tx.QueryRow(q, kind, chat, msg, hash).Scan(&same) == nil {
		return 0, nil
	}
	nextSeq := baseHead + 1
	if _, err := tx.Exec(`INSERT INTO journal (seq, kind, chat_key, message_key, ts, hash, body)
		VALUES (?, ?, ?, ?, ?, ?, ?)`, nextSeq, kind, chat, msg, ts, hash, string(body)); err != nil {
		return 0, err
	}
	switch kind {
	case "message":
		if chat != "" && msg != "" {
			if _, err := tx.Exec(`INSERT INTO chat_messages (chat_key, message_key, ts, seq)
				VALUES (?, ?, ?, ?)
				ON CONFLICT (chat_key, message_key) DO UPDATE SET ts = excluded.ts, seq = excluded.seq`,
				chat, msg, ts, nextSeq); err != nil {
				return 0, err
			}
		}
		if chat != "" {
			for _, sha := range messageMediaShas(r) {
				if _, err := tx.Exec(`INSERT OR IGNORE INTO media_refs (sha256, chat_key) VALUES (?, ?)`,
					sha, chat); err != nil {
					return 0, err
				}
			}
		}
	case "delete":
		if chat != "" {
			for _, dk := range deleteKeys(r) {
				if _, err := tx.Exec(`INSERT OR IGNORE INTO chat_deletes (chat_key, message_key) VALUES (?, ?)`,
					chat, dk); err != nil {
					return 0, err
				}
			}
		}
	}
	return nextSeq, nil
}

// AppendBatch journals a slice of records inside one immediate transaction.
// Returns the last assigned seq (0 when every record was ignored or already present).
func (j *Journal) AppendBatch(recs []Rec) (int64, error) {
	if len(recs) == 0 {
		return 0, nil
	}
	j.mu.Lock()
	tx, err := j.db.Begin()
	if err != nil {
		j.mu.Unlock()
		return 0, err
	}
	ignoredCache := make(map[string]bool)
	curHead := j.head
	var lastSeq int64
	for _, r := range recs {
		seq, err := appendTx(tx, r, curHead, ignoredCache)
		if err != nil {
			_ = tx.Rollback()
			j.mu.Unlock()
			return 0, err
		}
		if seq > 0 {
			curHead = seq
			lastSeq = seq
		}
	}
	if lastSeq == 0 {
		_ = tx.Rollback()
		j.mu.Unlock()
		return 0, nil
	}
	if _, err := tx.Exec(`INSERT INTO kv (key, value) VALUES ('journal_head', ?)
		ON CONFLICT (key) DO UPDATE SET value = excluded.value`, strconv.FormatInt(curHead, 10)); err != nil {
		_ = tx.Rollback()
		j.mu.Unlock()
		return 0, err
	}
	if err := tx.Commit(); err != nil {
		j.mu.Unlock()
		return 0, err
	}
	j.head = curHead
	j.mu.Unlock()
	j.ring()
	return lastSeq, nil
}

// Append journals a record unless it is already there. Returns the seq (0 when nothing
// was appended).
func (j *Journal) Append(r Rec) (int64, error) {
	return j.AppendBatch([]Rec{r})
}

type Row struct {
	Seq  int64
	Body string
}

// Line: the record as the feed sends it, seq first.
func (r Row) Line() string {
	if len(r.Body) < 2 || r.Body == "{}" {
		return fmt.Sprintf(`{"seq":%d}`, r.Seq)
	}
	return fmt.Sprintf(`{"seq":%d,%s`, r.Seq, r.Body[1:])
}

// Rec: the record with its seq.
func (r Row) Rec() Rec {
	var m Rec
	_ = json.Unmarshal([]byte(r.Body), &m)
	if m == nil {
		m = Rec{}
	}
	m["seq"] = r.Seq
	return m
}

func (j *Journal) rows(q string, args ...any) ([]Row, error) {
	rs, err := j.ro.Query(q, args...)
	if err != nil {
		return nil, err
	}
	defer rs.Close()
	var out []Row
	for rs.Next() {
		var r Row
		if err := rs.Scan(&r.Seq, &r.Body); err != nil {
			return nil, err
		}
		out = append(out, r)
	}
	return out, rs.Err()
}

func (j *Journal) After(after int64, limit int) ([]Row, error) {
	return j.rows("SELECT seq, body FROM journal WHERE seq > ? ORDER BY seq LIMIT ?", after, limit)
}

// ---- deleted and ignored chats ---------------------------------------------------------

// Ignore deletes every record of these chats and their kept files (a file another chat's
// record names stays), and keeps them out from now on. Returns the records deleted.
func (j *Journal) Ignore(chats []string) (int64, error) {
	j.mu.Lock()
	defer j.mu.Unlock()
	tx, err := j.db.Begin()
	if err != nil {
		return 0, err
	}
	defer tx.Rollback()
	files := map[string]bool{}
	var deleted int64
	for _, chat := range chats {
		rs, err := tx.Query("SELECT sha256 FROM media_refs WHERE chat_key = ?", chat)
		if err != nil {
			return 0, err
		}
		for rs.Next() {
			var sha string
			if err := rs.Scan(&sha); err == nil && shaRe.MatchString(sha) {
				files[sha] = true
			}
		}
		if err := rs.Err(); err != nil {
			rs.Close()
			return 0, err
		}
		rs.Close()
		if _, err := tx.Exec("DELETE FROM media_refs WHERE chat_key = ?", chat); err != nil {
			return 0, err
		}
		if _, err := tx.Exec("DELETE FROM chat_messages WHERE chat_key = ?", chat); err != nil {
			return 0, err
		}
		if _, err := tx.Exec("DELETE FROM chat_deletes WHERE chat_key = ?", chat); err != nil {
			return 0, err
		}
		res, err := tx.Exec("DELETE FROM journal WHERE chat_key = ?", chat)
		if err != nil {
			return 0, err
		}
		n, _ := res.RowsAffected()
		deleted += n
		if _, err := tx.Exec("INSERT OR IGNORE INTO ignored (chat_key, at) VALUES (?, ?)",
			chat, now()); err != nil {
			return 0, err
		}
	}
	if _, err := tx.Exec(`INSERT INTO kv (key, value) VALUES ('journal_head', ?)
		ON CONFLICT (key) DO UPDATE SET value = excluded.value`, strconv.FormatInt(j.head, 10)); err != nil {
		return 0, err
	}
	var gone []string
	for sha := range files {
		var one int
		if tx.QueryRow("SELECT 1 FROM media_refs WHERE sha256 = ? LIMIT 1", sha).Scan(&one) != nil {
			gone = append(gone, sha)
		}
	}
	if err := tx.Commit(); err != nil {
		return 0, err
	}
	for _, sha := range gone {
		_ = os.Remove(filepath.Join(stateDir, "media", sha))
	}
	return deleted, nil
}

// Unignore: a chat included again; what comes of it from now on is journaled.
func (j *Journal) Unignore(chat string) error {
	j.mu.Lock()
	defer j.mu.Unlock()
	_, err := j.db.Exec("DELETE FROM ignored WHERE chat_key = ?", chat)
	return err
}

func (j *Journal) Ignored() ([]string, error) {
	rs, err := j.ro.Query("SELECT chat_key FROM ignored ORDER BY chat_key")
	if err != nil {
		return nil, err
	}
	defer rs.Close()
	out := []string{}
	for rs.Next() {
		var k string
		if err := rs.Scan(&k); err != nil {
			return nil, err
		}
		out = append(out, k)
	}
	return out, rs.Err()
}

// handleIgnored: the chats the user deleted and ignored (owner only).
//
//	GET    /admin/ignored              -> {"chats": [...]}
//	POST   /admin/ignored {"chats"}    -> {"deleted": n}: their records and files go, and
//	                                      nothing of them is journaled again
//	DELETE /admin/ignored?chat=<key>   -> {"ok": true}: included again
func (j *Journal) handleIgnored(w http.ResponseWriter, r *http.Request) {
	switch r.Method {
	case http.MethodGet:
		chats, err := j.Ignored()
		if err != nil {
			writeJSON(w, 500, map[string]string{"error": err.Error()})
			return
		}
		writeJSON(w, 200, map[string]any{"chats": chats})
	case http.MethodPost:
		var body struct {
			Chats []string `json:"chats"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || len(body.Chats) == 0 {
			writeJSON(w, 400, map[string]string{"error": "need chats"})
			return
		}
		for _, c := range body.Chats {
			if c == "" {
				writeJSON(w, 400, map[string]string{"error": "need chats"})
				return
			}
		}
		n, err := j.Ignore(body.Chats)
		if err != nil {
			writeJSON(w, 500, map[string]string{"error": err.Error()})
			return
		}
		writeJSON(w, 200, map[string]any{"deleted": n})
	case http.MethodDelete:
		chat := r.URL.Query().Get("chat")
		if chat == "" {
			writeJSON(w, 400, map[string]string{"error": "need chat"})
			return
		}
		if err := j.Unignore(chat); err != nil {
			writeJSON(w, 500, map[string]string{"error": err.Error()})
			return
		}
		writeJSON(w, 200, map[string]any{"ok": true})
	default:
		writeJSON(w, 405, map[string]string{"error": "GET, POST or DELETE only"})
	}
}

// ---- settings ----------------------------------------------------------------------------

func (j *Journal) Get(key, def string) string {
	var v string
	if j.ro.QueryRow("SELECT value FROM kv WHERE key = ?", key).Scan(&v) != nil {
		return def
	}
	return v
}

func (j *Journal) Set(key, value string) error {
	j.mu.Lock()
	defer j.mu.Unlock()
	_, err := j.db.Exec(`INSERT INTO kv (key, value) VALUES (?, ?)
		ON CONFLICT (key) DO UPDATE SET value = excluded.value`, key, value)
	return err
}

// ---- reading chats back (the tools) ------------------------------------------------------

// Msg: a message as the tools show it: its latest record, edits and deletion applied.
type Msg struct {
	Seq     int64
	Key     string
	TS      int64
	Rec     Rec // the canonical message record, seq included
	Deleted bool
}

func (j *Journal) scanMsgs(q string, args ...any) ([]Msg, error) {
	rs, err := j.ro.Query(q, args...)
	if err != nil {
		return nil, err
	}
	defer rs.Close()
	var out []Msg
	for rs.Next() {
		var seq, ts int64
		var key, body string
		if err := rs.Scan(&seq, &key, &ts, &body); err != nil {
			return nil, err
		}
		out = append(out, Msg{Seq: seq, Key: key, TS: ts, Rec: (Row{Seq: seq, Body: body}).Rec()})
	}
	return out, rs.Err()
}

func reverseMsgs(msgs []Msg) {
	for l, r := 0, len(msgs)-1; l < r; l, r = l+1, r-1 {
		msgs[l], msgs[r] = msgs[r], msgs[l]
	}
}

func (j *Journal) applyChanges(chat string, msgs []Msg) error {
	if len(msgs) == 0 {
		return nil
	}
	byKey := make(map[string]*Msg, len(msgs))
	keys := make([]string, 0, len(msgs))
	for i := range msgs {
		byKey[msgs[i].Key] = &msgs[i]
		keys = append(keys, msgs[i].Key)
	}
	const chunk = 500
	for start := 0; start < len(keys); start += chunk {
		end := start + chunk
		if end > len(keys) {
			end = len(keys)
		}
		part := keys[start:end]
		marks := strings.TrimSuffix(strings.Repeat("?,", len(part)), ",")
		args := make([]any, 0, len(part)+1)
		args = append(args, chat)
		for _, k := range part {
			args = append(args, k)
		}
		edits, err := j.rows(fmt.Sprintf(`SELECT seq, body FROM journal
			WHERE kind = 'edit' AND chat_key = ? AND message_key IN (%s)
			ORDER BY seq ASC`, marks), args...)
		if err != nil {
			return err
		}
		for _, c := range edits {
			rec := c.Rec()
			if m := byKey[str(rec, "message_key")]; m != nil {
				mm := obj(m.Rec, "message")
				mm["text"] = str(rec, "text")
				mm["edited"] = true
			}
		}
		dels, err := j.ro.Query(fmt.Sprintf(`SELECT message_key FROM chat_deletes
			WHERE chat_key = ? AND message_key IN (%s)`, marks), args...)
		if err != nil {
			return err
		}
		for dels.Next() {
			var mk string
			if err := dels.Scan(&mk); err != nil {
				dels.Close()
				return err
			}
			if m := byKey[mk]; m != nil {
				m.Deleted = true
			}
		}
		if err := dels.Err(); err != nil {
			dels.Close()
			return err
		}
		dels.Close()
	}
	return nil
}

// OldestMessage returns the oldest journaled message of a chat, or nil when none exists.
func (j *Journal) OldestMessage(chat string) (*Msg, error) {
	msgs, err := j.scanMsgs(`SELECT cm.seq, cm.message_key, cm.ts, j.body
		FROM chat_messages cm JOIN journal j ON j.seq = cm.seq
		WHERE cm.chat_key = ?
		ORDER BY cm.ts ASC, cm.seq ASC LIMIT 1`, chat)
	if err != nil || len(msgs) == 0 {
		return nil, err
	}
	if err := j.applyChanges(chat, msgs); err != nil {
		return nil, err
	}
	return &msgs[0], nil
}

// ReadMessages reads up to limit messages of chat (newest, before beforeKey, or after afterKey),
// oldest first, along with hasEarlier and hasLater flags. Before takes precedence over After.
func (j *Journal) ReadMessages(chat, beforeKey, afterKey string, limit int) ([]Msg, bool, bool, error) {
	var one int
	if err := j.ro.QueryRow("SELECT 1 FROM chat_messages WHERE chat_key = ? LIMIT 1", chat).Scan(&one); err != nil {
		if errors.Is(err, sql.ErrNoRows) {
			return nil, false, false, errChatEmpty
		}
		return nil, false, false, err
	}
	var (
		msgs                  []Msg
		hasEarlier, hasLater  bool
		err                   error
	)
	switch {
	case beforeKey != "":
		var ats, aseq int64
		if err := j.ro.QueryRow("SELECT ts, seq FROM chat_messages WHERE chat_key = ? AND message_key = ?",
			chat, beforeKey).Scan(&ats, &aseq); err != nil {
			if errors.Is(err, sql.ErrNoRows) {
				return nil, false, false, errMsgNotFound
			}
			return nil, false, false, err
		}
		msgs, err = j.scanMsgs(`SELECT cm.seq, cm.message_key, cm.ts, j.body
			FROM chat_messages cm JOIN journal j ON j.seq = cm.seq
			WHERE cm.chat_key = ? AND (cm.ts, cm.seq) < (?, ?)
			ORDER BY cm.ts DESC, cm.seq DESC LIMIT ?`, chat, ats, aseq, limit+1)
		if err != nil {
			return nil, false, false, err
		}
		if len(msgs) > limit {
			hasEarlier = true
			msgs = msgs[:limit]
		}
		reverseMsgs(msgs)
		hasLater = len(msgs) > 0
	case afterKey != "":
		var ats, aseq int64
		if err := j.ro.QueryRow("SELECT ts, seq FROM chat_messages WHERE chat_key = ? AND message_key = ?",
			chat, afterKey).Scan(&ats, &aseq); err != nil {
			if errors.Is(err, sql.ErrNoRows) {
				return nil, false, false, errMsgNotFound
			}
			return nil, false, false, err
		}
		msgs, err = j.scanMsgs(`SELECT cm.seq, cm.message_key, cm.ts, j.body
			FROM chat_messages cm JOIN journal j ON j.seq = cm.seq
			WHERE cm.chat_key = ? AND (cm.ts, cm.seq) > (?, ?)
			ORDER BY cm.ts ASC, cm.seq ASC LIMIT ?`, chat, ats, aseq, limit+1)
		if err != nil {
			return nil, false, false, err
		}
		if len(msgs) > limit {
			hasLater = true
			msgs = msgs[:limit]
		}
		hasEarlier = len(msgs) > 0
	default:
		msgs, err = j.scanMsgs(`SELECT cm.seq, cm.message_key, cm.ts, j.body
			FROM chat_messages cm JOIN journal j ON j.seq = cm.seq
			WHERE cm.chat_key = ?
			ORDER BY cm.ts DESC, cm.seq DESC LIMIT ?`, chat, limit+1)
		if err != nil {
			return nil, false, false, err
		}
		if len(msgs) > limit {
			hasEarlier = true
			msgs = msgs[:limit]
		}
		reverseMsgs(msgs)
	}
	if err := j.applyChanges(chat, msgs); err != nil {
		return nil, false, false, err
	}
	return msgs, hasEarlier, hasLater, nil
}

// ReadAround reads half := limit/2 older messages, the anchor message, and half newer messages
// (up to 2*half + 1 rows), oldest first.
func (j *Journal) ReadAround(chat, msgKey string, limit int) ([]Msg, bool, bool, error) {
	if chat == "" || msgKey == "" {
		return nil, false, false, errMsgNotFound
	}
	anchorSlice, err := j.scanMsgs(`SELECT cm.seq, cm.message_key, cm.ts, j.body
		FROM chat_messages cm JOIN journal j ON j.seq = cm.seq
		WHERE cm.chat_key = ? AND cm.message_key = ?`, chat, msgKey)
	if err != nil {
		return nil, false, false, err
	}
	if len(anchorSlice) == 0 {
		return nil, false, false, errMsgNotFound
	}
	anchor := anchorSlice[0]
	half := limit / 2
	older, err := j.scanMsgs(`SELECT cm.seq, cm.message_key, cm.ts, j.body
		FROM chat_messages cm JOIN journal j ON j.seq = cm.seq
		WHERE cm.chat_key = ? AND (cm.ts, cm.seq) < (?, ?)
		ORDER BY cm.ts DESC, cm.seq DESC LIMIT ?`, chat, anchor.TS, anchor.Seq, half+1)
	if err != nil {
		return nil, false, false, err
	}
	hasEarlier := false
	if len(older) > half {
		hasEarlier = true
		older = older[:half]
	}
	reverseMsgs(older)

	newer, err := j.scanMsgs(`SELECT cm.seq, cm.message_key, cm.ts, j.body
		FROM chat_messages cm JOIN journal j ON j.seq = cm.seq
		WHERE cm.chat_key = ? AND (cm.ts, cm.seq) > (?, ?)
		ORDER BY cm.ts ASC, cm.seq ASC LIMIT ?`, chat, anchor.TS, anchor.Seq, half+1)
	if err != nil {
		return nil, false, false, err
	}
	hasLater := false
	if len(newer) > half {
		hasLater = true
		newer = newer[:half]
	}

	msgs := make([]Msg, 0, len(older)+1+len(newer))
	msgs = append(msgs, older...)
	msgs = append(msgs, anchor)
	msgs = append(msgs, newer...)
	if err := j.applyChanges(chat, msgs); err != nil {
		return nil, false, false, err
	}
	return msgs, hasEarlier, hasLater, nil
}

// MessagesAfterSeq returns messages of chat whose journal seq is strictly above afterSeq,
// ordered oldest first by (ts, seq).
func (j *Journal) MessagesAfterSeq(chat string, afterSeq int64) ([]Msg, error) {
	msgs, err := j.scanMsgs(`SELECT cm.seq, cm.message_key, cm.ts, j.body
		FROM chat_messages cm JOIN journal j ON j.seq = cm.seq
		WHERE cm.chat_key = ? AND cm.seq > ?
		ORDER BY cm.ts ASC, cm.seq ASC`, chat, afterSeq)
	if err != nil {
		return nil, err
	}
	if err := j.applyChanges(chat, msgs); err != nil {
		return nil, err
	}
	return msgs, nil
}

type ChatSummary struct {
	Key      string
	Kind     string
	Name     string
	LastTS   int64
	Messages int
}

func (j *Journal) chatMeta(chat string, lastMsgSeq int64) (kind, name string) {
	if lastMsgSeq == 0 {
		_ = j.ro.QueryRow("SELECT COALESCE(MAX(seq), 0) FROM chat_messages WHERE chat_key = ?",
			chat).Scan(&lastMsgSeq)
	}
	var body string
	if lastMsgSeq > 0 && j.ro.QueryRow("SELECT body FROM journal WHERE seq = ?", lastMsgSeq).Scan(&body) == nil {
		var r Rec
		_ = json.Unmarshal([]byte(body), &r)
		kind, name = chatLabel(obj(r, "chat"))
	}
	if j.ro.QueryRow(`SELECT body FROM journal WHERE kind = 'chat' AND chat_key = ? AND message_key = ''
		ORDER BY seq DESC LIMIT 1`, chat).Scan(&body) == nil {
		var r Rec
		_ = json.Unmarshal([]byte(body), &r)
		if k, n := chatLabel(obj(r, "chat")); n != "" {
			kind, name = k, n
		}
	}
	if name == "" && kind == "dm" {
		if j.ro.QueryRow(`SELECT body FROM journal WHERE kind = 'person' AND chat_key = '' AND message_key = ?
			ORDER BY seq DESC LIMIT 1`, chat).Scan(&body) == nil {
			var r Rec
			_ = json.Unmarshal([]byte(body), &r)
			name = personName(obj(r, "person"))
		}
	}
	if name == "" {
		name = chat
	}
	return kind, name
}

// ChatName returns the display name of one chat without scanning every chat.
func (j *Journal) ChatName(chat string) string {
	_, name := j.chatMeta(chat, 0)
	return name
}

// Chats: every chat with messages, most recently active first.
func (j *Journal) Chats() ([]ChatSummary, error) {
	rs, err := j.ro.Query(`SELECT chat_key, MAX(ts), COUNT(*), MAX(seq)
		FROM chat_messages GROUP BY chat_key ORDER BY MAX(ts) DESC`)
	if err != nil {
		return nil, err
	}
	type agg struct {
		key     string
		ts, seq int64
		n       int
	}
	var all []agg
	for rs.Next() {
		var a agg
		if err := rs.Scan(&a.key, &a.ts, &a.n, &a.seq); err != nil {
			rs.Close()
			return nil, err
		}
		all = append(all, a)
	}
	if err := rs.Err(); err != nil {
		rs.Close()
		return nil, err
	}
	rs.Close()
	out := make([]ChatSummary, 0, len(all))
	for _, a := range all {
		kind, name := j.chatMeta(a.key, a.seq)
		out = append(out, ChatSummary{Key: a.key, Kind: kind, Name: name, LastTS: a.ts, Messages: a.n})
	}
	return out, nil
}

func chatLabel(c Rec) (kind, name string) {
	kind = str(c, "kind")
	name = str(c, "name")
	if name == "" {
		name = personName(obj(c, "peer"))
	}
	return
}

func personName(p Rec) string {
	return firstOf(str(p, "contact_name"), str(p, "push_name"), str(p, "display_name"),
		str(p, "phone"))
}

// ---- the feed door ------------------------------------------------------------------------

var heartbeat = 15 * time.Second

// handleFeed: GET /feed?after=N. NDJSON, every record after N in order, then new ones as
// they are journaled, an empty line every 15 s while idle. Stateless per client.
func (j *Journal) handleFeed(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		writeJSON(w, 405, map[string]string{"error": "GET only"})
		return
	}
	after, err := strconv.ParseInt(r.URL.Query().Get("after"), 10, 64)
	if err != nil && r.URL.Query().Get("after") != "" {
		writeJSON(w, 400, map[string]string{"error": "after is a number"})
		return
	}
	flusher, _ := w.(http.Flusher)
	w.Header().Set("Content-Type", "application/x-ndjson")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(200)
	if flusher != nil {
		flusher.Flush()
	}
	tick := time.NewTicker(heartbeat)
	defer tick.Stop()
	for {
		wake := j.Wait()
		for {
			rows, err := j.After(after, 500)
			if err != nil {
				return
			}
			for _, row := range rows {
				if _, err := fmt.Fprintln(w, row.Line()); err != nil {
					return
				}
				after = row.Seq
			}
			if flusher != nil {
				flusher.Flush()
			}
			if len(rows) < 500 {
				break
			}
		}
		select {
		case <-r.Context().Done():
			return
		case <-wake:
		case <-tick.C:
			if _, err := fmt.Fprintln(w); err != nil {
				return
			}
			if flusher != nil {
				flusher.Flush()
			}
		}
	}
}
