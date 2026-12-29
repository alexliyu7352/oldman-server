#pragma once
#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstring>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <set>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

namespace asio { class io_context; }

namespace probe {
struct ServerConfig;
struct RequestEvent;
struct RequestDecision;
// Same-thread mode: how a shard hands a complete request to Python by a direct
// call on its own thread (inside poll(), which holds the GIL) instead of the
// queue. Returns 1 with `decision` set (answered: Python keeps nothing), 0 when
// Python answers later as it does a queued request, or -1 without having taken
// `event` (it cannot be called now): the shard queues it.
using InlineCall = int (*)(const ServerConfig& config, RequestEvent& event, RequestDecision& decision);
// Same-thread mode: a framework request that waits for Python on its own
// connection. The shard hands over every complete request of one poll
// (BatchTake); Python then runs them one after the other and answers in the
// slots, and the shard resumes the connections together (NetworkServer::
// deliver). A request whose handler waits for something is answered there too,
// later: `late` is set when its batch goes on without it.
struct BatchSlot {
    // taken: Python has not started it; running: it has, without an answer;
    // refused: Python will not answer it; queued: what came first was not an
    // answer in the slot (a streamed or a large response, a deadline, a stop).
    enum State { taken, running, answered, refused, queued } state = taken;
    const ServerConfig* config = nullptr;
    // The answer: its body (smaller than a separate write is worth) keeps its
    // capacity from request to request; its headers are `lines` or `headers`.
    int code = 0;
    unsigned cors = 0;  // its CORS policy, as RequestDecision::cors
    std::string body;
    const std::string* lines = nullptr;  // encoded, kept by the bridge
    std::vector<std::pair<std::string, std::string>> headers;
    // Where the request's Python object keeps its pointer to this slot: cleared
    // when the slot stops waiting, as the object clears it when it goes.
    BatchSlot** holder = nullptr;
    void release() {
        if (holder) *holder = nullptr;
        holder = nullptr;
    }
    // Where an answer after the batch puts the slot, for the next deliver.
    std::vector<BatchSlot*>* late = nullptr;
    // Python has written the answer. Whether it is the first since the last
    // deliver, for which Python has to ask.
    bool answer() {
        if (late) late->push_back(this);
        state = answered;
        return late && late->size() == 1;
    }
    // The suspended connection: its Asio handler.
    alignas(void*) unsigned char handler[2 * sizeof(void*)];
    void (*resume)(BatchSlot&) = nullptr;
};
// A request's header fields in order, copied as they came into one block: where
// each name and value lies in it, then the text they are part of. (A browser
// sends about fifteen fields: a string for each name and value is an allocation
// for most, which Python's thread frees, not the shard's that made it.)
class HeaderFields {
    struct Place {
        uint32_t name, name_size, value, value_size;
    };
    std::string block_;
    static Place place(const char* at) {
        Place found;
        std::memcpy(&found, at, sizeof(found));
        return found;
    }
    // Where the text begins: with the first name.
    size_t table() const { return block_.empty() ? 0 : place(block_.data()).name; }
public:
    using value_type = std::pair<std::string_view, std::string_view>;
    HeaderFields() = default;
    // fields: parts of one text, in its order.
    explicit HeaderFields(const std::vector<value_type>& fields) {
        if (fields.empty()) return;
        const char* const text = fields.front().first.data();
        const auto last = fields.back().second;
        const size_t size = static_cast<size_t>(last.data() + last.size() - text);
        const size_t table = fields.size() * sizeof(Place);
        block_.resize_and_overwrite(table + size, [&](char* at, size_t whole) {
            std::memcpy(at + table, text, size);
            for (const auto& [name, value] : fields) {
                const Place found{static_cast<uint32_t>(table + (name.data() - text)), static_cast<uint32_t>(name.size()),
                                  static_cast<uint32_t>(table + (value.data() - text)), static_cast<uint32_t>(value.size())};
                std::memcpy(at, &found, sizeof(found));
                at += sizeof(found);
            }
            return whole;
        });
    }
    size_t size() const { return table() / sizeof(Place); }
    class Iterator {
        const char* block_;
        const char* at_;
    public:
        Iterator(const char* block, size_t offset) : block_(block), at_(block + offset) {}
        value_type operator*() const {
            const auto found = place(at_);
            return {{block_ + found.name, found.name_size}, {block_ + found.value, found.value_size}};
        }
        Iterator& operator++() {
            at_ += sizeof(Place);
            return *this;
        }
        bool operator==(const Iterator& other) const { return at_ == other.at_; }
    };
    Iterator begin() const { return Iterator(block_.data(), 0); }
    Iterator end() const { return Iterator(block_.data(), table()); }
};
// A framework request's fields, owned and independent of the HTTP
// implementation that parsed them.
struct ApplicationInput {
    std::string target, http_version;
    HeaderFields headers;
    std::pair<std::string, unsigned> client, server;
    uint64_t connection = 0;
    unsigned sequence = 0;
    bool unix_socket = false;
};
// Makes the request's Python object, linked to `slot`, for the next batch of
// ServerConfig::batch; false without having taken anything (Python cannot be
// called now). The body is copied.
using BatchTake = bool (*)(const ServerConfig& config, uint64_t id, unsigned shard, const std::string& method,
                           ApplicationInput& input, std::string_view body, BatchSlot& slot);
// A response the host writes itself, without Python (a fixed or cached one):
// its Content-Length, Date and Connection headers are added as for any other.
struct StoredResponse {
    int status = 200;
    std::string body;
    std::vector<std::pair<std::string, std::string>> headers;
    unsigned cors = 0;  // its CORS policy, as RequestDecision::cors
};
// One CORS policy of the table oldman_server.cors compiles at startup; the
// header lines are encoded there. The host appends them to every response it
// writes under the policy: Access-Control-Allow-Origin for a request from an
// allowed origin, and Vary: Origin.
struct CorsPolicy {
    bool any_origin = false;  // "*": the header on every response, no Vary
    std::set<std::string, std::less<>> origins;
    // Origins of any subdomain: (scheme with "://", host suffix from its dot).
    std::vector<std::pair<std::string, std::string>> wildcards;
    std::string tail;          // lines after Allow-Origin: Allow-Credentials, Expose-Headers
    bool vary = false;         // an echoed origin: Vary: Origin on every response
    std::string preflight;     // a preflight's Allow-Methods, Allow-Headers and Max-Age lines
    bool reflect_headers = false;  // Allow-Headers echoes Access-Control-Request-Headers
    bool operator==(const CorsPolicy&) const = default;
};
// CORS (oldman_server.cors), off without policies: the policies (index 0
// none), the index of the one a response gets when its decision names none
// (cors 0: before routing, an error, the overload 503), and whether any route
// has a policy of its own, so that only Python, which routes, can answer a
// preflight; otherwise the host answers it.
struct CorsTable {
    std::vector<std::shared_ptr<const CorsPolicy>> policies;
    unsigned default_index = 0;
    bool route_policies = false;
};
// The table in use, and those it replaced: a shard may still read one of
// them, so they stay. A ServerConfig shares it with its copies and with the
// server that is made of it: a change applies from the next response on, also
// while that server starts.
class CorsTables {
public:
    const CorsTable& get() const { return *current.load(std::memory_order_acquire); }
    // Routes were added, or the settings are others. The policies of the
    // table before keep their indexes: responses under way have these.
    void set(CorsTable table) {
        std::lock_guard lock(mutex);
        // An equal policy is shared: only what is new takes memory.
        const auto& before = get().policies;
        for (size_t i = 0; i < std::min(before.size(), table.policies.size()); ++i)
            if (*before[i] == *table.policies[i]) table.policies[i] = before[i];
        tables.push_back(std::make_unique<const CorsTable>(std::move(table)));
        current.store(tables.back().get(), std::memory_order_release);
    }

private:
    const CorsTable none;
    std::mutex mutex;
    std::vector<std::unique_ptr<const CorsTable>> tables;
    std::atomic<const CorsTable*> current{&none};
};
struct ServerConfig {
    unsigned http_port = 0;
    size_t max_requests = 256, max_bytes = 64 * 1024 * 1024, max_body_bytes = 1024 * 1024;
    unsigned decision_timeout_ms = 1000;
    bool coalesce_notifications = false;
    bool generate_date_header = false;
    size_t max_response_bytes = 65536;
    // Diagnostic response headers on the framework host: "all" (pid, shard,
    // policy), "pid" (X-Probe-Pid only) or "none".
    std::string probe_headers = "all";
    // Framework host (application_dispatch_all) HTTP/1.1 settings. Timeouts of
    // 0 disable the deadline; the defaults keep the earlier probe behavior.
    std::string http_host = "127.0.0.1";
    // Instead of binding http_host:http_port: a listening socket (TCP or
    // AF_UNIX) that Python bound and keeps open, as the framework does for its
    // server. Shard 0 accepts on a duplicate and hands each connection to the
    // shard with the fewest. Requests over an AF_UNIX one report unix_path as
    // the server address.
    int listen_fd = -1;
    std::string unix_path;
    // Other worker processes accept on listen_fd too: none may shut it down
    // when it stops.
    bool listen_shared = false;
    // Worker processes that accept on one shared listen_fd take turns by load:
    // the address of accept_slots AcceptSlots in shared memory (0: none) and
    // this process's slot (-1: not taking part). See accept_application.
    uint64_t accept_counts = 0;
    unsigned accept_slots = 0;
    int accept_slot = -1;
    // This process's own listening socket besides listen_fd (NATIVE_WORKER_LISTEN),
    // and for AF_UNIX the path its requests report as the server address.
    int worker_listen_fd = -1;
    std::string worker_unix_path;
    size_t max_header_bytes = 8192;
    // A request body still arriving while its handler runs: at most this many
    // bytes go to Python ahead of what the handler has read (the asyncio server pauses
    // reading at REQUEST_BUFFER_SIZE).
    size_t body_window_bytes = 65536;
    bool keep_alive = true;
    unsigned keep_alive_timeout_ms = 0, request_timeout_ms = 0;
    // A write (of a response, or a piece of a large one) that the peer does
    // not take within this time closes the connection: a client that stops
    // reading holds the connection and the response's memory only that long.
    unsigned write_timeout_ms = 0;
    // Protocol errors go to Python as error requests and body error events (the
    // framework renders them, as on the asyncio server); otherwise the host
    // answers them with a plain error response.
    bool framework_errors = false;
    // The framework owns all HTTP routing; required with any listener.
    bool application_dispatch_all = false;
    // Answered by the host, without Python: complete GET and HEAD requests
    // for these paths (the request target up to any query string).
    std::map<std::string, StoredResponse, std::less<>> fixed_responses;
    // The reason phrase of each status (oldman_server.helpers.STATUS_CODES):
    // the status lines this server writes take theirs from it.
    std::vector<std::pair<int, std::string>> reason_phrases;
    // Python may let a shard keep a complete response to a GET (a cached
    // decision) and answer requests for the same target with it until it
    // expires (see Service::stored_response).
    bool response_cache = false;
    std::shared_ptr<CorsTables> cors = std::make_shared<CorsTables>();
    // Same-thread mode only: the direct call to Python (see InlineCall) and
    // what it needs, set by the Python bridge, whose objects these are (the
    // Python side keeps them alive while the server runs): the Engine, its
    // handler and stats, and its connections.
    InlineCall inline_call = nullptr;
    BatchTake batch_take = nullptr;
    void* batch = nullptr;
    void* inline_engine = nullptr;
    void* inline_handler = nullptr;
    void* inline_stats = nullptr;
    void* inline_connections = nullptr;
    bool inline_bytes_headers = false;
    bool enabled() const { return http_port || listen_fd >= 0 || worker_listen_fd >= 0; }
};
// One worker process's line in the shared accept counts. connections: the
// owning process's pid in the high 32 bits and its open connections in the low
// 32. A restarted worker takes over the line while the one it replaces may
// still be closing connections; that one changes the line only while the pid
// is its own. heartbeat_ms: when the owner's shard 0 last showed it is
// accepting (monotonic_ms(); 0 when it is not).
struct AcceptSlot {
    std::atomic<uint64_t> connections, heartbeat_ms;
    uint64_t padding[6];
};
static_assert(sizeof(AcceptSlot) == 64 && std::atomic<uint64_t>::is_always_lock_free);
struct RequestEvent {
    uint64_t id;
    unsigned shard;
    std::string method, route;
    size_t body_size;
    bool copied = false;
    std::string body;
    std::string parameter;
    uint64_t parent = 0;
    // Terminal notifications retain native admission until Python drains them.
    // The reservation contains atomics only and may be released on that thread.
    std::shared_ptr<void> reservation;
    std::string target;
    HeaderFields headers;
    std::string http_version;
    std::pair<std::string, unsigned> client, server;
    // Framework requests: the connection ((id << 16) | shard) and the request's
    // 1-based position on it.
    uint64_t connection = 0;
    unsigned sequence = 0;
    bool unix_socket = false;  // client is empty and server the socket path
    // Of a request Python already received (Shared::publish): not counted
    // towards the queue's max_requests.
    bool admitted = false;
};
// Kinds of framework-host decisions: a complete response, or a streamed one
// (start with status/headers/first data, then data, end or abort).
// A stream_start with status 101 switches the connection to a tunnel (WebSocket):
// raw bytes both ways; tunnel_pause/resume stop and restart reading the peer.
// stream_file writes part of a file into an open stream (the framework's file_stream):
// body "<offset> <length> <chunk size> <path>"; the shard reads it and reports
// application_file when done.
// cached: a complete response the shard may keep for its cache_ms (response_cache).
enum DecisionKind : int { complete = 0, stream_start = 1, stream_data = 2, stream_end = 3, stream_abort = 4,
                          tunnel_pause = 5, tunnel_resume = 6, stream_file = 7, body_read = 8,
                          cached = 9 };
struct RequestDecision {
    uint64_t id;
    unsigned shard;
    int code;
    std::string body;
    bool retire = false; // Python no longer needs a terminal notification.
    std::vector<std::pair<std::string, std::string>> headers;
    int kind = DecisionKind::complete;
    int64_t content_length = -1;  // stream_start: application Content-Length, or -1
    uint32_t cache_ms = 0;  // a complete response the shard may keep this long
    // CORS: 0 the default policy, n policy n - 1 (1 none). Python sends it in
    // the decision kind's high bits (kind | cors << 8).
    unsigned cors = 0;
};
// upgrade: the status of a framework host stream start, where a 101 begins a tunnel.
bool valid_http_response(int status,
    const std::vector<std::pair<std::string, std::string>>& headers, bool no_body_statuses = false,
    bool upgrade = false);
struct ServerSnapshot {
    std::map<std::string, uint64_t> totals;
    std::vector<std::map<std::string, uint64_t>> shards;
};
// Runs a blocking job (a file read) off the shards; the runtime's file threads.
using Offload = std::function<void(std::function<void()>)>;
// The last request and connection ids of a shard. They count on across the
// servers a runtime runs one after another: a late answer to a replaced
// server's request never matches another server's request.
struct alignas(64) ShardIds {
    uint64_t request = 0, connection = 0;
};
// Who runs the same-thread mode's one shard, which has no thread.
struct Poller {
    // The thread that polls it: the last to have done so (first the one that
    // made the runtime). It also runs the shard while it waits for it.
    std::atomic<std::thread::id> thread;
    // Held by the thread that runs the shard. Two may want to: an event loop's
    // thread, and the one that gives its server up or ends the process.
    std::recursive_mutex running;
    bool here() const { return std::this_thread::get_id() == thread.load(std::memory_order_relaxed); }
    void set_here() {
        if (!here()) thread = std::this_thread::get_id();
    }
    // A step of its wait: the number of handlers that ran, within 1 ms.
    std::size_t run_one(asio::io_context& shard);
};
// The framework HTTP/1.1 host on the runtime's shards: one io_context each,
// each run by its own thread. start, stop and the graceful drain block until
// every shard has done its part: call them from a thread that is no shard's.
class NetworkServer {
public:
    struct Impl;  // server.cc's shards use it
private:
    std::shared_ptr<Impl> p;  // the shards' queued calls keep it alive
public:
    // ids: one entry for each shard, which outlive this.
    // poller: the thread that polls the one shard and calls resolve_batch and
    // drain (Runtime's same-thread mode; it outlives this); null otherwise.
    NetworkServer(ServerConfig config, std::vector<asio::io_context*> shards, ShardIds* ids,
                  std::function<void()> notify, Offload offload, Poller* poller = nullptr);
    ~NetworkServer();
    void start();
    void stop();
    // A graceful stop's first step: see Service::drain.
    void drain();
    std::vector<RequestEvent> drain(size_t count);
    void resolve_batch(std::vector<RequestDecision> decisions);
    // Resumes the connections whose requests Python has answered (BatchSlot).
    void deliver(bool unanswered);
    bool has_events() const;
    bool running() const;
    ServerSnapshot snapshot() const;
};
}
