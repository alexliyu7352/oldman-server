#pragma once
// Minimal HTTP/1.1 request-head parser and response writer for the framework
// application host. Pure functions over byte buffers; no Seastar types.
#include <array>
#include <cstddef>
#include <ctime>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace probe::http1 {

// The characters of a token (RFC 9110 5.6.2), by their byte.
inline constexpr auto token_characters = [] {
    std::array<bool, 256> table{};
    for (unsigned char c : std::string_view("!#$%&'*+-.^_`|~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"))
        table[c] = true;
    return table;
}();

enum class Parse { complete, incomplete, bad_request, too_large };

// chunk: one chunk's data ended (feed again for the next).
enum class Chunked { complete, incomplete, bad_request, too_large, chunk };

// Incremental decoder of a chunked request body (RFC 9112 7.1), as strict as
// the framework's Http.read: extensions are ignored, trailer fields are rejected.
class ChunkedDecoder {
    enum class State { size, data, data_end, trailer } state_ = State::size;
    size_t remaining_ = 0;
    size_t declared_ = 0;
public:
    // The chunk sizes read so far (Http.request_bytes), saturating.
    size_t declared() const { return declared_; }
    // Decodes from data[pos...] into body, advancing pos past what it used.
    // With one_chunk it stops after each chunk's data (Chunked::chunk).
    Chunked feed(std::string_view data, size_t& pos, std::string& body, size_t max_body,
                 bool one_chunk = false);
};

struct Head {
    std::string_view method, target, version;          // views into the parsed buffer
    std::vector<std::pair<std::string_view, std::string_view>> headers;
    size_t size = 0;            // bytes consumed by the head, including leading blank lines
    size_t content_length = 0;
    bool has_content_length = false;
    bool has_transfer_encoding = false;
    bool chunked = false;  // Transfer-Encoding is exactly "chunked"
    bool keep_alive = true;
    bool expect_continue = false;
    // When parsing fails: the status and message Http.http1_request_header
    // reports for the same input (BadRequest, PayloadTooLarge, ExpectationFailed).
    int error_status = 400;
    std::string error;
    // As new, for the next request, with the memory of the fields of this one:
    // half a KiB for the usual ten (what 64 take is the most it keeps).
    void clear() {
        auto fields = std::move(headers);
        fields.clear();
        *this = Head{};
        if (fields.capacity() <= 64) headers = std::move(fields);
    }
};

// Parses one request head from the start of `data`. `limit` bounds the head
// size, empty lines before it included, and `max_headers` the field count
// (both report too_large). Failures set
// head.error_status and head.error; head.target is set when the request line
// was split.
Parse parse_head(std::string_view data, size_t limit, size_t max_headers, Head& head);

// (Inline: most names it compares differ in length.)
inline bool iequals(std::string_view a, std::string_view b) {
    if (a.size() != b.size()) return false;
    for (size_t i = 0; i < a.size(); ++i) {
        unsigned char x = a[i], y = b[i];
        if (x >= 'A' && x <= 'Z') x += 'a' - 'A';
        if (y >= 'A' && y <= 'Z') y += 'a' - 'A';
        if (x != y) return false;
    }
    return true;
}

// The reason phrases of the status lines append_* write, by status (100 to
// 999): oldman_server.helpers.STATUS_CODES, given once before the server
// serves. Statuses not given get an empty phrase.
void set_reason_phrases(const std::vector<std::pair<int, std::string>>& phrases);

// RFC 9110: these statuses never carry content or Content-Length framing here.
inline bool status_has_body(int status) {
    return status >= 200 && status != 204 && status != 304;
}

// "Date: <IMF-fixdate>\r\n", recomputed at most once per second.
class DateLine {
    std::time_t second_ = -1;
    char line_[48] = {};
    size_t size_ = 0;
public:
    std::string_view get();
};

// Appends a complete response. Content-Length is derived from `body`; the
// body is omitted for HEAD and for statuses without content. `date` and
// `extra` are complete header lines (each may be empty).
void append_response(std::string& out, int status, std::string_view body,
                     const std::vector<std::pair<std::string, std::string>>& headers,
                     bool head_request, bool close, std::string_view date, std::string_view extra);

// append_response with the header lines already encoded (none that frames the
// response), for a status with content.
void append_prepared(std::string& out, int status, std::string_view body, std::string_view lines,
                     bool head_request, bool close, std::string_view date, std::string_view extra);

// The status line and headers of a response whose body (body_size bytes) the
// caller writes separately.
void append_head(std::string& out, int status, size_t body_size,
                 const std::vector<std::pair<std::string, std::string>>& headers,
                 bool close, std::string_view date, std::string_view extra);

// The head of a streamed response: `framing` is its Transfer-Encoding or
// Content-Length line (possibly empty), written instead of a computed length.
void append_stream_head(std::string& out, int status,
                        const std::vector<std::pair<std::string, std::string>>& headers,
                        bool close, std::string_view date, std::string_view extra,
                        std::string_view framing);

// The head of a protocol switch (101): exactly the application's headers, as
// the asyncio server writes the WebSocket handshake response.
void append_upgrade_head(std::string& out, int status,
                         const std::vector<std::pair<std::string, std::string>>& headers);

// A plain-text error response that also closes the connection when asked.
void append_error(std::string& out, int status, bool close, std::string_view date,
                  std::string_view extra);

}  // namespace probe::http1
