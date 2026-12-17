// SPDX-License-Identifier: GPL-2.0-only
/*
 * sm-agent: the guest exec agent of the Firecracker same-moment backend.
 * As PID 1 it mounts the guest filesystems and listens on vsock port 5000;
 * with --vsock it listens on the given vsock port without mounting, for a guest
 * that has its own init; with --unix it serves the same protocol on a Unix
 * socket for host-local tests. With --relay or --relay-unix it instead copies
 * each connection byte for byte between its listen socket and a Unix socket.
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/vm_sockets.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define REQ_LIMIT 1048576U
#define OUT_LIMIT 4194304U
#define AGENT_PORT 5000

struct buf {
	char *p;
	size_t len;
	size_t cap;
};

static void oom(void)
{
	_exit(125);
}

static void buf_reserve(struct buf *b, size_t add)
{
	size_t need = b->len + add + 1;
	size_t cap = b->cap ? b->cap : 256;
	char *n;

	while (cap < need) {
		if (cap > SIZE_MAX / 2)
			oom();
		cap *= 2;
	}
	if (cap == b->cap)
		return;
	n = realloc(b->p, cap);
	if (!n)
		oom();
	b->p = n;
	b->cap = cap;
}

static void buf_addn(struct buf *b, const void *p, size_t n)
{
	buf_reserve(b, n);
	memcpy(b->p + b->len, p, n);
	b->len += n;
	b->p[b->len] = 0;
}

static void buf_add(struct buf *b, const char *s)
{
	buf_addn(b, s, strlen(s));
}

static void buf_addf(struct buf *b, const char *fmt, ...)
{
	va_list ap, ap2;
	int n;

	va_start(ap, fmt);
	va_copy(ap2, ap);
	n = vsnprintf(NULL, 0, fmt, ap);
	va_end(ap);
	if (n < 0)
		_exit(125);
	buf_reserve(b, (size_t)n);
	vsnprintf(b->p + b->len, b->cap - b->len, fmt, ap2);
	va_end(ap2);
	b->len += (size_t)n;
}

static void json_string(struct buf *b, const char *s)
{
	const unsigned char *p = (const unsigned char *)s;

	buf_addn(b, "\"", 1);
	for (; *p; p++) {
		switch (*p) {
		case '"': buf_add(b, "\\\""); break;
		case '\\': buf_add(b, "\\\\"); break;
		case '\b': buf_add(b, "\\b"); break;
		case '\f': buf_add(b, "\\f"); break;
		case '\n': buf_add(b, "\\n"); break;
		case '\r': buf_add(b, "\\r"); break;
		case '\t': buf_add(b, "\\t"); break;
		default:
			if (*p < 0x20)
				buf_addf(b, "\\u%04x", *p);
			else
				buf_addn(b, p, 1);
		}
	}
	buf_addn(b, "\"", 1);
}

struct strlist {
	char **v;
	size_t n;
	size_t cap;
};

static void sl_add(struct strlist *l, char *s)
{
	char **n;

	if (l->n == l->cap) {
		l->cap = l->cap ? l->cap * 2 : 8;
		n = realloc(l->v, l->cap * sizeof(*l->v));
		if (!n)
			oom();
		l->v = n;
	}
	l->v[l->n++] = s;
}

static bool sl_has(struct strlist *l, const char *s)
{
	for (size_t i = 0; i < l->n; i++)
		if (!strcmp(l->v[i], s))
			return true;
	return false;
}

struct request {
	bool ping;
	bool has_argv;
	struct strlist argv;
	bool has_stdin;
	uint8_t *stdin_data;
	size_t stdin_len;
	bool has_timeout;
	uint64_t timeout_ms;
	bool has_env;
	struct strlist env_key;
	struct strlist env_val;
};

struct parser {
	const unsigned char *s;
	size_t len;
	size_t pos;
	char err[192];
};

static void perr(struct parser *p, const char *fmt, ...)
{
	va_list ap;

	if (p->err[0])
		return;
	va_start(ap, fmt);
	vsnprintf(p->err, sizeof(p->err), fmt, ap);
	va_end(ap);
}

static void ws(struct parser *p)
{
	while (p->pos < p->len &&
	    (p->s[p->pos] == ' ' || p->s[p->pos] == '\t' || p->s[p->pos] == '\r' || p->s[p->pos] == '\n'))
		p->pos++;
}

static bool take(struct parser *p, unsigned char c)
{
	ws(p);
	if (p->pos < p->len && p->s[p->pos] == c) {
		p->pos++;
		return true;
	}
	return false;
}

static int hexval(unsigned char c)
{
	if (c >= '0' && c <= '9')
		return c - '0';
	if (c >= 'a' && c <= 'f')
		return c - 'a' + 10;
	if (c >= 'A' && c <= 'F')
		return c - 'A' + 10;
	return -1;
}

static bool hex4(struct parser *p, uint32_t *out)
{
	uint32_t v = 0;

	if (p->pos + 4 > p->len) {
		perr(p, "truncated unicode escape");
		return false;
	}
	for (int i = 0; i < 4; i++) {
		int x = hexval(p->s[p->pos++]);
		if (x < 0) {
			perr(p, "bad unicode escape");
			return false;
		}
		v = v * 16 + (uint32_t)x;
	}
	*out = v;
	return true;
}

static void utf8_add(struct buf *b, uint32_t cp)
{
	char out[4];
	size_t n;

	if (cp < 0x80) {
		out[0] = (char)cp;
		n = 1;
	} else if (cp < 0x800) {
		out[0] = (char)(0xc0 | (cp >> 6));
		out[1] = (char)(0x80 | (cp & 0x3f));
		n = 2;
	} else if (cp < 0x10000) {
		out[0] = (char)(0xe0 | (cp >> 12));
		out[1] = (char)(0x80 | ((cp >> 6) & 0x3f));
		out[2] = (char)(0x80 | (cp & 0x3f));
		n = 3;
	} else {
		out[0] = (char)(0xf0 | (cp >> 18));
		out[1] = (char)(0x80 | ((cp >> 12) & 0x3f));
		out[2] = (char)(0x80 | ((cp >> 6) & 0x3f));
		out[3] = (char)(0x80 | (cp & 0x3f));
		n = 4;
	}
	buf_addn(b, out, n);
}

static size_t utf8_seq_len(unsigned char c)
{
	if (c >= 0xc2 && c <= 0xdf)
		return 2;
	if (c >= 0xe0 && c <= 0xef)
		return 3;
	if (c >= 0xf0 && c <= 0xf4)
		return 4;
	return 0;
}

static bool raw_utf8(struct parser *p, unsigned char first, size_t *width)
{
	size_t n = utf8_seq_len(first);
	uint32_t cp, min;

	if (!n)
		return false;
	if (p->pos + n - 1 > p->len)
		return false;
	cp = first & (0x7f >> n);
	for (size_t i = 1; i < n; i++) {
		unsigned char c = p->s[p->pos + i - 1];
		if (c < 0x80 || c > 0xbf)
			return false;
		cp = (cp << 6) | (c & 0x3f);
	}
	min = n == 2 ? 0x80 : n == 3 ? 0x800 : 0x10000;
	if (cp < min || cp > 0x10ffff || (cp >= 0xd800 && cp <= 0xdfff))
		return false;
	*width = n;
	return true;
}

static char *parse_string(struct parser *p)
{
	struct buf out = {0};
	uint32_t cp;

	ws(p);
	if (p->pos >= p->len || p->s[p->pos] != '"') {
		perr(p, "expected string");
		return NULL;
	}
	p->pos++;
	while (p->pos < p->len) {
		unsigned char c = p->s[p->pos++];
		if (c == '"') {
			if (!out.p)
				buf_addn(&out, "", 0);
			return out.p;
		}
		if (c < 0x20) {
			perr(p, "raw control character in string");
			free(out.p);
			return NULL;
		}
		if (c != '\\') {
			if (c >= 0x80) {
				size_t width;
				if (!raw_utf8(p, c, &width)) {
					perr(p, "invalid UTF-8 in string");
					goto bad;
				}
				buf_addn(&out, p->s + p->pos - 1, width);
				p->pos += width - 1;
			} else {
				buf_addn(&out, &c, 1);
			}
			continue;
		}
		if (p->pos >= p->len) {
			perr(p, "truncated escape");
			free(out.p);
			return NULL;
		}
		c = p->s[p->pos++];
		switch (c) {
		case '"': buf_addn(&out, "\"", 1); break;
		case '\\': buf_addn(&out, "\\", 1); break;
		case '/': buf_addn(&out, "/", 1); break;
		case 'b': buf_addn(&out, "\b", 1); break;
		case 'f': buf_addn(&out, "\f", 1); break;
		case 'n': buf_addn(&out, "\n", 1); break;
		case 'r': buf_addn(&out, "\r", 1); break;
		case 't': buf_addn(&out, "\t", 1); break;
		case 'u':
			if (!hex4(p, &cp))
				goto bad;
			if (cp >= 0xd800 && cp <= 0xdbff) {
				uint32_t lo;
				if (p->pos + 6 > p->len || p->s[p->pos] != '\\' || p->s[p->pos + 1] != 'u') {
					perr(p, "lone high surrogate");
					goto bad;
				}
				p->pos += 2;
				if (!hex4(p, &lo))
					goto bad;
				if (lo < 0xdc00 || lo > 0xdfff) {
					perr(p, "lone high surrogate");
					goto bad;
				}
				cp = 0x10000 + ((cp - 0xd800) << 10) + (lo - 0xdc00);
			} else if (cp >= 0xdc00 && cp <= 0xdfff) {
				perr(p, "lone low surrogate");
				goto bad;
			}
			if (cp == 0) {
				perr(p, "NUL is not allowed in a string");
				goto bad;
			}
			utf8_add(&out, cp);
			break;
		default:
			perr(p, "bad escape");
			goto bad;
		}
	}
	perr(p, "unterminated string");
bad:
	free(out.p);
	return NULL;
}

static bool parse_true(struct parser *p)
{
	ws(p);
	if (p->len - p->pos >= 4 && !memcmp(p->s + p->pos, "true", 4)) {
		p->pos += 4;
		return true;
	}
	perr(p, "ping must be true");
	return false;
}

static bool parse_uint(struct parser *p, uint64_t *out)
{
	uint64_t v = 0;
	size_t start;

	ws(p);
	start = p->pos;
	if (p->pos >= p->len || p->s[p->pos] < '0' || p->s[p->pos] > '9') {
		perr(p, "timeout_ms must be an integer");
		return false;
	}
	if (p->s[p->pos] == '0') {
		p->pos++;
		if (p->pos < p->len && p->s[p->pos] >= '0' && p->s[p->pos] <= '9') {
			perr(p, "timeout_ms has a leading zero");
			return false;
		}
	} else {
		while (p->pos < p->len && p->s[p->pos] >= '0' && p->s[p->pos] <= '9') {
			unsigned digit = p->s[p->pos++] - '0';
			if (v > (UINT64_MAX - digit) / 10) {
				perr(p, "timeout_ms is too large");
				return false;
			}
			v = v * 10 + digit;
		}
	}
	if (p->pos < p->len && (p->s[p->pos] == '.' || p->s[p->pos] == 'e' || p->s[p->pos] == 'E' || p->s[p->pos] == '-')) {
		perr(p, "timeout_ms must be an integer");
		return false;
	}
	if (p->pos == start) {
		perr(p, "timeout_ms must be an integer");
		return false;
	}
	*out = v;
	return true;
}

static int b64val(unsigned char c)
{
	if (c >= 'A' && c <= 'Z')
		return c - 'A';
	if (c >= 'a' && c <= 'z')
		return c - 'a' + 26;
	if (c >= '0' && c <= '9')
		return c - '0' + 52;
	if (c == '+')
		return 62;
	if (c == '/')
		return 63;
	return -1;
}

static bool decode_b64(const char *s, uint8_t **outp, size_t *outlen, char *err, size_t errn)
{
	size_t n = strlen(s), outn, pos = 0;
	uint8_t *out;

	if (n % 4) {
		snprintf(err, errn, "stdin_b64 is not valid base64");
		return false;
	}
	for (size_t i = 0; i < n; i++) {
		if (s[i] == '=') {
			if (i < n - 2 || (i == n - 2 && s[n - 1] != '=')) {
				snprintf(err, errn, "stdin_b64 is not valid base64");
				return false;
			}
		} else if (b64val((unsigned char)s[i]) < 0) {
			snprintf(err, errn, "stdin_b64 is not valid base64");
			return false;
		}
	}
	if (n && s[n - 1] == '=' && s[n - 2] == '=' && (b64val((unsigned char)s[n - 3]) & 0xf)) {
		snprintf(err, errn, "stdin_b64 is not valid base64");
		return false;
	}
	if (n && s[n - 1] == '=' && s[n - 2] != '=' && (b64val((unsigned char)s[n - 2]) & 3)) {
		snprintf(err, errn, "stdin_b64 is not valid base64");
		return false;
	}
	outn = n / 4 * 3;
	if (n && s[n - 1] == '=')
		outn--;
	if (n && s[n - 2] == '=')
		outn--;
	out = malloc(outn ? outn : 1);
	if (!out)
		oom();
	for (size_t i = 0; i < n; i += 4) {
		uint32_t v = 0;
		int pad = 0;
		for (int j = 0; j < 4; j++) {
			v <<= 6;
			if (s[i + j] == '=')
				pad++;
			else
				v |= (uint32_t)b64val((unsigned char)s[i + j]);
		}
		if (pos < outn)
			out[pos++] = (uint8_t)(v >> 16);
		if (pad < 2 && pos < outn)
			out[pos++] = (uint8_t)(v >> 8);
		if (pad < 1 && pos < outn)
			out[pos++] = (uint8_t)v;
	}
	*outp = out;
	*outlen = outn;
	return true;
}

static const char b64tab[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static char *encode_b64(const uint8_t *in, size_t n)
{
	size_t outn = (n + 2) / 3 * 4;
	char *out = malloc(outn + 1);
	size_t o = 0;

	if (!out)
		oom();
	for (size_t i = 0; i < n; i += 3) {
		uint32_t v = (uint32_t)in[i] << 16;
		int rem = (int)(n - i);
		if (rem > 1)
			v |= (uint32_t)in[i + 1] << 8;
		if (rem > 2)
			v |= in[i + 2];
		out[o++] = b64tab[v >> 18];
		out[o++] = b64tab[(v >> 12) & 63];
		out[o++] = rem > 1 ? b64tab[(v >> 6) & 63] : '=';
		out[o++] = rem > 2 ? b64tab[v & 63] : '=';
	}
	out[o] = 0;
	return out;
}

static bool parse_argv(struct parser *p, struct request *r)
{
	if (!take(p, '[')) {
		perr(p, "argv must be an array");
		return false;
	}
	ws(p);
	if (take(p, ']')) {
		perr(p, "argv must not be empty");
		return false;
	}
	for (;;) {
		char *s = parse_string(p);
		if (!s)
			return false;
		sl_add(&r->argv, s);
		ws(p);
		if (take(p, ']'))
			break;
		if (!take(p, ',')) {
			perr(p, "expected ',' or ']' in argv");
			return false;
		}
	}
	return true;
}

static bool valid_env_key(const char *s)
{
	return s[0] && !strchr(s, '=');
}

static bool parse_env(struct parser *p, struct request *r)
{
	if (!take(p, '{')) {
		perr(p, "env must be an object");
		return false;
	}
	ws(p);
	if (take(p, '}'))
		return true;
	for (;;) {
		char *k = parse_string(p);
		char *v;
		if (!k)
			return false;
		if (!valid_env_key(k)) {
			perr(p, "env keys must be non-empty and must not contain '='");
			free(k);
			return false;
		}
		if (sl_has(&r->env_key, k)) {
			perr(p, "duplicate env key");
			free(k);
			return false;
		}
		if (!take(p, ':')) {
			perr(p, "expected ':' in env");
			free(k);
			return false;
		}
		v = parse_string(p);
		if (!v) {
			free(k);
			return false;
		}
		sl_add(&r->env_key, k);
		sl_add(&r->env_val, v);
		ws(p);
		if (take(p, '}'))
			break;
		if (!take(p, ',')) {
			perr(p, "expected ',' or '}' in env");
			return false;
		}
	}
	return true;
}

static void sanitize_key(const char *key, char out[68])
{
	size_t in = 0, len = 0;
	bool cut = false;

	while (key[in]) {
		unsigned char c = (unsigned char)key[in];
		size_t width = 1;
		bool copy = true;

		if (c >= 0x80)
			width = utf8_seq_len(c);
		else if (c < 0x20 || c == 0x7f)
			copy = false;
		if (!width || len + width > 64) {
			cut = true;
			break;
		}
		if (copy) {
			memcpy(out + len, key + in, width);
			len += width;
		} else {
			out[len++] = '?';
		}
		in += width;
	}
	if (cut || key[in]) {
		out[len++] = '.';
		out[len++] = '.';
		out[len++] = '.';
	}
	out[len] = 0;
}

static bool parse_request(char *line, size_t len, struct request *r, char *err, size_t errn)
{
	struct parser p = { (unsigned char *)line, len, 0, {0} };
	bool seen_ping = false, seen_argv = false, seen_stdin = false, seen_timeout = false, seen_env = false;

	memset(r, 0, sizeof(*r));
	r->timeout_ms = 60000;
	ws(&p);
	if (!take(&p, '{')) {
		snprintf(err, errn, "request must be one JSON object");
		return false;
	}
	ws(&p);
	if (take(&p, '}')) {
		snprintf(err, errn, "request has neither ping nor argv");
		return false;
	}
	for (;;) {
		char *key = parse_string(&p);
		if (!key)
			goto bad;
		if (!take(&p, ':')) {
			perr(&p, "expected ':' after object key");
			free(key);
			goto bad;
		}
		if (!strcmp(key, "ping")) {
			if (seen_ping) {
				perr(&p, "duplicate key ping");
				free(key);
				goto bad;
			}
			seen_ping = true;
			if (!parse_true(&p)) {
				free(key);
				goto bad;
			}
			r->ping = true;
		} else if (!strcmp(key, "argv")) {
			if (seen_argv) {
				perr(&p, "duplicate key argv");
				free(key);
				goto bad;
			}
			seen_argv = true;
			r->has_argv = true;
			if (!parse_argv(&p, r)) {
				free(key);
				goto bad;
			}
		} else if (!strcmp(key, "stdin_b64")) {
			char *s;
			if (seen_stdin) {
				perr(&p, "duplicate key stdin_b64");
				free(key);
				goto bad;
			}
			seen_stdin = true;
			r->has_stdin = true;
			s = parse_string(&p);
			if (!s) {
				free(key);
				goto bad;
			}
			if (!decode_b64(s, &r->stdin_data, &r->stdin_len, p.err, sizeof(p.err))) {
				free(s);
				free(key);
				goto bad;
			}
			free(s);
		} else if (!strcmp(key, "timeout_ms")) {
			if (seen_timeout) {
				perr(&p, "duplicate key timeout_ms");
				free(key);
				goto bad;
			}
			seen_timeout = true;
			r->has_timeout = true;
			if (!parse_uint(&p, &r->timeout_ms)) {
				free(key);
				goto bad;
			}
		} else if (!strcmp(key, "env")) {
			if (seen_env) {
				perr(&p, "duplicate key env");
				free(key);
				goto bad;
			}
			seen_env = true;
			r->has_env = true;
			if (!parse_env(&p, r)) {
				free(key);
				goto bad;
			}
		} else {
			char clean[68];
			sanitize_key(key, clean);
			perr(&p, "unknown key %s", clean);
			free(key);
			goto bad;
		}
		free(key);
		ws(&p);
		if (take(&p, '}'))
			break;
		if (!take(&p, ',')) {
			perr(&p, "expected ',' or '}' in request object");
			goto bad;
		}
	}
	ws(&p);
	if (p.pos != p.len) {
		snprintf(err, errn, "trailing non-whitespace after the object");
		return false;
	}
	if (r->ping) {
		if (r->has_argv || r->has_stdin || r->has_timeout || r->has_env) {
			snprintf(err, errn, "ping must be the only key");
			return false;
		}
		return true;
	}
	if (!r->has_argv) {
		snprintf(err, errn, "request has neither ping nor argv");
		return false;
	}
	if (!r->argv.n || !r->argv.v[0][0] || r->argv.v[0][0] != '/') {
		snprintf(err, errn, "argv[0] must be an absolute path");
		return false;
	}
	if (r->has_timeout && (r->timeout_ms < 1 || r->timeout_ms > 86400000)) {
		snprintf(err, errn, "timeout_ms must be in 1..86400000");
		return false;
	}
	return true;
bad:
	snprintf(err, errn, "%s", p.err[0] ? p.err : "bad request");
	return false;
}

static uint64_t mono_ns(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static uint64_t mono_ms(void)
{
	return mono_ns() / 1000000ULL;
}

static bool write_all(int fd, const void *data, size_t n)
{
	const char *p = data;

	while (n) {
		ssize_t w = write(fd, p, n);
		if (w < 0) {
			if (errno == EINTR)
				continue;
			return false;
		}
		p += w;
		n -= (size_t)w;
	}
	return true;
}

static void send_error(int fd, const char *msg)
{
	struct buf out = {0};

	buf_add(&out, "{\"error\": ");
	json_string(&out, msg);
	buf_add(&out, "}\n");
	write_all(fd, out.p, out.len);
	free(out.p);
}

static void send_ping(int fd, pid_t agent_pid)
{
	struct buf out = {0};
	char boot[256];
	ssize_t n;
	int f = open("/proc/sys/kernel/random/boot_id", O_RDONLY);

	if (f < 0) {
		send_error(fd, "open boot_id failed");
		return;
	}
	n = read(f, boot, sizeof(boot) - 1);
	close(f);
	if (n <= 0) {
		send_error(fd, "read boot_id failed");
		return;
	}
	boot[n] = 0;
	while (n > 0 && (boot[n - 1] == '\n' || boot[n - 1] == '\r' || boot[n - 1] == ' ' || boot[n - 1] == '\t'))
		boot[--n] = 0;
	buf_add(&out, "{\"ok\": true, \"pid\": ");
	buf_addf(&out, "%d", agent_pid);
	buf_add(&out, ", \"boot_id\": ");
	json_string(&out, boot);
	buf_addf(&out, ", \"mono_ns\": %" PRIu64 "}\n", mono_ns());
	write_all(fd, out.p, out.len);
	free(out.p);
}

static void child_write_err(const char *path)
{
	char msg[1024];
	int e = errno;
	int n = snprintf(msg, sizeof(msg), "sm-agent: exec %s: %s\n", path, strerror(e));
	if (n > 0)
		write_all(STDERR_FILENO, msg, (size_t)n < sizeof(msg) ? (size_t)n : sizeof(msg) - 1);
}

static char **make_envp(struct request *r)
{
	size_t extra = r->has_env ? r->env_key.n : 0;
	char **envp = calloc(extra + 3, sizeof(char *));
	bool home = false, path = false;
	size_t at = 0;

	if (!envp)
		oom();
	for (size_t i = 0; i < extra; i++) {
		size_t nk = strlen(r->env_key.v[i]), nv = strlen(r->env_val.v[i]);
		char *e = malloc(nk + nv + 2);
		if (!e)
			oom();
		memcpy(e, r->env_key.v[i], nk);
		e[nk] = '=';
		memcpy(e + nk + 1, r->env_val.v[i], nv + 1);
		if (!strcmp(r->env_key.v[i], "PATH"))
			path = true;
		if (!strcmp(r->env_key.v[i], "HOME"))
			home = true;
		envp[at++] = e;
	}
	if (!path)
		envp[at++] = (char *)"PATH=/sbin:/bin:/usr/sbin:/usr/bin";
	if (!home)
		envp[at++] = (char *)"HOME=/";
	envp[at] = NULL;
	return envp;
}

struct capture {
	int fd;
	struct buf data;
	bool truncated;
	bool open;
};

static void cap_close(struct capture *c)
{
	if (c->open) {
		close(c->fd);
		c->open = false;
		c->fd = -1;
	}
}

static void cap_read(struct capture *c)
{
	char tmp[65536];

	if (!c->open)
		return;
	for (;;) {
		ssize_t n = read(c->fd, tmp, sizeof(tmp));
		if (n > 0) {
			size_t room = c->data.len < OUT_LIMIT ? OUT_LIMIT - c->data.len : 0;
			size_t keep = (size_t)n < room ? (size_t)n : room;
			if (keep)
				buf_addn(&c->data, tmp, keep);
			if ((size_t)n > keep)
				c->truncated = true;
			continue;
		}
		if (n == 0) {
			cap_close(c);
			return;
		}
		if (errno == EINTR)
			continue;
		if (errno == EAGAIN || errno == EWOULDBLOCK)
			return;
		cap_close(c);
		return;
	}
}

static void set_nonblock(int fd)
{
	int fl = fcntl(fd, F_GETFL);
	if (fl >= 0)
		fcntl(fd, F_SETFL, fl | O_NONBLOCK);
}

static void run_exec(int fd, struct request *r)
{
	int inpipe[2] = {-1, -1}, outpipe[2] = {-1, -1}, errpipe[2] = {-1, -1};
	pid_t pid;
	int pidfd, status = 0, rc = 125;
	bool timed_out = false, reaped = false;
	struct capture out = {.fd = -1}, errcap = {.fd = -1};
	size_t stdin_off = 0;
	bool stdin_open = true;
	uint64_t deadline;

	if (pipe(inpipe) || pipe(outpipe) || pipe(errpipe)) {
		char msg[160];
		snprintf(msg, sizeof(msg), "pipe failed: %s", strerror(errno));
		send_error(fd, msg);
		return;
	}
	pid = fork();
	if (pid < 0) {
		char msg[160];
		snprintf(msg, sizeof(msg), "fork failed: %s", strerror(errno));
		send_error(fd, msg);
		return;
	}
	if (pid == 0) {
		char **argv, **envp;
		int e;

		setsid();
		if (dup2(inpipe[0], STDIN_FILENO) < 0 || dup2(outpipe[1], STDOUT_FILENO) < 0 ||
		    dup2(errpipe[1], STDERR_FILENO) < 0) {
			e = errno;
			errno = e;
			child_write_err(r->argv.v[0]);
			_exit(126);
		}
		if (syscall(SYS_close_range, 3, ~0U, 0)) {
			const char msg[] = "sm-agent: close_range failed\n";
			write_all(STDERR_FILENO, msg, sizeof(msg) - 1);
			_exit(126);
		}
		for (int sig = 1; sig < 65; sig++)
			signal(sig, SIG_DFL);
		{
			sigset_t empty;
			sigemptyset(&empty);
			sigprocmask(SIG_SETMASK, &empty, NULL);
		}
		argv = calloc(r->argv.n + 1, sizeof(char *));
		if (!argv)
			_exit(126);
		for (size_t i = 0; i < r->argv.n; i++)
			argv[i] = r->argv.v[i];
		envp = make_envp(r);
		execve(argv[0], argv, envp);
		child_write_err(argv[0]);
		_exit(127);
	}

	close(inpipe[0]);
	close(outpipe[1]);
	close(errpipe[1]);
	out.fd = outpipe[0];
	out.open = true;
	errcap.fd = errpipe[0];
	errcap.open = true;
	set_nonblock(inpipe[1]);
	set_nonblock(out.fd);
	set_nonblock(errcap.fd);
	deadline = mono_ms() + r->timeout_ms;
	pidfd = (int)syscall(SYS_pidfd_open, pid, 0);
	if (pidfd < 0) {
		kill(-pid, SIGKILL);
		while (waitpid(pid, &status, 0) < 0 && errno == EINTR)
			;
		send_error(fd, "pidfd_open failed");
		return;
	}
	if (!r->stdin_len) {
		close(inpipe[1]);
		stdin_open = false;
	}

	while (!reaped && !timed_out) {
		struct pollfd pf[4];
		int np = 0, pin = -1, pout = -1, perrfd = -1, ppid;
		uint64_t now = mono_ms();
		int timeout;
		int pr;

		if (now >= deadline) {
			timed_out = true;
			break;
		}
		if ((uint64_t)(deadline - now) > INT32_MAX)
			timeout = INT32_MAX;
		else
			timeout = (int)(deadline - now);
		pf[np].fd = pidfd;
		pf[np].events = POLLIN;
		pf[np].revents = 0;
		ppid = np++;
		if (stdin_open) {
			pf[np].fd = inpipe[1];
			pf[np].events = POLLOUT;
			pf[np].revents = 0;
			pin = np++;
		}
		if (out.open) {
			pf[np].fd = out.fd;
			pf[np].events = POLLIN;
			pf[np].revents = 0;
			pout = np++;
		}
		if (errcap.open) {
			pf[np].fd = errcap.fd;
			pf[np].events = POLLIN;
			pf[np].revents = 0;
			perrfd = np++;
		}
		pr = poll(pf, (nfds_t)np, timeout);
		if (pr < 0) {
			int e;

			if (errno == EINTR)
				continue;
			e = errno;
			kill(-pid, SIGKILL);
			while (waitpid(pid, &status, 0) < 0 && errno == EINTR)
				;
			if (stdin_open)
				close(inpipe[1]);
			cap_close(&out);
			cap_close(&errcap);
			close(pidfd);
			{
				char msg[192];
				snprintf(msg, sizeof(msg), "poll failed: %s", strerror(e));
				send_error(fd, msg);
			}
			free(out.data.p);
			free(errcap.data.p);
			return;
		}
		if (pin >= 0 && pf[pin].revents) {
			if (pf[pin].revents & (POLLERR | POLLHUP | POLLNVAL)) {
				close(inpipe[1]);
				stdin_open = false;
			} else if (pf[pin].revents & POLLOUT) {
				while (stdin_off < r->stdin_len) {
					ssize_t w = write(inpipe[1], r->stdin_data + stdin_off, r->stdin_len - stdin_off);
					if (w > 0) {
						stdin_off += (size_t)w;
						continue;
					}
					if (w < 0 && errno == EINTR)
						continue;
					if (w < 0 && (errno == EAGAIN || errno == EWOULDBLOCK))
						break;
					close(inpipe[1]);
					stdin_open = false;
					break;
				}
				if (stdin_off == r->stdin_len && stdin_open) {
					close(inpipe[1]);
					stdin_open = false;
				}
			}
		}
		if (pout >= 0 && pf[pout].revents)
			cap_read(&out);
		if (perrfd >= 0 && pf[perrfd].revents)
			cap_read(&errcap);
		if (pf[ppid].revents) {
			pid_t w;
			do {
				w = waitpid(pid, &status, WNOHANG);
			} while (w < 0 && errno == EINTR);
			if (w == pid)
				reaped = true;
		}
	}
	if (timed_out) {
		kill(-pid, SIGKILL);
		while (waitpid(pid, &status, 0) < 0 && errno == EINTR)
			;
	} else if (!reaped) {
		while (waitpid(pid, &status, 0) < 0 && errno == EINTR)
			;
	}
	cap_read(&out);
	cap_read(&errcap);
	if (stdin_open)
		close(inpipe[1]);
	cap_close(&out);
	cap_close(&errcap);
	close(pidfd);
	if (timed_out)
		rc = 124;
	else if (WIFEXITED(status))
		rc = WEXITSTATUS(status);
	else if (WIFSIGNALED(status))
		rc = 128 + WTERMSIG(status);

	{
		char *out64 = encode_b64((const uint8_t *)(out.data.p ? out.data.p : ""), out.data.len);
		char *err64 = encode_b64((const uint8_t *)(errcap.data.p ? errcap.data.p : ""), errcap.data.len);
		struct buf answer = {0};
		buf_addf(&answer, "{\"rc\": %d, \"stdout_b64\": ", rc);
		json_string(&answer, out64);
		buf_add(&answer, ", \"stderr_b64\": ");
		json_string(&answer, err64);
		buf_addf(&answer, ", \"timed_out\": %s", timed_out ? "true" : "false");
		if (out.truncated || errcap.truncated)
			buf_add(&answer, ", \"truncated\": true");
		buf_add(&answer, "}\n");
		write_all(fd, answer.p, answer.len);
		free(answer.p);
		free(out64);
		free(err64);
	}
	free(out.data.p);
	free(errcap.data.p);
}

static void free_request(struct request *r)
{
	for (size_t i = 0; i < r->argv.n; i++)
		free(r->argv.v[i]);
	free(r->argv.v);
	for (size_t i = 0; i < r->env_key.n; i++) {
		free(r->env_key.v[i]);
		free(r->env_val.v[i]);
	}
	free(r->env_key.v);
	free(r->env_val.v);
	free(r->stdin_data);
}

static void drain_conn(int fd)
{
	char tmp[8192];

	for (;;) {
		ssize_t n = read(fd, tmp, sizeof(tmp));
		if (n > 0)
			continue;
		if (n < 0 && errno == EINTR)
			continue;
		return;
	}
}

struct relay_dir {
	int src;
	int dst;
	unsigned char data[65536];
	size_t len;
	size_t off;
	bool eof;
	bool shut;
};

static bool relay_done(struct relay_dir *ab, struct relay_dir *ba)
{
	return ab->eof && ab->len == ab->off && ab->shut &&
	    ba->eof && ba->len == ba->off && ba->shut;
}

static bool relay_read(struct relay_dir *d)
{
	ssize_t n;

	if (d->eof || d->len != d->off)
		return true;
	d->len = 0;
	d->off = 0;
	n = read(d->src, d->data, sizeof(d->data));
	if (n > 0) {
		d->len = (size_t)n;
		return true;
	}
	if (n == 0) {
		d->eof = true;
		return true;
	}
	return errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK;
}

static bool relay_write(struct relay_dir *d)
{
	ssize_t n;

	if (d->len == d->off)
		return true;
	n = write(d->dst, d->data + d->off, d->len - d->off);
	if (n > 0) {
		d->off += (size_t)n;
		if (d->off == d->len) {
			d->off = 0;
			d->len = 0;
		}
		return true;
	}
	if (n < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK))
		return true;
	return false;
}

static bool relay_shutdown(struct relay_dir *d)
{
	if (!d->eof || d->len != d->off || d->shut)
		return true;
	if (shutdown(d->dst, SHUT_WR) && errno != ENOTCONN)
		return false;
	d->shut = true;
	return true;
}

static void relay_conn(int a, const char *path)
{
	struct sockaddr_un un;
	struct relay_dir ab = {.src = a}, ba = {.src = -1};
	int b;

	b = socket(AF_UNIX, SOCK_STREAM, 0);
	if (b < 0) {
		fprintf(stderr, "sm-agent: relay connect %s: %s\n", path, strerror(errno));
		close(a);
		return;
	}
	memset(&un, 0, sizeof(un));
	un.sun_family = AF_UNIX;
	strcpy(un.sun_path, path);
	if (connect(b, (struct sockaddr *)&un, sizeof(un))) {
		fprintf(stderr, "sm-agent: relay connect %s: %s\n", path, strerror(errno));
		close(b);
		close(a);
		return;
	}
	ab.dst = b;
	ba.dst = a;
	ba.src = b;
	set_nonblock(a);
	set_nonblock(b);
	while (!relay_done(&ab, &ba)) {
		struct pollfd pfd[4] = {
			{.fd = ab.len == ab.off && !ab.eof ? a : -1, .events = POLLIN},
			{.fd = ab.len != ab.off ? b : -1, .events = POLLOUT},
			{.fd = ba.len == ba.off && !ba.eof ? b : -1, .events = POLLIN},
			{.fd = ba.len != ba.off ? a : -1, .events = POLLOUT},
		};
		int n;

		do {
			n = poll(pfd, 4, -1);
		} while (n < 0 && errno == EINTR);
		if (n < 0)
			break;
		if ((pfd[0].revents | pfd[1].revents | pfd[2].revents | pfd[3].revents) & POLLNVAL)
			break;
		if ((pfd[1].revents | pfd[3].revents) & POLLERR)
			break;
		if (pfd[0].revents & (POLLIN | POLLERR | POLLHUP)) {
			if (!relay_read(&ab))
				break;
		}
		if (pfd[1].revents & POLLOUT) {
			if (!relay_write(&ab))
				break;
		}
		if (pfd[2].revents & (POLLIN | POLLERR | POLLHUP)) {
			if (!relay_read(&ba))
				break;
		}
		if (pfd[3].revents & POLLOUT) {
			if (!relay_write(&ba))
				break;
		}
		if (!relay_shutdown(&ab) || !relay_shutdown(&ba))
			break;
	}
	close(b);
	close(a);
}

static void handle_conn(int fd, pid_t agent_pid)
{
	struct timeval tv = {10, 0};
	char *line = malloc(REQ_LIMIT + 1);
	size_t len = 0;
	bool newline = false, overflow = false, after = false, eof = false;
	char err[256];
	struct request req;

	if (!line)
		_exit(125);
	setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
	while (!newline && !overflow) {
		char tmp[8192];
		ssize_t n = read(fd, tmp, sizeof(tmp));
		if (n < 0) {
			if (errno == EINTR)
				continue;
			if (overflow)
				snprintf(err, sizeof(err), "request over 1 MiB");
			else
				snprintf(err, sizeof(err), "request read failed: %s", strerror(errno));
			free(line);
			send_error(fd, err);
			return;
		}
		if (n == 0) {
			eof = true;
			break;
		}
		for (ssize_t i = 0; i < n; i++) {
			if (!newline) {
				if (tmp[i] == '\n') {
					newline = true;
				} else {
					if (len >= REQ_LIMIT) {
						overflow = true;
					} else {
						line[len++] = tmp[i];
					}
				}
			} else {
				after = true;
			}
		}
	}
	line[len] = 0;
	if (overflow) {
		free(line);
		send_error(fd, "request over 1 MiB");
		shutdown(fd, SHUT_WR);
		drain_conn(fd);
		return;
	}
	if (after) {
		free(line);
		send_error(fd, "bytes after the newline");
		return;
	}
	if (!newline || eof) {
		free(line);
		send_error(fd, "EOF before newline");
		return;
	}
	if (!parse_request(line, len, &req, err, sizeof(err))) {
		free(line);
		send_error(fd, err);
		return;
	}
	free(line);
	if (req.ping)
		send_ping(fd, agent_pid);
	else
		run_exec(fd, &req);
	free_request(&req);
}

static void mount_one(const char *src, const char *target, const char *type, unsigned long flags, const char *data)
{
	if (mount(src, target, type, flags, data)) {
		/* A kernel with CONFIG_DEVTMPFS_MOUNT has /dev mounted before init runs. */
		if (errno == EBUSY && !strcmp(type, "devtmpfs"))
			return;
		fprintf(stderr, "sm-agent: mount %s on %s: %s\n", type, target, strerror(errno));
		exit(1);
	}
}

static int listen_unix(const char *path)
{
	struct sockaddr_un un;
	int fd;

	if (strlen(path) >= sizeof(un.sun_path)) {
		fprintf(stderr, "sm-agent: unix socket path too long\n");
		exit(2);
	}
	unlink(path);
	fd = socket(AF_UNIX, SOCK_STREAM, 0);
	if (fd < 0) {
		fprintf(stderr, "sm-agent: socket(AF_UNIX): %s\n", strerror(errno));
		exit(1);
	}
	memset(&un, 0, sizeof(un));
	un.sun_family = AF_UNIX;
	strcpy(un.sun_path, path);
	if (bind(fd, (struct sockaddr *)&un, sizeof(un)) || listen(fd, 64)) {
		fprintf(stderr, "sm-agent: unix listen %s: %s\n", path, strerror(errno));
		exit(1);
	}
	return fd;
}

static int parse_port(const char *s)
{
	unsigned long v = 0;

	if (!*s)
		return -1;
	for (; *s; s++) {
		if (*s < '0' || *s > '9')
			return -1;
		v = v * 10 + (unsigned long)(*s - '0');
		if (v > 65535)
			return -1;
	}
	return v ? (int)v : -1;
}

static int listen_vsock(unsigned int port)
{
	struct sockaddr_vm vm;
	int fd = socket(AF_VSOCK, SOCK_STREAM, 0);

	if (fd < 0) {
		fprintf(stderr, "sm-agent: socket(AF_VSOCK): %s\n", strerror(errno));
		exit(1);
	}
	memset(&vm, 0, sizeof(vm));
	vm.svm_family = AF_VSOCK;
	vm.svm_cid = VMADDR_CID_ANY;
	vm.svm_port = port;
	if (bind(fd, (struct sockaddr *)&vm, sizeof(vm)) || listen(fd, 64)) {
		fprintf(stderr, "sm-agent: vsock listen port %u: %s\n", port, strerror(errno));
		exit(1);
	}
	return fd;
}

int main(int argc, char **argv)
{
	int lfd, port;
	const char *relay_target = NULL;
	pid_t agent_pid = getpid();

	if (agent_pid == 1) {
		for (int i = 1; i < argc; i++)
			fprintf(stderr, "sm-agent: ignoring argument %s\n", argv[i]);
		mount_one("proc", "/proc", "proc", 0, NULL);
		mount_one("sysfs", "/sys", "sysfs", 0, NULL);
		mount_one("devtmpfs", "/dev", "devtmpfs", 0, NULL);
		mount_one("tmpfs", "/run", "tmpfs", 0, NULL);
		mount_one("tmpfs", "/tmp", "tmpfs", 0, NULL);
		mount_one("/dev/vdb", "/scratch", "ext4", 0, NULL);
		/* The helper's state directory and files root (contract): the image has no mkdir. */
		if ((mkdir("/run/sm", 0755) && errno != EEXIST) ||
		    (mkdir("/scratch/root", 0755) && errno != EEXIST)) {
			fprintf(stderr, "sm-agent: mkdir /run/sm, /scratch/root: %s\n", strerror(errno));
			exit(1);
		}
		lfd = listen_vsock(AGENT_PORT);
	} else if (argc == 3 && !strcmp(argv[1], "--unix")) {
		lfd = listen_unix(argv[2]);
	} else if (argc == 3 && !strcmp(argv[1], "--vsock") && (port = parse_port(argv[2])) > 0) {
		lfd = listen_vsock((unsigned int)port);
	} else if (argc == 4 && !strcmp(argv[1], "--relay") && (port = parse_port(argv[2])) > 0) {
		relay_target = argv[3];
		if (strlen(relay_target) >= sizeof(((struct sockaddr_un *)0)->sun_path)) {
			fprintf(stderr, "sm-agent: unix socket path too long\n");
			return 2;
		}
		lfd = listen_vsock((unsigned int)port);
	} else if (argc == 4 && !strcmp(argv[1], "--relay-unix")) {
		mode_t old_umask;

		relay_target = argv[3];
		if (strlen(relay_target) >= sizeof(((struct sockaddr_un *)0)->sun_path)) {
			fprintf(stderr, "sm-agent: unix socket path too long\n");
			return 2;
		}
		old_umask = umask(0177);
		lfd = listen_unix(argv[2]);
		umask(old_umask);
	} else {
		fprintf(stderr, "usage: sm-agent [--unix PATH | --vsock PORT | --relay VPORT PATH | --relay-unix LISTEN_PATH PATH]\n");
		return 2;
	}
	signal(SIGCHLD, SIG_IGN);
	signal(SIGPIPE, SIG_IGN);
	for (;;) {
		int conn;
		pid_t child;

		do {
			conn = accept(lfd, NULL, NULL);
		} while (conn < 0 && errno == EINTR);
		if (conn < 0) {
			int e = errno;
			fprintf(stderr, "sm-agent: accept: %s\n", strerror(e));
			continue;
		}
		child = fork();
		if (child < 0) {
			int e = errno;
			fprintf(stderr, "sm-agent: fork: %s\n", strerror(e));
			close(conn);
			continue;
		}
		if (child == 0) {
			close(lfd);
			signal(SIGCHLD, SIG_DFL);
			if (relay_target) {
				relay_conn(conn, relay_target);
				_exit(0);
			}
			handle_conn(conn, agent_pid);
			shutdown(conn, SHUT_WR);
			close(conn);
			_exit(0);
		}
		close(conn);
	}
}
