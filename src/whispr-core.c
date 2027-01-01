/*
 * whispr-core — native core daemon for Whispr, Surya's offline dictation app.
 *
 * Wraps TinyASR (static library, C API v10) + tinylid language detection.
 * Fully offline: no network code, audio is never written to disk.
 *
 * Usage: whispr-core --models DIR
 *   DIR contains: en-ru-uk.tzf, hi-mr-ur.tzf, ta-te-kn-ml.tzf,
 *                 silero_vad.onnx, tinylid.bin, tinypar.tpar (optional)
 *   Optional personal dictionary: $WHISPR_DICTIONARY, else DIR/../dictionary.txt
 *
 * stdin protocol — length-prefixed frames: [1 byte type][uint32 LE length][payload]
 *   'S' start : payload = language code ASCII "auto" | "te" | "hi" | "en"
 *   'A' audio : payload = raw s16le, 16 kHz, mono
 *   'E' end   : length 0 — finish utterance, emit final
 *   'Q' quit  : length 0 — exit cleanly
 *
 * stdout protocol — one JSON object per line, flushed after each:
 *   {"type":"ready"}
 *   {"type":"lang","lang":"te","p":0.93}      language chosen/detected
 *   {"type":"partial","text":"..."}           full current text (replace semantics:
 *                                             committed + open + tail)
 *   {"type":"final","text":"..."}             full final text, after 'E'
 *   {"type":"error","message":"..."}
 *
 * One ASR pack is cached in memory and swapped when the language changes.
 * Auto mode buffers audio and runs tinylid over "te,hi,en": at >= 2.5 s it
 * accepts a confident detection (p >= 0.75, per upstream guidance not to
 * trust the first seconds); otherwise it keeps buffering and re-checks at
 * >= 5 s, taking the best guess if p >= 0.4. On 'E' it decides on whatever
 * was buffered. No speech or p < 0.4 falls back to "en". The buffered audio
 * is then replayed into a fresh session and streaming continues live.
 */
#define _POSIX_C_SOURCE 200809L
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include "tinyasr.h"
#include "tinylid.h"

#define SAMPLE_RATE 16000
#define AUTO_DETECT_SAMPLES (SAMPLE_RATE * 5 / 2) /* first check at 2.5 s */
#define AUTO_RECHECK_SAMPLES (SAMPLE_RATE * 5)    /* unsure: re-check at 5 s */
#define PUSH_CHUNK 1600                           /* 100 ms per tinyasr push */
#define MAX_FRAME (64u * 1024u * 1024u)

static const char *g_models_dir = NULL;

/* ---------- small utilities ---------- */

static void *xmalloc(size_t n) {
    void *p = malloc(n ? n : 1);
    if (!p) { fprintf(stderr, "whispr-core: out of memory\n"); exit(1); }
    return p;
}
static void *xrealloc(void *p, size_t n) {
    void *q = realloc(p, n ? n : 1);
    if (!q) { fprintf(stderr, "whispr-core: out of memory\n"); exit(1); }
    return q;
}
static char *xstrdup(const char *s) {
    size_t n = strlen(s) + 1;
    char *p = xmalloc(n);
    memcpy(p, s, n);
    return p;
}
static char *path_join(const char *dir, const char *name) {
    size_t a = strlen(dir), b = strlen(name);
    int slash = (a > 0 && dir[a - 1] != '/') ? 1 : 0;
    char *p = xmalloc(a + slash + b + 1);
    memcpy(p, dir, a);
    if (slash) p[a++] = '/';
    memcpy(p + a, name, b + 1);
    return p;
}
static int file_exists(const char *path) { return access(path, R_OK) == 0; }

/* Read a whole file (models/dictionary only — never audio). NULL on failure. */
static uint8_t *read_file(const char *path, size_t *len_out, size_t cap) {
    FILE *f = fopen(path, "rb");
    if (!f) return NULL;
    size_t cap_buf = 1 << 16, len = 0;
    uint8_t *buf = xmalloc(cap_buf);
    for (;;) {
        if (len == cap_buf) { cap_buf *= 2; buf = xrealloc(buf, cap_buf); }
        size_t r = fread(buf + len, 1, cap_buf - len, f);
        len += r;
        if (r == 0) break;
        if (cap && len > cap) { len = cap; break; }
    }
    fclose(f);
    if (len_out) *len_out = len;
    return buf;
}

/* ---------- JSON output ---------- */

static void json_escape(FILE *out, const char *s) {
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        switch (*p) {
        case '"': fputs("\\\"", out); break;
        case '\\': fputs("\\\\", out); break;
        case '\n': fputs("\\n", out); break;
        case '\r': fputs("\\r", out); break;
        case '\t': fputs("\\t", out); break;
        default:
            if (*p < 0x20) fprintf(out, "\\u%04x", *p);
            else fputc(*p, out); /* UTF-8 bytes pass through */
        }
    }
}
static void emit_ready(void) { fputs("{\"type\":\"ready\"}\n", stdout); fflush(stdout); }
static void emit_lang(const char *lang, double p) {
    fputs("{\"type\":\"lang\",\"lang\":\"", stdout);
    json_escape(stdout, lang);
    fprintf(stdout, "\",\"p\":%.4f}\n", p);
    fflush(stdout);
}
static void emit_text(const char *type, const char *text) {
    fprintf(stdout, "{\"type\":\"%s\",\"text\":\"", type);
    json_escape(stdout, text);
    fputs("\"}\n", stdout);
    fflush(stdout);
}
static void emit_error(const char *msg) {
    fputs("{\"type\":\"error\",\"message\":\"", stdout);
    json_escape(stdout, msg && *msg ? msg : "unknown error");
    fputs("\"}\n", stdout);
    fflush(stdout);
}

/* ---------- word lists ---------- */

typedef struct { char *text; int join; } Word;
typedef struct { Word *v; size_t n, cap; } WordVec;

static void wv_push(WordVec *w, char *text /* takes ownership */, int join) {
    if (w->n == w->cap) { w->cap = w->cap ? w->cap * 2 : 16; w->v = xrealloc(w->v, w->cap * sizeof(Word)); }
    w->v[w->n].text = text;
    w->v[w->n].join = join;
    w->n++;
}
static void wv_clear(WordVec *w) {
    for (size_t i = 0; i < w->n; i++) free(w->v[i].text);
    w->n = 0;
}
static void wv_free(WordVec *w) { wv_clear(w); free(w->v); w->v = NULL; w->cap = 0; }
static void wv_move_append(WordVec *dst, WordVec *src) {
    for (size_t i = 0; i < src->n; i++) wv_push(dst, src->v[i].text, src->v[i].join);
    src->n = 0; /* texts now owned by dst */
}

/* Join words: a space between words unless the word has join=true. */
static char *join_words(const WordVec *a, const WordVec *b) {
    size_t cap = 256, len = 0;
    char *out = xmalloc(cap);
    out[0] = '\0';
    int first = 1;
    for (int part = 0; part < 2; part++) {
        const WordVec *w = part == 0 ? a : b;
        if (!w) continue;
        for (size_t i = 0; i < w->n; i++) {
            const char *t = w->v[i].text;
            size_t tl = strlen(t);
            size_t need = len + tl + 2;
            if (need > cap) { while (cap < need) cap *= 2; out = xrealloc(out, cap); }
            if (!first && !w->v[i].join) out[len++] = ' ';
            memcpy(out + len, t, tl);
            len += tl;
            out[len] = '\0';
            first = 0;
        }
    }
    return out;
}

/* ---------- minimal JSON parsing of tinyasr events ----------
 * Events: [{"type":"commit","words":[W...]},
 *          {"type":"partial","open":[W...],"tail":[W...]},
 *          {"type":"replace","words":[W...]},
 *          {"type":"eou","at":1.2,"p":0.9}]
 * Word:   {"text":"Hello,","start":0.52,"end":0.9[,"join":true]}
 */

typedef struct { const char *p; } Json;

static void js_ws(Json *j) { while (*j->p == ' ' || *j->p == '\t' || *j->p == '\n' || *j->p == '\r') j->p++; }
static int js_expect(Json *j, char c) {
    js_ws(j);
    if (*j->p == c) { j->p++; return 1; }
    return 0;
}
static void utf8_encode(char **out, unsigned cp) {
    char *o = *out;
    if (cp < 0x80) *o++ = (char)cp;
    else if (cp < 0x800) { *o++ = (char)(0xC0 | (cp >> 6)); *o++ = (char)(0x80 | (cp & 0x3F)); }
    else if (cp < 0x10000) { *o++ = (char)(0xE0 | (cp >> 12)); *o++ = (char)(0x80 | ((cp >> 6) & 0x3F)); *o++ = (char)(0x80 | (cp & 0x3F)); }
    else { *o++ = (char)(0xF0 | (cp >> 18)); *o++ = (char)(0x80 | ((cp >> 12) & 0x3F)); *o++ = (char)(0x80 | ((cp >> 6) & 0x3F)); *o++ = (char)(0x80 | (cp & 0x3F)); }
    *out = o;
}
static unsigned js_hex4(Json *j) {
    unsigned v = 0;
    for (int i = 0; i < 4; i++) {
        char c = *j->p;
        v <<= 4;
        if (c >= '0' && c <= '9') v |= (unsigned)(c - '0');
        else if (c >= 'a' && c <= 'f') v |= (unsigned)(c - 'a' + 10);
        else if (c >= 'A' && c <= 'F') v |= (unsigned)(c - 'A' + 10);
        else break;
        j->p++;
    }
    return v;
}
/* Parse a JSON string into a fresh UTF-8 buffer. NULL if not a string. */
static char *js_string(Json *j) {
    js_ws(j);
    if (*j->p != '"') return NULL;
    j->p++;
    size_t cap = 64, len = 0;
    char *out = xmalloc(cap);
    while (*j->p && *j->p != '"') {
        if (len + 8 > cap) { cap *= 2; out = xrealloc(out, cap); }
        char c = *j->p++;
        if (c == '\\') {
            char e = *j->p ? *j->p++ : '\0';
            switch (e) {
            case 'n': out[len++] = '\n'; break;
            case 't': out[len++] = '\t'; break;
            case 'r': out[len++] = '\r'; break;
            case 'b': out[len++] = '\b'; break;
            case 'f': out[len++] = '\f'; break;
            case 'u': {
                unsigned cp = js_hex4(j);
                if (cp >= 0xD800 && cp <= 0xDBFF && j->p[0] == '\\' && j->p[1] == 'u') {
                    j->p += 2;
                    unsigned lo = js_hex4(j);
                    if (lo >= 0xDC00 && lo <= 0xDFFF) cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
                }
                char *o = out + len;
                utf8_encode(&o, cp);
                len = (size_t)(o - out);
                break;
            }
            default: out[len++] = e; break; /* \" \\ \/ */
            }
        } else {
            out[len++] = c;
        }
    }
    if (*j->p == '"') j->p++;
    out[len] = '\0';
    return out;
}
static void js_skip_value(Json *j) {
    js_ws(j);
    char c = *j->p;
    if (c == '"') { char *s = js_string(j); free(s); }
    else if (c == '{' || c == '[') {
        char close = (c == '{') ? '}' : ']';
        j->p++;
        js_ws(j);
        if (*j->p == close) { j->p++; return; }
        for (;;) {
            if (c == '{') { char *k = js_string(j); free(k); js_expect(j, ':'); }
            js_skip_value(j);
            if (js_expect(j, ',')) continue;
            js_expect(j, close);
            return;
        }
    } else {
        while (*j->p && !strchr(",}] \t\n\r", *j->p)) j->p++; /* number/true/false/null */
    }
}
/* Parse an array of word objects into out (appended). */
static void js_words(Json *j, WordVec *out) {
    if (!js_expect(j, '[')) { js_skip_value(j); return; }
    js_ws(j);
    if (js_expect(j, ']')) return;
    for (;;) {
        char *text = NULL;
        int join = 0;
        if (js_expect(j, '{')) {
            js_ws(j);
            if (!js_expect(j, '}')) {
                for (;;) {
                    char *key = js_string(j);
                    js_expect(j, ':');
                    if (key && strcmp(key, "text") == 0) { free(text); text = js_string(j); }
                    else if (key && strcmp(key, "join") == 0) {
                        js_ws(j);
                        join = (strncmp(j->p, "true", 4) == 0);
                        js_skip_value(j);
                    } else js_skip_value(j);
                    free(key);
                    if (js_expect(j, ',')) continue;
                    js_expect(j, '}');
                    break;
                }
            }
        } else js_skip_value(j);
        if (text) wv_push(out, text, join);
        if (js_expect(j, ',')) continue;
        js_expect(j, ']');
        return;
    }
}

/* ---------- daemon state ---------- */

static tinyasr_models *g_model = NULL;
static char *g_model_pack = NULL; /* pack file name currently loaded */
static TinylidModel *g_lid = NULL;

static tinyasr_session *g_session = NULL;
static WordVec g_committed = {0};
static WordVec g_partial = {0};   /* open + tail, replaced by each partial */
static char *g_last_partial_text = NULL;

static int g_in_utterance = 0;
static int g_auto_pending = 0;    /* buffering audio for language detection */
static int g_auto_checked = 0;    /* 2.5 s check done, waiting for 5 s re-check */
static float *g_auto_buf = NULL;
static size_t g_auto_len = 0, g_auto_cap = 0;

static const char *pack_for_lang(const char *lang) {
    if (strcmp(lang, "en") == 0) return "en-ru-uk.tzf";
    if (strcmp(lang, "hi") == 0) return "hi-mr-ur.tzf";
    if (strcmp(lang, "te") == 0) return "ta-te-kn-ml.tzf";
    return NULL;
}

/* Load (or reuse) the one cached pack for lang. Frees the old pack on swap.
 * Caller must have freed any session first. Returns 1 on success. */
static int ensure_pack(const char *lang) {
    const char *pack = pack_for_lang(lang);
    if (!pack) { emit_error("unsupported language (want auto, te, hi or en)"); return 0; }
    if (g_model && g_model_pack && strcmp(g_model_pack, pack) == 0) return 1;
    if (g_model) { tinyasr_free(g_model); g_model = NULL; free(g_model_pack); g_model_pack = NULL; }
    char *pack_path = path_join(g_models_dir, pack);
    char *vad_path = path_join(g_models_dir, "silero_vad.onnx");
    char err[512] = {0};
    g_model = tinyasr_load_file(pack_path, vad_path, err, sizeof err);
    free(pack_path);
    free(vad_path);
    if (!g_model) {
        char msg[640];
        snprintf(msg, sizeof msg, "failed to load model pack %s: %s", pack, err[0] ? err : "unknown error");
        emit_error(msg);
        return 0;
    }
    g_model_pack = xstrdup(pack);
    tinyasr_set_threads(g_model, 2);
    char *par_path = path_join(g_models_dir, "tinypar.tpar");
    if (file_exists(par_path)) {
        char perr[512] = {0};
        if (!tinyasr_set_para_file(g_model, par_path, perr, sizeof perr))
            fprintf(stderr, "whispr-core: tinypar disabled: %s\n", perr);
    }
    free(par_path);
    return 1;
}

static int ensure_lid(void) {
    if (g_lid) return 1;
    char *lid_path = path_join(g_models_dir, "tinylid.bin");
    char *vad_path = path_join(g_models_dir, "silero_vad.onnx");
    size_t lid_len = 0, vad_len = 0;
    uint8_t *lid_bytes = read_file(lid_path, &lid_len, 0);
    uint8_t *vad_bytes = read_file(vad_path, &vad_len, 0);
    free(lid_path);
    free(vad_path);
    if (!lid_bytes) { emit_error("failed to read tinylid.bin"); free(vad_bytes); return 0; }
    g_lid = tinylid_load(lid_bytes, lid_len);
    free(lid_bytes);
    if (!g_lid) { emit_error("failed to load tinylid.bin"); free(vad_bytes); return 0; }
    tinylid_set_threads(g_lid, 2);
    if (vad_bytes) {
        if (tinylid_set_vad(g_lid, vad_bytes, vad_len) != 0)
            fprintf(stderr, "whispr-core: tinylid VAD rejected; detecting on raw audio\n");
        free(vad_bytes);
    }
    return 1;
}

static void apply_dictionary(tinyasr_session *s) {
    const char *env = getenv("WHISPR_DICTIONARY");
    char *path = NULL;
    if (env && *env) path = xstrdup(env);
    else {
        /* models/../dictionary.txt */
        size_t n = strlen(g_models_dir);
        path = xmalloc(n + strlen("/../dictionary.txt") + 1);
        sprintf(path, "%s/../dictionary.txt", g_models_dir);
    }
    if (file_exists(path)) {
        size_t len = 0;
        uint8_t *bytes = read_file(path, &len, 256 * 1024);
        if (bytes && len > 0) {
            char *text = xmalloc(len + 1);
            memcpy(text, bytes, len);
            text[len] = '\0';
            tinyasr_session_set_context(s, text, NULL, NULL, 0);
            free(text);
        }
        free(bytes);
    }
    free(path);
}

static void reset_text(void) {
    wv_clear(&g_committed);
    wv_clear(&g_partial);
    free(g_last_partial_text);
    g_last_partial_text = NULL;
}

static void maybe_emit_partial(void) {
    char *text = join_words(&g_committed, &g_partial);
    if (text[0] == '\0') { free(text); return; } /* never emit an empty partial */
    if (!g_last_partial_text || strcmp(text, g_last_partial_text) != 0) {
        emit_text("partial", text);
        free(g_last_partial_text);
        g_last_partial_text = text;
    } else free(text);
}

/* Apply one tinyasr events JSON array. When finishing, partial emission is
 * suppressed; the caller emits the final text instead. */
static void handle_events(const char *json, int finishing) {
    if (!json) return;
    Json j = { json };
    if (!js_expect(&j, '[')) return;
    js_ws(&j);
    if (js_expect(&j, ']')) return;
    int changed = 0;
    for (;;) {
        char *type = NULL;
        WordVec words = {0}, open = {0}, tail = {0};
        int have_partial = 0;
        if (js_expect(&j, '{')) {
            js_ws(&j);
            if (!js_expect(&j, '}')) {
                for (;;) {
                    char *key = js_string(&j);
                    js_expect(&j, ':');
                    if (key && strcmp(key, "type") == 0) { free(type); type = js_string(&j); }
                    else if (key && strcmp(key, "words") == 0) js_words(&j, &words);
                    else if (key && strcmp(key, "open") == 0) { js_words(&j, &open); have_partial = 1; }
                    else if (key && strcmp(key, "tail") == 0) { js_words(&j, &tail); have_partial = 1; }
                    else js_skip_value(&j);
                    free(key);
                    if (js_expect(&j, ',')) continue;
                    js_expect(&j, '}');
                    break;
                }
            }
        } else js_skip_value(&j);

        if (type && strcmp(type, "commit") == 0) {
            wv_move_append(&g_committed, &words);
            wv_clear(&g_partial); /* committed words leave the partial region */
            changed = 1;
        } else if (type && strcmp(type, "replace") == 0) {
            wv_clear(&g_committed);
            wv_move_append(&g_committed, &words);
            wv_clear(&g_partial);
            changed = 1;
        } else if (type && strcmp(type, "partial") == 0 && have_partial) {
            wv_clear(&g_partial);
            wv_move_append(&g_partial, &open);
            wv_move_append(&g_partial, &tail);
            changed = 1;
        }
        /* "eou" needs no action here */
        free(type);
        wv_free(&words);
        wv_free(&open);
        wv_free(&tail);
        if (js_expect(&j, ',')) continue;
        js_expect(&j, ']');
        break;
    }
    if (changed && !finishing) maybe_emit_partial();
}

static void push_audio(const float *pcm, size_t n) {
    size_t off = 0;
    while (off < n) {
        size_t chunk = n - off;
        if (chunk > PUSH_CHUNK) chunk = PUSH_CHUNK;
        handle_events(tinyasr_session_push(g_session, pcm + off, chunk), 0);
        off += chunk;
    }
}

/* Create a session for lang (pack swap if needed) and announce it. */
static int start_session(const char *lang, double p) {
    if (g_session) { tinyasr_session_free(g_session); g_session = NULL; }
    if (!ensure_pack(lang)) return 0;
    char err[512] = {0};
    g_session = tinyasr_session_new(g_model, lang, NULL, 0, 0, err, sizeof err);
    if (!g_session) {
        char msg[640];
        snprintf(msg, sizeof msg, "failed to start %s session: %s", lang, err[0] ? err : "unknown error");
        emit_error(msg);
        return 0;
    }
    apply_dictionary(g_session);
    reset_text();
    emit_lang(lang, p);
    return 1;
}

/* Run tinylid on the buffered audio. Returns 1 and fills lang/p on a
 * detection, 0 on no speech / no candidate known. */
static int auto_detect(char *lang, size_t lang_len, float *p) {
    *p = 0.0f;
    if (!ensure_lid() || g_auto_len == 0) return 0;
    char detected[32] = {0};
    float dp = 0.0f;
    int32_t r = tinylid_detect(g_lid, g_auto_buf, g_auto_len, "te,hi,en",
                               detected, sizeof detected, &dp);
    if (r != 1 || !pack_for_lang(detected)) return 0;
    snprintf(lang, lang_len, "%s", detected);
    *p = dp;
    return 1;
}

/* Auto mode: decide the language, start the session, replay buffered audio.
 * final_decision=0 is the 2.5 s check: only a confident detection (p >= 0.75)
 * starts streaming; anything else keeps buffering for the 5 s re-check.
 * final_decision=1 (5 s reached, or 'E'): best guess wins if p >= 0.4,
 * otherwise fall back to English. */
static void auto_decide(int final_decision) {
    char lang[32] = "en";
    float p = 0.0f;
    int detected = auto_detect(lang, sizeof lang, &p);
    if (!final_decision && !(detected && p >= 0.75f)) {
        g_auto_checked = 1; /* keep buffering */
        return;
    }
    if (!detected || p < 0.4f) snprintf(lang, sizeof lang, "en"); /* fallback */
    g_auto_pending = 0;
    g_auto_checked = 0;
    if (start_session(lang, p) && g_auto_len > 0)
        push_audio(g_auto_buf, g_auto_len);
    g_auto_len = 0; /* buffered audio dropped, never saved */
}

static void end_utterance(void) {
    if (!g_in_utterance) { emit_error("end without start"); return; }
    if (g_auto_pending) auto_decide(1); /* decide on whatever was buffered */
    if (g_session) {
        handle_events(tinyasr_session_finish(g_session), 1);
        tinyasr_session_free(g_session);
        g_session = NULL;
    }
    char *text = join_words(&g_committed, &g_partial);
    emit_text("final", text);
    free(text);
    reset_text();
    g_in_utterance = 0;
    g_auto_pending = 0;
    g_auto_checked = 0;
    g_auto_len = 0;
}

static void start_utterance(const char *lang) {
    if (g_in_utterance) { /* abandon previous utterance without a final */
        if (g_session) { tinyasr_session_free(g_session); g_session = NULL; }
        reset_text();
        g_auto_pending = 0;
        g_auto_checked = 0;
        g_auto_len = 0;
    }
    g_in_utterance = 1;
    if (strcmp(lang, "auto") == 0) {
        g_auto_pending = 1;
        g_auto_checked = 0;
        g_auto_len = 0;
    } else if (pack_for_lang(lang)) {
        if (!start_session(lang, 1.0)) g_in_utterance = 0;
    } else {
        emit_error("unsupported language (want auto, te, hi or en)");
        g_in_utterance = 0;
    }
}

static void feed_audio(const uint8_t *payload, uint32_t len) {
    if (!g_in_utterance) { emit_error("audio without start"); return; }
    size_t n = len / 2; /* s16le samples; a trailing odd byte is dropped */
    if (n == 0) return;
    float *pcm = xmalloc(n * sizeof(float));
    for (size_t i = 0; i < n; i++) {
        int16_t s = (int16_t)((uint16_t)payload[2 * i] | ((uint16_t)payload[2 * i + 1] << 8));
        pcm[i] = (float)s / 32768.0f;
    }
    if (g_auto_pending) {
        if (g_auto_len + n > g_auto_cap) {
            g_auto_cap = (g_auto_len + n) * 2;
            g_auto_buf = xrealloc(g_auto_buf, g_auto_cap * sizeof(float));
        }
        memcpy(g_auto_buf + g_auto_len, pcm, n * sizeof(float));
        g_auto_len += n;
        free(pcm);
        if (!g_auto_checked && g_auto_len >= AUTO_DETECT_SAMPLES) auto_decide(0);
        else if (g_auto_checked && g_auto_len >= AUTO_RECHECK_SAMPLES) auto_decide(1);
    } else if (g_session) {
        push_audio(pcm, n);
        free(pcm);
    } else {
        free(pcm); /* session failed to start; error already emitted */
    }
}

/* ---------- frame input ---------- */

static int read_exact(uint8_t *buf, size_t n) {
    size_t got = 0;
    while (got < n) {
        ssize_t r = read(STDIN_FILENO, buf + got, n - got);
        if (r == 0) return 0; /* EOF */
        if (r < 0) return 0;
        got += (size_t)r;
    }
    return 1;
}

int main(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--models") == 0 && i + 1 < argc) g_models_dir = argv[++i];
        else {
            fprintf(stderr, "usage: %s --models DIR\n", argv[0]);
            return 2;
        }
    }
    if (!g_models_dir) {
        fprintf(stderr, "usage: %s --models DIR\n", argv[0]);
        return 2;
    }
    setvbuf(stdout, NULL, _IOLBF, 0);
    emit_ready();

    for (;;) {
        uint8_t header[5];
        if (!read_exact(header, sizeof header)) break; /* EOF: clean exit */
        char type = (char)header[0];
        uint32_t len = (uint32_t)header[1] | ((uint32_t)header[2] << 8) |
                       ((uint32_t)header[3] << 16) | ((uint32_t)header[4] << 24);
        if (len > MAX_FRAME) { emit_error("frame too large"); return 1; }
        uint8_t *payload = xmalloc(len + 1);
        if (len && !read_exact(payload, len)) { free(payload); break; }
        payload[len] = '\0';
        int quit = 0;
        switch (type) {
        case 'S': start_utterance((const char *)payload); break;
        case 'A': feed_audio(payload, len); break;
        case 'E': end_utterance(); break;
        case 'Q': quit = 1; break;
        default: {
            char msg[64];
            snprintf(msg, sizeof msg, "unknown frame type '%c'", type >= 32 && type < 127 ? type : '?');
            emit_error(msg);
            break;
        }
        }
        free(payload);
        if (quit) break;
    }

    if (g_session) tinyasr_session_free(g_session);
    if (g_model) tinyasr_free(g_model);
    if (g_lid) tinylid_free(g_lid);
    free(g_model_pack);
    free(g_auto_buf);
    wv_free(&g_committed);
    wv_free(&g_partial);
    free(g_last_partial_text);
    return 0;
}
