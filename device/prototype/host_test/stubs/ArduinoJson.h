// Minimal stand-in for ArduinoJson 7: parses JSON and supports doc["key"] | default for
// strings and integers, following ArduinoJson's rule that a wrong type yields the default.
// This is NOT the real library; its edge-case behaviour is approximated.
#pragma once
#include "host.h"
#include <climits>
#include <map>

struct DeserializationError {
  bool failed = false;
  explicit operator bool() const { return failed; }
};

struct JsonValueStub {
  enum Kind { None, Str, Int, Other } kind = None;
  std::string s;
  long long i = 0;
  const char *operator|(const char *d) const { return kind == Str ? s.c_str() : d; }
  int operator|(int d) const { return kind == Int && i >= INT_MIN && i <= INT_MAX ? (int)i : d; }
  unsigned long operator|(unsigned long d) const {
    return kind == Int && i >= 0 ? static_cast<unsigned long>(i) : d;
  }
};

class JsonDocument {
 public:
  std::map<std::string, JsonValueStub> fields;
  JsonValueStub none;
  const JsonValueStub &operator[](const char *key) const {
    auto it = fields.find(key);
    return it == fields.end() ? none : it->second;
  }
};

namespace json_stub {
struct Parser {
  const char *p, *e;
  void ws() { while (p < e && (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r')) ++p; }
  bool lit(const char *w) {
    size_t n = strlen(w);
    if ((size_t)(e - p) < n || strncmp(p, w, n)) return false;
    p += n;
    return true;
  }
  bool str(std::string &out) {
    if (p >= e || *p != '"') return false;
    ++p;
    while (p < e && *p != '"') {
      if (*p == '\\') {
        if (++p >= e) return false;
        switch (*p) {
          case 'n': out += '\n'; break;
          case 't': out += '\t'; break;
          case 'r': out += '\r'; break;
          case 'b': out += '\b'; break;
          case 'f': out += '\f'; break;
          case 'u': if (e - p < 5) return false; p += 4; out += '?'; break;
          default: out += *p;
        }
        ++p;
      } else {
        out += *p++;
      }
    }
    if (p >= e) return false;
    ++p;
    return true;
  }
  bool value(JsonValueStub &v, int depth) {
    ws();
    if (p >= e) return false;
    if (*p == '"') { v.kind = JsonValueStub::Str; return str(v.s); }
    if (*p == '{' || *p == '[') {
      if (depth > 10) return false;
      bool obj = *p == '{';
      char close = obj ? '}' : ']';
      ++p;
      ws();
      v.kind = JsonValueStub::Other;
      if (p < e && *p == close) { ++p; return true; }
      for (;;) {
        if (obj) {
          ws();
          std::string k;
          if (!str(k)) return false;
          ws();
          if (p >= e || *p != ':') return false;
          ++p;
        }
        JsonValueStub inner;
        if (!value(inner, depth + 1)) return false;
        ws();
        if (p < e && *p == ',') { ++p; continue; }
        if (p < e && *p == close) { ++p; return true; }
        return false;
      }
    }
    if (lit("true") || lit("false") || lit("null")) { v.kind = JsonValueStub::Other; return true; }
    const char *start = p;
    bool digits = false, integer = true;
    if (*p == '-') ++p;
    while (p < e && isdigit((unsigned char)*p)) { ++p; digits = true; }
    if (p < e && *p == '.') { integer = false; ++p; while (p < e && isdigit((unsigned char)*p)) ++p; }
    if (p < e && (*p == 'e' || *p == 'E')) {
      integer = false;
      ++p;
      if (p < e && (*p == '+' || *p == '-')) ++p;
      while (p < e && isdigit((unsigned char)*p)) ++p;
    }
    if (!digits) return false;
    if (integer) { v.kind = JsonValueStub::Int; v.i = strtoll(std::string(start, p).c_str(), nullptr, 10); }
    else v.kind = JsonValueStub::Other;
    return true;
  }
};
}  // namespace json_stub

inline DeserializationError deserializeJson(JsonDocument &doc, const uint8_t *input, size_t length) {
  doc.fields.clear();
  json_stub::Parser ps{(const char *)input, (const char *)input + length};
  DeserializationError err;
  ps.ws();
  if (ps.p < ps.e && *ps.p == '{') {
    ++ps.p;
    ps.ws();
    if (ps.p < ps.e && *ps.p == '}') return err;
    for (;;) {
      ps.ws();
      std::string k;
      JsonValueStub v;
      if (!ps.str(k)) { err.failed = true; return err; }
      ps.ws();
      if (ps.p >= ps.e || *ps.p != ':') { err.failed = true; return err; }
      ++ps.p;
      if (!ps.value(v, 1)) { err.failed = true; return err; }
      doc.fields[k] = v;
      ps.ws();
      if (ps.p < ps.e && *ps.p == ',') { ++ps.p; continue; }
      if (ps.p < ps.e && *ps.p == '}') return err;
      err.failed = true;
      return err;
    }
  }
  JsonValueStub v;
  if (!ps.value(v, 0)) err.failed = true;
  return err;
}
